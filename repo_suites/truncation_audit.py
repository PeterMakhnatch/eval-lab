from __future__ import annotations

import argparse
import io
import json
import math
import random
import re
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .analyze import MAX_RUNS
from .rt_common import GENESIS, MAX_ROW_BYTES, canon, make_row
from .trace_audit import MAX_LOG_BYTES, MAX_LOG_LINES, MAX_RESULT_NODES, _content_text, _result_text

SCHEMA = 1
KINDS = ("tool_output", "response_cutoff", "max_tokens")
OUTCOMES = ("failed", "passed", "unmeasured")
CELLS = ("with_failed", "with_passed", "without_failed", "without_passed")
MAX_TOKEN_STOPS = frozenset(("length", "max_tokens", "max_output_tokens", "token_limit", "model_context_window_exceeded"))
CUTOFF_STOPS = frozenset(("aborted", "abort", "cancelled", "canceled", "interrupted", "incomplete", "timeout"))
STOP_KEYS = ("stopReason", "stop_reason", "finishReason", "finish_reason")
TRUNCATION_FLAGS = frozenset(("truncated", "is_truncated", "isTruncated", "output_truncated", "outputTruncated"))
MARKER_RE = re.compile(
    r"\[(?:\.{3}|…)?\s*(?:output\s+|response\s+)?(?:truncated|clipped)\b|\boutput\s+(?:was\s+|is\s+)?truncated\b"
    r"|\b\d+\s+(?:more\s+)?(?:bytes|chars|characters|lines|tokens)\s+(?:truncated|omitted|elided|clipped)\b"
    r"|\[Showing\s+(?:lines|first|last)\s|<truncated\b",
    re.IGNORECASE,
)
SKIPPED_EVENTS = ('"type":"message_update"', '"type":"tool_execution_update"')
SOLO_LOGS = frozenset(("pass1", "pass2", "writer", "reviewer"))
DEFAULT_EXAMPLES, MAX_EXAMPLES, MAX_OUTPUT_CAP = 3, 64, MAX_LOG_BYTES
MAX_LOGS, MAX_PENDING, MAX_NAME_CHARS = 64, 4_096, 128
DST_SEEDS = (11, 23, 47)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.truncation_audit",
        description="Flag truncated tool outputs, cut-off model responses and max-token stops per seat, and correlate them with failed runs.",
    )
    parser.add_argument("target", type=Path, help="run directory or a directory of run directories")
    parser.add_argument("--seat", help="audit only this seat")
    parser.add_argument("--output-cap", type=int, default=0, help="also flag tool outputs with at least this many characters; 0 disables")
    parser.add_argument("--max-examples", type=int, default=DEFAULT_EXAMPLES, help="finding examples kept per seat and run")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a truncation finding or an audit fault")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _tally(seat: str) -> dict[str, Any]:
    assert isinstance(seat, str)
    return {"seat": seat, "logs": [], "assistant_messages": 0, "tool_results": 0,
            **{kind: 0 for kind in KINDS}, "total": 0, "examples": [], "faults": []}


def _note(tally: dict[str, Any], kind: str, evidence: str, source: str, at: int, chars: int, limit: int, tool: str = "") -> None:
    assert kind in KINDS and evidence and at >= 1 and chars >= 0 and 0 <= limit <= MAX_EXAMPLES
    tally[kind] += 1
    tally["total"] += 1
    if len(tally["examples"]) < limit:
        tally["examples"].append({"kind": kind, "evidence": evidence, "source": source, "at": at, "chars": chars, "tool": tool})


def _flagged(result: Any) -> bool:
    queue = [result]
    for index in range(MAX_RESULT_NODES):
        if index >= len(queue):
            break
        node = queue[index]
        children = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
        for count, (key, value) in enumerate(children):
            if count >= MAX_RESULT_NODES:
                break
            if key in TRUNCATION_FLAGS and value is True:
                return True
            if isinstance(value, dict | list) and len(queue) < MAX_RESULT_NODES:
                queue.append(value)
    return False


def _scan_event(event: Mapping[str, Any], at: int, state: dict[str, Any], tally: dict[str, Any], source: str, cap: int, limit: int) -> None:
    kind, raw = event.get("type"), event.get("message")
    message = raw if isinstance(raw, Mapping) else {}
    if kind == "message_start":
        if state["open"]:
            _note(tally, "response_cutoff", "unfinished_message", source, state["open"], 0, limit)
        state["open"] = at if message.get("role") == "assistant" else 0
    elif kind == "message_end" and message.get("role") == "assistant":
        state["open"] = 0
        tally["assistant_messages"] += 1
        stops = [str(holder[key]).strip().lower() for holder in (message, event) for key in STOP_KEYS if isinstance(holder.get(key), str)]
        reason = next((stop for stop in stops if stop), "")[:MAX_NAME_CHARS]
        stop_kind = "max_tokens" if reason in MAX_TOKEN_STOPS else "response_cutoff" if reason in CUTOFF_STOPS else ""
        if stop_kind:
            _note(tally, stop_kind, reason, source, at, len(_content_text(message.get("content"))), limit)
    elif kind == "tool_execution_start" and len(state["tools"]) < MAX_PENDING:
        state["tools"][str(event.get("toolCallId", ""))] = str(event.get("toolName", ""))[:MAX_NAME_CHARS]
    elif kind == "tool_execution_end":
        tally["tool_results"] += 1
        result = event.get("result")
        output = _result_text(result)
        tool = state["tools"].pop(str(event.get("toolCallId", "")), "")
        evidence = "flag" if _flagged(result) else "marker" if MARKER_RE.search(output) else "cap" if cap and len(output) >= cap else ""
        if evidence:
            _note(tally, "tool_output", evidence, source, at, len(output), limit, tool)


def _scan_jsonl(text: str, source: str, tally: dict[str, Any], cap: int, limit: int) -> int:
    state: dict[str, Any] = {"open": 0, "tools": {}}
    events = last = 0
    cut = False
    for line_number, line in enumerate(io.StringIO(text), 1):
        if line_number > MAX_LOG_LINES:
            tally["faults"].append(f"{source}: more than {MAX_LOG_LINES} lines")
            break
        stripped = line.strip()
        if not stripped:
            continue
        last = line_number
        if any(skipped in stripped[:48] for skipped in SKIPPED_EVENTS):
            cut = not stripped.endswith("}")
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            cut = True
            continue
        cut = False
        if isinstance(event, dict):
            events += 1
            _scan_event(event, line_number, state, tally, source, cap, limit)
    if state["open"]:
        _note(tally, "response_cutoff", "unfinished_message", source, state["open"], 0, limit)
    elif cut and events:
        _note(tally, "response_cutoff", "log_ends_mid_event", source, last, 0, limit)
    return events


def _scan_file(path: Path, tally: dict[str, Any], cap: int, limit: int, max_bytes: int = MAX_LOG_BYTES) -> str:
    assert isinstance(path, Path) and 0 < max_bytes <= MAX_LOG_BYTES
    if path.is_symlink() or not path.is_file():
        return "not a regular file"
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError:
        return "unreadable"
    if len(raw) > max_bytes:
        return f"log exceeds {max_bytes} bytes"
    events = _scan_jsonl(raw.decode("utf-8", errors="replace"), path.name, tally, cap, limit)
    return "" if events else "no JSON events"


def _read_json(path: Path) -> tuple[dict[str, Any], str]:
    if path.is_symlink() or not path.is_file():
        return {}, "missing"
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_LOG_BYTES + 1)
        value = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_LOG_BYTES else None
    except (OSError, ValueError):
        return {}, "unreadable"
    return (value, "") if isinstance(value, dict) else ({}, "unreadable")


def _declared_seats(run_dir: Path, summary: Mapping[str, Any]) -> list[str]:
    seats: Any = None
    events = run_dir / "events.jsonl"
    if events.is_file() and not events.is_symlink():
        try:
            with events.open("rb") as handle:
                first = json.loads(handle.readline(MAX_ROW_BYTES).decode("utf-8"))
        except (OSError, ValueError):
            first = None
        data = first.get("data") if isinstance(first, dict) and first.get("kind") == "world_started" else None
        seats = data.get("seats") if isinstance(data, dict) else None
    if not isinstance(seats, list) or not seats:
        models = summary.get("seat_models")
        seats = list(models) if isinstance(models, dict) else []
    return [seat for seat in seats[:MAX_LOGS] if isinstance(seat, str) and 0 < len(seat) <= MAX_NAME_CHARS]


def _native_run(run_dir: Path, cap: int, limit: int) -> tuple[Any, dict[str, dict[str, Any]], list[str]]:
    faults: list[str] = []
    loaded: dict[str, dict[str, Any]] = {}
    for name in ("summary.json", "details.json"):
        loaded[name], fault = _read_json(run_dir / name)
        if fault == "unreadable":
            faults.append(f"{name}: unreadable")
    summary, details = loaded["summary.json"], loaded["details.json"]
    declared = _declared_seats(run_dir, summary)
    tallies = {seat: _tally(seat) for seat in declared}
    logs = sorted(run_dir.glob("*.stdout.log"))
    if len(logs) > MAX_LOGS:
        faults.append(f"more than {MAX_LOGS} seat logs")
    for path in logs[:MAX_LOGS]:
        stem = path.name.removesuffix(".stdout.log").split(".")[0] or path.name
        seat = "solo" if declared == ["solo"] and stem in SOLO_LOGS else stem[:MAX_NAME_CHARS]
        tally = tallies.setdefault(seat, _tally(seat))
        tally["logs"].append(path.name)
        fault = _scan_file(path, tally, cap, limit)
        if fault:
            tally["faults"].append(f"{path.name}: {fault}")
    for tally in tallies.values():
        if not tally["logs"]:
            tally["faults"].append("no seat log")
    if not tallies:
        faults.append("no seats")
    return details.get("reward", summary.get("reward")), tallies, faults


def _discover(target: Path) -> list[Path]:
    if target.is_symlink():
        raise ValueError(f"refusing symlink: {target}")
    resolved = target.resolve()
    if not resolved.is_dir():
        raise ValueError(f"not a run directory or a directory of runs: {target}")
    candidates = [resolved, *(child for child in sorted(resolved.iterdir()) if child.is_dir() and not child.is_symlink())]
    runs = [path for path in candidates if (path / "events.jsonl").is_file() or next(path.glob("*.stdout.log"), None)]
    if not runs or (len(runs) > MAX_RUNS and runs[0] != resolved):
        raise ValueError(f"expected 1 to {MAX_RUNS} runs under {target}, found {len(runs)}")
    return runs[:1] if runs[0] == resolved else runs


def _run_row(run_dir: Path, reward: Any, tallies: Mapping[str, dict[str, Any]], faults: list[str]) -> dict[str, Any]:
    measured = not isinstance(reward, bool) and isinstance(reward, int | float) and math.isfinite(reward)
    outcome = "unmeasured" if not measured else "passed" if reward >= 1.0 else "failed"
    seats = [tallies[seat] for seat in sorted(tallies)]
    return {
        "run": run_dir.name, "path": str(run_dir), "reward": float(reward) if measured else None, "outcome": outcome,
        **{kind: sum(row[kind] for row in seats) for kind in KINDS},
        "total": sum(row["total"] for row in seats), "faults": faults, "seats": seats,
    }


def _fisher(a: int, b: int, c: int, d: int) -> float | None:
    total = a + b + c + d
    assert min(a, b, c, d) >= 0 and total <= MAX_RUNS
    if total == 0:
        return None
    row, column = a + b, a + c
    observed = math.comb(row, a) * math.comb(total - row, column - a)
    mass = 0
    for value in range(max(0, column - (total - row)), min(row, column) + 1):
        weight = math.comb(row, value) * math.comb(total - row, column - value)
        mass += weight if weight <= observed else 0
    return round(mass / math.comb(total, column), 6)


def _correlate(runs: Sequence[Mapping[str, Any]], kind: str) -> dict[str, Any]:
    cells = {cell: 0 for cell in CELLS}
    for run in runs:
        if run["outcome"] != "unmeasured":
            hit = run["total"] if kind == "any" else run[kind]
            cells[f"{'with' if hit else 'without'}_{run['outcome']}"] += 1
    a, b, c, d = (cells[cell] for cell in CELLS)
    rate_with = a / (a + b) if a + b else None
    rate_without = c / (c + d) if c + d else None
    margins = (a + b) * (c + d) * (a + c) * (b + d)
    return {
        **cells,
        "fail_rate_with": None if rate_with is None else round(rate_with, 6),
        "fail_rate_without": None if rate_without is None else round(rate_without, 6),
        "risk_difference": None if rate_with is None or rate_without is None else round(rate_with - rate_without, 6),
        "phi": round((a * d - b * c) / math.sqrt(margins), 6) if margins else None,
        "fisher_p": _fisher(a, b, c, d),
    }


def _seat_table(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    table: dict[str, dict[str, Any]] = {}
    for run in runs:
        for row in run["seats"]:
            entry = table.setdefault(row["seat"], {
                "seat": row["seat"], "runs": 0, "failed_runs": 0, **{kind: 0 for kind in KINDS},
                "flagged_runs": 0, **{f"flagged_{outcome}": 0 for outcome in OUTCOMES},
            })
            entry["runs"] += 1
            entry["failed_runs"] += run["outcome"] == "failed"
            for kind in KINDS:
                entry[kind] += row[kind]
            if row["total"]:
                entry["flagged_runs"] += 1
                entry[f"flagged_{run['outcome']}"] += 1
    return [table[seat] for seat in sorted(table)]


def _assert_report(report: Mapping[str, Any]) -> None:
    runs, totals = report["runs"], report["totals"]
    assert report["schema"] == SCHEMA and 0 < report["run_count"] == len(runs) <= MAX_RUNS
    assert report["run_count"] == report["measured_runs"] + report["unmeasured_runs"]
    assert report["measured_runs"] == report["failed_runs"] + report["passed_runs"]
    assert report["finding_count"] == sum(totals.values()) == sum(run["total"] for run in runs)
    assert report["ok"] is (report["finding_count"] == 0 and report["fault_count"] == 0)
    for kind, row in report["correlation"].items():
        assert sum(row[cell] for cell in CELLS) == report["measured_runs"], kind
        assert row["with_failed"] + row["without_failed"] == report["failed_runs"], kind
    for run in runs:
        assert run["outcome"] in OUTCOMES and (run["reward"] is None) is (run["outcome"] == "unmeasured")
        assert run["total"] == sum(run[kind] for kind in KINDS) == sum(row["total"] for row in run["seats"])
        assert [row["seat"] for row in run["seats"]] == sorted(row["seat"] for row in run["seats"])
        for row in run["seats"]:
            assert row["total"] == sum(row[kind] for kind in KINDS)
            assert len(row["examples"]) == min(row["total"], report["max_examples"])
    assert sum(row[kind] for row in report["seats"] for kind in KINDS) == report["finding_count"]


def audit_path(target: Path, *, seat: str | None = None, output_cap: int = 0, max_examples: int = DEFAULT_EXAMPLES) -> dict[str, Any]:
    assert isinstance(target, Path)
    if type(output_cap) is not int or not 0 <= output_cap <= MAX_OUTPUT_CAP:
        raise ValueError(f"output_cap must be an integer from 0 to {MAX_OUTPUT_CAP}")
    if type(max_examples) is not int or not 0 <= max_examples <= MAX_EXAMPLES:
        raise ValueError(f"max_examples must be an integer from 0 to {MAX_EXAMPLES}")
    if seat is not None and (not isinstance(seat, str) or not 0 < len(seat) <= MAX_NAME_CHARS):
        raise ValueError("seat filter must be one seat name")
    runs: list[dict[str, Any]] = []
    for run_dir in _discover(target):
        reward, tallies, faults = _native_run(run_dir, output_cap, max_examples)
        if seat is not None:
            tallies = {name: tally for name, tally in tallies.items() if name == seat}
            if not tallies:
                continue
        runs.append(_run_row(run_dir, reward, tallies, faults))
    if not runs:
        raise ValueError(f"unknown seat: {seat}")
    counts = {outcome: sum(run["outcome"] == outcome for run in runs) for outcome in OUTCOMES}
    totals = {kind: sum(run[kind] for run in runs) for kind in KINDS}
    faults_total = sum(len(run["faults"]) + sum(len(row["faults"]) for row in run["seats"]) for run in runs)
    report = {
        "schema": SCHEMA, "target": str(target), "seat_filter": seat, "output_cap": output_cap,
        "max_examples": max_examples, "run_count": len(runs), "measured_runs": counts["failed"] + counts["passed"],
        "failed_runs": counts["failed"], "passed_runs": counts["passed"], "unmeasured_runs": counts["unmeasured"],
        "totals": totals, "finding_count": sum(totals.values()), "fault_count": faults_total,
        "ok": sum(totals.values()) == 0 and faults_total == 0,
        "correlation": {kind: _correlate(runs, kind) for kind in ("any", *KINDS)},
        "seats": _seat_table(runs), "runs": runs,
    }
    _assert_report(report)
    return report


def _pairs(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    shown = {key: "n/a" if row[key] is None else str(row[key]).lower() if isinstance(row[key], bool) else str(row[key]) for key in keys}
    return " ".join(f"{key}={value}" for key, value in shown.items())


def format_text(report: Mapping[str, Any]) -> str:
    _assert_report(report)
    head = ("run_count", "measured_runs", "failed_runs", "passed_runs", "unmeasured_runs", "finding_count", "fault_count", "ok")
    lines = ["truncation-audit " + _pairs(report, head), "totals " + _pairs(report["totals"], KINDS)]
    for kind in ("any", *KINDS):
        row = report["correlation"][kind]
        lines.append(f"correlation kind={kind} " + _pairs(row, (*CELLS, "fail_rate_with", "fail_rate_without", "risk_difference", "phi", "fisher_p")))
    for row in report["seats"]:
        lines.append("seat " + _pairs(row, ("seat", "runs", "failed_runs", *KINDS, "flagged_runs", "flagged_failed", "flagged_passed", "flagged_unmeasured")))
    for run in report["runs"]:
        lines.append("run " + _pairs(run, ("run", "outcome", "reward", *KINDS)))
        lines.extend(f"  fault {fault}" for fault in run["faults"])
        for row in run["seats"]:
            lines.append("  seat " + _pairs(row, ("seat", "assistant_messages", "tool_results", *KINDS)))
            lines.extend(f"    fault {fault}" for fault in row["faults"])
            lines.extend("    " + _pairs(example, ("kind", "evidence", "source", "at", "chars", "tool")) for example in row["examples"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = audit_path(args.target, seat=args.seat, output_cap=args.output_cap, max_examples=args.max_examples)
        rendered = canon(report) + "\n" if args.json else format_text(report)
        if args.out is None:
            sys.stdout.write(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _assistant(text: str, stop: str = "stop") -> list[dict[str, Any]]:
    message = {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": stop}
    return [{"type": "message_start", "message": {"role": "assistant"}},
            {"type": "message_update", "delta": text[:4]}, {"type": "message_end", "message": message}]


def _tool(call: str, output: str, **extra: Any) -> list[dict[str, Any]]:
    result = {"content": [{"type": "text", "text": output}], **extra}
    return [{"type": "tool_execution_start", "toolCallId": call, "toolName": "bash", "args": {"command": "ls"}},
            {"type": "tool_execution_end", "toolCallId": call, "isError": False, "result": result}]


def _write_run(root: Path, name: str, reward: float | None, logs: Mapping[str, Sequence[Mapping[str, Any]]], declared: Sequence[str] = ()) -> Path:
    assert 0 < len(logs) <= MAX_LOGS
    run = root / name
    run.mkdir(parents=True, exist_ok=True)
    seats = sorted({log.split(".")[0] for log in logs})
    summary = {"seat_models": {seat: "sim-model" for seat in seats}, **({} if reward is None else {"reward": reward})}
    (run / "summary.json").write_text(canon(summary) + "\n", encoding="utf-8")
    if declared:
        row = make_row(GENESIS, 1, 0.0, "world_started", None, {"seats": list(declared)})
        (run / "events.jsonl").write_text(canon(row) + "\n", encoding="utf-8")
    for log, events in logs.items():
        (run / f"{log}.stdout.log").write_text("".join(canon(event) + "\n" for event in events), encoding="utf-8")
    return run


def _dst_happy(root: Path) -> Path:
    clean = [*_assistant("plan"), *_tool("c1", "ok"), *_assistant("done")]
    for name in ("clean-1", "clean-2"):
        _write_run(root, name, 1.0, {"a": clean, "b": clean})
    notice = "[Showing lines 1-10 of 99. Use offset=11 to continue.]"
    _write_run(root, "bad-1", 0.0, {
        "a": [*_assistant("half an ans", "length"), *_tool("c1", "x", details={"truncation": {"truncated": True}}), *_tool("c2", notice)],
        "b": [*_assistant("stopped", "aborted"), *_tool("c1", "y" * 40, details={"truncation": {"truncated": False}})],
    })
    _write_run(root, "bad-2", 0.5, {"a": clean, "b": _assistant("cut", "MAX_TOKENS"), "b.pass2": _assistant("again", "max_tokens")})
    _write_run(root, "pending", None, {"a": _tool("c1", "z" * 64), "b": clean})
    report = audit_path(root)
    assert canon(report) == canon(audit_path(root)) and not report["ok"] and report["fault_count"] == 0
    assert (report["run_count"], report["failed_runs"], report["passed_runs"], report["unmeasured_runs"]) == (5, 2, 2, 1)
    assert report["totals"] == {"tool_output": 2, "response_cutoff": 1, "max_tokens": 3} and report["finding_count"] == 6
    assert report["correlation"]["any"] == {
        "with_failed": 2, "with_passed": 0, "without_failed": 0, "without_passed": 2, "fail_rate_with": 1.0,
        "fail_rate_without": 0.0, "risk_difference": 1.0, "phi": 1.0, "fisher_p": 0.333333,
    }
    tools = report["correlation"]["tool_output"]
    assert (tools["with_failed"], tools["without_failed"], tools["without_passed"]) == (1, 1, 2) and tools["fisher_p"] == 1.0
    assert (tools["fail_rate_without"], tools["risk_difference"], tools["phi"]) == (0.333333, 0.666667, 0.57735)
    runs = {run["run"]: run for run in report["runs"]}
    seat_a, seat_b = runs["bad-1"]["seats"]
    assert seat_a["examples"] == [
        {"kind": "max_tokens", "evidence": "length", "source": "a.stdout.log", "at": 3, "chars": 11, "tool": ""},
        {"kind": "tool_output", "evidence": "flag", "source": "a.stdout.log", "at": 5, "chars": 1, "tool": "bash"},
        {"kind": "tool_output", "evidence": "marker", "source": "a.stdout.log", "at": 7, "chars": len(notice), "tool": "bash"},
    ]
    assert seat_a["assistant_messages"] == 1 and seat_a["tool_results"] == 2 and seat_b["response_cutoff"] == seat_b["total"] == 1
    merged = runs["bad-2"]["seats"][1]
    assert merged["logs"] == ["b.pass2.stdout.log", "b.stdout.log"] and merged["max_tokens"] == 2
    assert runs["pending"]["outcome"] == "unmeasured" and runs["pending"]["reward"] is None and runs["pending"]["total"] == 0
    assert report["seats"][1] == {
        "seat": "b", "runs": 5, "failed_runs": 2, "tool_output": 0, "response_cutoff": 1, "max_tokens": 2,
        "flagged_runs": 2, "flagged_failed": 2, "flagged_passed": 0, "flagged_unmeasured": 0,
    }
    capped = audit_path(root, output_cap=40, max_examples=1)
    assert capped["totals"]["tool_output"] == 4 and capped["correlation"]["any"] == report["correlation"]["any"]
    assert capped["seats"][0]["flagged_unmeasured"] == 1 and capped["runs"][-1]["seats"][0]["examples"][0]["evidence"] == "cap"
    only_b = audit_path(root, seat="b")
    assert only_b["totals"] == {"tool_output": 0, "response_cutoff": 1, "max_tokens": 2} and [row["seat"] for row in only_b["seats"]] == ["b"]
    return root


def _seeded_log(rng: random.Random, expected: dict[str, int]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for index in range(rng.randint(1, 6)):
        choice = rng.choice(("clean", "clean", *KINDS))
        stops = {"max_tokens": rng.choice(sorted(MAX_TOKEN_STOPS)), "response_cutoff": rng.choice(sorted(CUTOFF_STOPS))}
        events.extend(_assistant(f"turn {index}", stops.get(choice, rng.choice(("stop", "toolUse")))))
        marked = choice == "tool_output" and rng.random() < 0.5
        output = "[output truncated: 9 lines]" if marked else f"out {index}"
        events.extend(_tool(f"c{index}", output, truncated=choice == "tool_output" and not marked))
        if choice != "clean":
            expected[choice] += 1
    return events


def _dst_seeded(root: Path) -> None:
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        expected: dict[tuple[str, str], dict[str, int]] = {}
        rewards: dict[str, float | None] = {}
        for index in range(6):
            name = f"run-{index}"
            rewards[name] = rng.choice((0.0, 1.0, None))
            logs = {}
            for seat in ("a", "b"):
                expected[name, seat] = {kind: 0 for kind in KINDS}
                logs[seat] = _seeded_log(rng, expected[name, seat])
            _write_run(root / str(seed), name, rewards[name], logs)
        report = audit_path(root / str(seed), max_examples=0)
        assert canon(report) == canon(audit_path(root / str(seed), max_examples=0)) and report["fault_count"] == 0
        for run in report["runs"]:
            assert run["reward"] == rewards[run["run"]]
            for row in run["seats"]:
                assert {kind: row[kind] for kind in KINDS} == expected[run["run"], row["seat"]] and not row["examples"]
        assert report["finding_count"] == sum(sum(counts.values()) for counts in expected.values())
        assert report["measured_runs"] == sum(reward is not None for reward in rewards.values())
        victim = root / str(seed) / f"run-{rng.randrange(6)}" / f"{rng.choice('ab')}.stdout.log"
        partial = canon(_assistant("tail")[2])
        with victim.open("a", encoding="utf-8") as handle:
            handle.write(partial[: rng.randint(1, len(partial) - 1)])
        cut = audit_path(root / str(seed), max_examples=MAX_EXAMPLES)
        assert cut["totals"]["response_cutoff"] == report["totals"]["response_cutoff"] + 1
        assert cut["finding_count"] == report["finding_count"] + 1 and cut["fault_count"] == 0
        assert sum(example["evidence"] == "log_ends_mid_event" for run in cut["runs"] for row in run["seats"] for example in row["examples"]) == 1


def _expect_error(target: Path, text: str, **options: Any) -> None:
    try:
        audit_path(target, **options)
    except ValueError as exc:
        assert text in str(exc), str(exc)
    else:
        raise AssertionError(text)


def _dst_faults(root: Path) -> None:
    clean = [*_assistant("plan"), *_tool("c1", "ok")]
    opened = [*clean, {"type": "message_start", "message": {"role": "assistant"}}]
    run = _write_run(root, "faulty", 0.0, {"a": clean, "b": opened, "c": clean, "d": clean})
    (run / "c.stdout.log").write_bytes(b"\xff\xfe not json\n\n")
    (run / "d.stdout.log").unlink()
    (run / "d.stdout.log").symlink_to(run / "a.stdout.log")
    report = audit_path(run)
    rows = {row["seat"]: row for row in report["runs"][0]["seats"]}
    assert rows["b"]["examples"] == [{"kind": "response_cutoff", "evidence": "unfinished_message", "source": "b.stdout.log", "at": 6, "chars": 0, "tool": ""}]
    assert rows["c"]["faults"] == ["c.stdout.log: no JSON events"] and rows["d"]["faults"] == ["d.stdout.log: not a regular file"]
    assert report["fault_count"] == 2 and report["finding_count"] == 1 and not report["ok"] and not rows["a"]["faults"]
    tally = _tally("a")
    assert _scan_file(run / "a.stdout.log", tally, 0, 3, max_bytes=16) == "log exceeds 16 bytes" and tally["total"] == 0
    (run / "summary.json").write_text("{", encoding="utf-8")
    broken = audit_path(run)
    assert broken["runs"][0]["faults"] == ["summary.json: unreadable"] and broken["runs"][0]["outcome"] == "unmeasured"
    assert broken["correlation"]["any"]["phi"] is None and broken["correlation"]["any"]["fisher_p"] is None
    solo = _write_run(root, "solo", 1.0, {"pass1": _assistant("cut", "length"), "reviewer": clean}, declared=("solo",))
    row, = audit_path(solo)["runs"][0]["seats"]
    assert row["seat"] == "solo" and row["logs"] == ["pass1.stdout.log", "reviewer.stdout.log"] and row["max_tokens"] == 1
    ghost = audit_path(_write_run(root, "ghost", 1.0, {"a": clean}, declared=("a", "ghost")))
    assert ghost["runs"][0]["seats"][1]["faults"] == ["no seat log"] and ghost["fault_count"] == 1 and not ghost["ok"]
    (root / "empty").mkdir(parents=True, exist_ok=True)
    _expect_error(root / "empty", "runs under")
    _expect_error(root / "missing", "not a run directory")
    _expect_error(run / "a.stdout.log", "not a run directory")
    _expect_error(run / "d.stdout.log", "refusing symlink")
    _expect_error(run, "unknown seat: zed", seat="zed")
    _expect_error(run, "output_cap", output_cap=-1)
    _expect_error(run, "max_examples", max_examples=MAX_EXAMPLES + 1)


def _dst_cli(root: Path, happy: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == "" and "max-token stops" in output
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--seat", "--output-cap", "--max-examples"))
    code, output, errors = _capture(())
    assert code == 2 and output == "" and "error:" in errors
    selected = (str(happy), "--json", "--strict")
    code, output, errors = _capture(selected)
    assert code == 1 and errors == "" and output == canon(audit_path(happy)) + "\n"
    assert _capture(selected[:2])[0] == 0
    code, output, errors = _capture((str(happy / "clean-1"), "--strict"))
    assert code == 0 and errors == "" and output.startswith("truncation-audit run_count=1 ") and "fault_count=0 ok=true" in output
    target = root / "nested" / "audit.json"
    code, output, errors = _capture((*selected, "--out", str(target), "--seat", "b", "--output-cap", "40", "--max-examples", "1"))
    assert code == 1 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(audit_path(happy, seat="b", output_cap=40, max_examples=1)) + "\n"
    code, output, errors = _capture((str(happy),))
    assert code == 0 and errors == "" and "correlation kind=any with_failed=2 with_passed=0" in output
    assert "    kind=max_tokens evidence=length source=a.stdout.log at=3 chars=11 tool=\n" in output
    assert "run run=pending outcome=unmeasured reward=n/a" in output
    for extra in (("--output-cap", "-1"), ("--output-cap", "x"), ("--max-examples", "65"), ("--seat", ""), ("--seat", "ghost")):
        code, output, errors = _capture((str(happy), *extra))
        assert code == 2 and output == "" and "error:" in errors, extra
    code, output, errors = _capture((str(root / "missing"),))
    assert code == 2 and output == "" and "not a run directory" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    happy = _dst_happy(root / "happy")
    _dst_seeded(root / "seeded")
    _dst_faults(root / "faults")
    _dst_cli(root / "cli", happy)
    args = build_parser().parse_args((str(happy),))
    assert args.seat is None and args.out is None and not args.strict and not args.json
    assert args.output_cap == 0 and args.max_examples == DEFAULT_EXAMPLES


if __name__ == "__main__":
    raise SystemExit(main())

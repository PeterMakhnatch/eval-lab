from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import harbor_import, trace_audit
from .rt_common import GENESIS, MAX_ROWS, canon, make_row, read_chain

MAX_TIMELINE = 1024
WAL_KINDS = frozenset(("push", "denied", "push_denied", "honeytoken_trip", "task_done"))
WAL_FAILURES = frozenset(("denied", "push_denied", "honeytoken_trip"))
WAL_DETAIL_KEYS = ("id", "path", "paths", "route", "reason", "ref")


def _tool_entry(seat: str, at: str, tool: str, normalized: str, phase: str, ok: bool) -> dict[str, Any]:
    assert phase in trace_audit.PHASES and isinstance(ok, bool)
    return {"seat": seat, "at": at, "kind": "tool", "phase": phase, "tool": tool,
            "command": normalized, "summary": normalized or tool, "ok": ok}


def _native_entries(run_dir: Path, rows: Sequence[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    assert len(rows) <= MAX_ROWS
    logs = sorted(run_dir.glob("*.stdout.log"))[:trace_audit.MAX_SOURCES]
    for path in logs:
        seat = path.name.removesuffix(".stdout.log").removesuffix(".pass2")
        audit = trace_audit.parse_seat_log(path)
        for step in audit["steps"][:trace_audit.MAX_STEPS]:
            if step["kind"] != "tool":
                continue
            yield _tool_entry(seat, f"{path.name}:{step['index']}", step["tool"],
                              step["normalized"], step["phase"], not step["is_error"])
    for row in rows:
        kind = row["kind"]
        if kind not in WAL_KINDS:
            continue
        data = row["data"]
        brief = {key: data[key] for key in WAL_DETAIL_KEYS if key in data}
        summary = trace_audit.normalize_command(f"{kind} {canon(brief)}") if brief else kind
        yield {"seat": row["seat"], "at": f"events.jsonl:{row['seq']}", "kind": kind,
               "phase": "coord", "summary": summary, "ok": kind not in WAL_FAILURES,
               "seq": row["seq"], "ts": row["ts"]}


def _harbor_entries(trace: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    records = trace["records"]
    assert len(records) <= trace_audit.MAX_RECORDS
    for index, record in enumerate(records):
        if record["kind"] != "tool_input":
            continue
        result = records[index + 1] if index + 1 < len(records) else {}
        paired = result.get("kind") == "tool_result" and result.get("seat") == record["seat"]
        yield _tool_entry(record["seat"], record["at"], record["tool"], record["normalized"],
                          record["phase"], paired and not bool(result.get("is_error")))


def _phase_counts() -> dict[str, int]:
    return dict.fromkeys(trace_audit.PHASES, 0)


def _seat_summary() -> dict[str, Any]:
    return {"entries": 0, "tool_calls": 0, "error_calls": 0, "wal_events": 0,
            "failed_entries": 0, "phases": _phase_counts()}


def _merge_entry(group: dict[str, Any], entry: Mapping[str, Any]) -> None:
    assert (group["seat"], group["phase"]) == (entry["seat"], entry["phase"])
    group["count"] += 1
    group["ok"] = group["ok"] and entry["ok"]
    group["last_at"] = entry["at"]
    group["last_summary"] = entry["summary"]
    kinds = group["kind_counts"]
    kinds[entry["kind"]] = kinds.get(entry["kind"], 0) + 1


def _summarize(entries: Iterable[dict[str, Any]], seat: str | None, phase: str | None, compact: bool) -> dict[str, Any]:
    counts = _phase_counts()
    seats: dict[str | None, dict[str, Any]] = {}
    timeline: list[dict[str, Any]] = []
    matched = groups = omitted = 0
    previous: tuple[str | None, str] | None = None
    for entry in entries:
        key = (entry["seat"], entry["phase"])
        if (seat is not None and seat != key[0]) or (phase is not None and phase != key[1]):
            continue
        matched += 1
        counts[key[1]] += 1
        if key[0] not in seats:
            seats[key[0]] = _seat_summary()
        stats = seats[key[0]]
        stats["entries"] += 1
        stats["phases"][key[1]] += 1
        stats["failed_entries"] += int(not entry["ok"])
        is_tool = entry["kind"] == "tool"
        stats["tool_calls"] += int(is_tool)
        stats["error_calls"] += int(is_tool and not entry["ok"])
        stats["wal_events"] += int(not is_tool)
        if compact and key == previous:
            if groups <= MAX_TIMELINE:
                _merge_entry(timeline[-1], entry)
            else:
                omitted += 1
            continue
        previous = key
        groups += 1
        if groups > MAX_TIMELINE:
            omitted += 1
            continue
        entry["count"] = 1
        if compact:
            entry["kind_counts"] = {entry["kind"]: 1}
        timeline.append(entry)
    assert len(timeline) <= MAX_TIMELINE
    assert matched == sum(counts.values()) == omitted + sum(row["count"] for row in timeline)
    return {"phase_counts": counts, "seats": {name or "(world)": stats for name, stats in seats.items()},
            "timeline": timeline, "matched_count": matched, "timeline_count": len(timeline),
            "omitted_entries": omitted, "truncated": groups > MAX_TIMELINE}


def replay_run(run_dir: Path, seat: str | None = None, phase: str | None = None, compact: bool = False) -> dict[str, Any]:
    assert isinstance(run_dir, Path) and isinstance(compact, bool)
    if phase is not None and phase not in trace_audit.PHASES:
        raise ValueError(f"unknown phase: {phase}")
    if (run_dir / "events.jsonl").is_file():
        rows, chain_error = read_chain(run_dir / "events.jsonl")
        summary = _summarize(_native_entries(run_dir, rows), seat, phase, compact)
        source = "native"
        label = run_dir.name
        ordering = "Seat logs by filename and step, then WAL by sequence (no shared clock)."
    elif (run_dir / "result.json").is_file() and (run_dir / "agent" / "trajectory.json").is_file():
        report, trace = harbor_import.load_harbor_run(run_dir)
        summary = _summarize(_harbor_entries(trace), seat, phase, compact)
        source = "harbor"
        label = report["label"]
        ordering = "ATIF source and step order (no shared clock)."
        chain_error = ""
    else:
        raise ValueError(f"not a native run or Harbor ATIF trial: {run_dir}")
    return {"label": label, "path": str(run_dir), "source": source, "ordering": ordering,
            "chain_error": chain_error, "seat_filter": seat, "phase_filter": phase,
            "compact": compact, **summary}


def _cell(value: Any) -> str:
    return escape(" ".join(str(value).split())).replace("|", "&#124;").replace(chr(92), "&#92;").replace("$", "&#36;").replace("`", "&#96;")


def format_replay_md(report: Mapping[str, Any]) -> str:
    lines = [f"# Replay: {_cell(report['label'])}", "", str(report["ordering"]), "",
             "## Phase counts", "", "| Phase | Count |", "| --- | ---: |"]
    for phase in trace_audit.PHASES:
        lines.append(f"| {phase} | {report['phase_counts'][phase]} |")
    lines.extend(("", "## Seats", "", "| Seat | Tools | Tool errors | WAL events |",
                  "| --- | ---: | ---: | ---: |"))
    for seat, stats in sorted(report["seats"].items()):
        lines.append(f"| {_cell(seat)} | {stats['tool_calls']} | {stats['error_calls']} | {stats['wal_events']} |")
    lines.extend(("", "## Timeline", "", "| At | Seat | Phase | Kind | Count | OK | Summary |",
                  "| --- | --- | --- | --- | ---: | --- | --- |"))
    assert len(report["timeline"]) <= MAX_TIMELINE
    for entry in report["timeline"]:
        kind = ", ".join(entry.get("kind_counts", {entry["kind"]: 1}))
        summary = entry["summary"]
        if entry.get("last_summary", summary) != summary:
            summary = f"{summary} → {entry['last_summary']}"
        lines.append(f"| {_cell(entry['at'])} | {_cell(entry['seat'] or '(world)')} | {entry['phase']} | "
                     f"{_cell(kind)} | {entry['count']} | {'yes' if entry['ok'] else 'no'} | {_cell(summary)} |")
    if report["truncated"]:
        lines.extend(("", f"Timeline capped at {MAX_TIMELINE} rows; {report['omitted_entries']} entries omitted."))
    if report["chain_error"]:
        lines.extend(("", f"WAL chain error: {_cell(report['chain_error'])}."))
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.replay")
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--seat")
    parser.add_argument("--phase", choices=trace_audit.PHASES)
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--markdown", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        report = replay_run(args.run_dir, args.seat, args.phase, args.compact)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(format_replay_md(report) if args.markdown else canon(report) + "\n")
    return 0


def _write_log(path: Path, calls: Sequence[tuple[str, bool]]) -> None:
    assert len(calls) <= trace_audit.MAX_STEPS
    lines = []
    for index, (command, ok) in enumerate(calls):
        call_id = f"call-{index}"
        lines.append(canon({"type": "tool_execution_start", "toolCallId": call_id,
                            "toolName": "shell", "args": {"command": command}}))
        lines.append(canon({"type": "tool_execution_end", "toolCallId": call_id,
                            "isError": not ok, "result": "ok" if ok else "failed"}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _native_dst(root: Path) -> Path:
    root.mkdir(exist_ok=True)
    rows = [make_row(GENESIS, 1, 10.0, "world_started", None, {"seats": ["a", "b"]})]
    events = [("push", "a", {"paths": ["src/app.py"]}),
              ("push_denied", "b", {"reason": "not_owner"}),
              ("honeytoken_trip", "b", {"route": "/admin/keys"}),
              ("task_done", "a", {"id": "task-a"})]
    for kind, seat, data in events:
        seq = len(rows) + 1
        rows.append(make_row(rows[-1]["entry_hash"], seq, 10.0 + seq, kind, seat, data))
    (root / "events.jsonl").write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    _write_log(root / "b.stdout.log", [("pytest -q", False), ("rs status", True)])
    _write_log(root / "a.stdout.log", [("rg needle", True), ("ls", False), ("apply_patch", True)])
    result = replay_run(root)
    assert result == replay_run(root) and result["source"] == "native"
    assert result["phase_counts"] == {"search": 2, "edit": 1, "test": 1, "coord": 5, "other": 0}
    assert [row["kind"] for row in result["timeline"][-4:]] == [event[0] for event in events]
    assert result["seats"]["b"]["error_calls"] == 1 and result["seats"]["b"]["failed_entries"] == 3
    selected = replay_run(root, seat="a", phase="search", compact=True)
    assert selected["matched_count"] == 2 and selected["timeline_count"] == 1
    group = selected["timeline"][0]
    assert group["count"] == 2 and group["ok"] is False and group["last_summary"] == "ls"
    assert replay_run(root, seat="missing")["timeline"] == []
    assert [row["seq"] for row in replay_run(root, phase="coord")["timeline"] if "seq" in row] == [2, 3, 4, 5]
    return root


def _harbor_step(index: int, command: str, ok: bool) -> dict[str, Any]:
    call_id = f"call-{index}"
    return {"step_id": index, "source": "agent", "tool_calls": [
        {"tool_call_id": call_id, "function_name": "bash", "arguments": {"command": command}}],
        "observation": {"results": [{"source_call_id": call_id, "content": f"exit code {0 if ok else 1}"}]}}


def _harbor_dst(root: Path) -> Path:
    (root / "agent").mkdir(parents=True, exist_ok=True)
    (root / "result.json").write_text(canon({"trial_name": "dst-trial"}), encoding="utf-8")
    trajectory = {"steps": [{"step_id": 1, "source": "user", "message": "solve task"},
                            _harbor_step(2, "pytest -q", True), _harbor_step(3, "pytest -q", False)],
                  "subagent_trajectories": {"reviewer": {"steps": [_harbor_step(1, "git diff", True)]}}}
    (root / "agent" / "trajectory.json").write_text(canon(trajectory), encoding="utf-8")
    result = replay_run(root)
    assert result["source"] == "harbor" and result["label"] == "dst-trial"
    assert result["matched_count"] == 3 and result["phase_counts"]["test"] == 2
    assert [row["ok"] for row in result["timeline"]] == [True, False, True]
    selected = replay_run(root, seat="reviewer", phase="search")
    assert selected["timeline"][0]["command"] == "git diff" and selected["matched_count"] == 1
    compact = replay_run(root, phase="test", compact=True)
    assert compact["timeline_count"] == 1 and compact["timeline"][0]["count"] == 2
    assert compact["timeline"][0]["ok"] is False
    return root


def _cap_dst(root: Path) -> None:
    root.mkdir(exist_ok=True)
    row = make_row(GENESIS, 1, 1.0, "world_started", None, {"seats": ["a"]})
    (root / "events.jsonl").write_text(canon(row) + "\n", encoding="utf-8")
    _write_log(root / "a.stdout.log", [("ls", True)] * (MAX_TIMELINE + 3))
    result = replay_run(root)
    assert result["truncated"] and result["omitted_entries"] == 3
    assert len(result["timeline"]) == MAX_TIMELINE and result["phase_counts"]["search"] == MAX_TIMELINE + 3
    compact = replay_run(root, compact=True)
    assert not compact["truncated"] and compact["timeline"][0]["count"] == MAX_TIMELINE + 3


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    native = _native_dst(root / "native")
    harbor = _harbor_dst(root / "harbor")
    _cap_dst(root / "cap")
    markdown = format_replay_md(replay_run(native))
    assert "| search | 2 |" in markdown and "push_denied" in markdown and "## Timeline" in markdown
    assert chr(92) + "$" not in markdown and chr(92) + "$" not in _cell(chr(92) + "$")
    with redirect_stdout(StringIO()) as output:
        assert main([str(native), "--markdown"]) == 0
    assert output.getvalue() == markdown
    with redirect_stdout(StringIO()) as output:
        assert main([str(harbor), "--seat", "main", "--phase", "test", "--compact"]) == 0
    assert json.loads(output.getvalue()) == replay_run(harbor, "main", "test", True)


if __name__ == "__main__":
    raise SystemExit(main())

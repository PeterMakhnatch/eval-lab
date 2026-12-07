from __future__ import annotations

import argparse
import json
import math
import re
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import builder, harbor_import, localization_score, spec, store, trace_audit
from .rt_common import GENESIS, canon, make_row, normalize_claim, read_chain

SCHEMA = 1
MAX_RUNS = 256
MAX_SEATS = 64
MAX_SEAT_LOGS = 6
MAX_EXAMPLES = 32
MAX_OVERRIDE_FILES = 2_000
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROS_PER_SECOND = 1_000_000
EXIT_CODE_RE = re.compile(r"exit code\s*:?\s*(-?\d+)", re.IGNORECASE)


class Access(NamedTuple):
    at: int | None
    seat: str
    order: int
    reads: tuple[str, ...]
    writes: tuple[str, ...]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.blind_edits",
        description="Flag writes to existing files made without a current same-seat read.",
    )
    parser.add_argument("target", type=Path, help="Native run, Harbor trial, or parent directory")
    parser.add_argument("--existing", type=Path, help="JSON array overriding the initial existing-file set")
    parser.add_argument("--task", help="Override the task name used for seed-file lookup")
    parser.add_argument("--model", help="Report only seats using this model")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on blind edits or invalid evidence")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _native_stamp(raw: Any) -> int | None:
    if type(raw) not in (int, float) or not math.isfinite(raw):
        return None
    if not -62_135_596_800_000 <= raw <= 253_402_300_799_999:
        return None
    return round(raw * 1000)


def _atif_stamp(raw: Any) -> int | None:
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is None:
            return None
        delta = stamp - EPOCH
        return (delta.days * 86400 + delta.seconds) * MICROS_PER_SECOND + delta.microseconds
    except (ValueError, OverflowError, OSError):
        return None


def _verdict(reward: Any) -> tuple[float | None, str]:
    if reward is None:
        return None, "unmeasured"
    if type(reward) not in (int, float) or not math.isfinite(reward):
        raise ValueError("run reward must be a finite number or null")
    value = float(reward)
    return value, "pass" if value == 1.0 else "fail"


def _optional_object(path: Path) -> dict[str, Any]:
    return localization_score._object(path) if path.is_file() else {}


def _override(path: Path | None) -> set[str] | None:
    if path is None:
        return None
    value = json.loads(localization_score._read_text(path))
    if not isinstance(value, list) or not 0 < len(value) <= MAX_OVERRIDE_FILES:
        raise ValueError("existing files must be a nonempty JSON array")
    if any(not isinstance(item, str) or normalize_claim(item) != item or item.endswith("/") for item in value):
        raise ValueError("invalid existing-file path")
    if len(set(value)) != len(value):
        raise ValueError("existing-file paths must be unique")
    return set(value)


def _catalog() -> dict[str, spec.TaskContent]:
    result: dict[str, spec.TaskContent] = {}
    for content in builder.all_contents():
        result[content.name] = content
        for mode in content.modes:
            result[spec.task_dir_name(content, mode)] = content
    assert len(result) <= 512
    return result


def _existing(
    task: str, catalog: Mapping[str, spec.TaskContent], override: set[str] | None
) -> set[str]:
    if override is not None:
        return set(override)
    content = catalog.get(task.removeprefix("repo-suites/"))
    if content is None:
        raise ValueError(f"no seed-file manifest for task {task!r}; provide --existing")
    existing = set(content.seed_files)
    if not existing:
        raise ValueError(f"task {task!r} has no seed files")
    return existing


def _file_access(tool: str, args: Mapping[str, Any], known: set[str]) -> tuple[set[str], set[str]]:
    reads, writes = localization_score._access(tool, args, known)
    assert len(reads) <= spec.MAX_FILES and len(writes) <= spec.MAX_FILES
    return reads, writes


def _native_accesses(path: Path, seat: str, known: set[str]) -> list[Access]:
    text = localization_score._read_text(path)
    pending: dict[str, tuple[int | None, str, Mapping[str, Any]]] = {}
    result: list[Access] = []
    for number, line in enumerate(StringIO(text), 1):
        if number > trace_audit.MAX_LOG_LINES:
            raise ValueError(f"too many log lines: {path}")
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError(f"invalid event: {path}:{number}")
        kind = event.get("type")
        if kind == "tool_execution_start":
            args, call_id = event.get("args"), event.get("toolCallId")
            if not isinstance(args, dict) or not isinstance(call_id, str) or not call_id or call_id in pending:
                raise ValueError(f"invalid tool call: {path}:{number}")
            if len(pending) >= localization_score.MAX_CALLS:
                raise ValueError(f"too many pending tool calls: {path}")
            pending[call_id] = (_native_stamp(event.get("timestamp")), str(event.get("toolName", "")), args)
        elif kind == "tool_execution_end":
            call_id = event.get("toolCallId")
            call = pending.pop(call_id, None) if isinstance(call_id, str) else None
            if call is None:
                raise ValueError(f"missing tool start: {path}:{number}")
            if event.get("isError", False):
                continue
            started, tool, args = call
            at = started if started is not None else _native_stamp(event.get("timestamp"))
            reads, writes = _file_access(tool, args, known)
            if reads or writes:
                result.append(Access(at, seat, len(result), tuple(sorted(reads)), tuple(sorted(writes))))
    if pending:
        raise ValueError(f"incomplete log: {path}")
    return result


def _native_logs(run: Path, seat: str, models: Mapping[str, str]) -> list[Path]:
    names = [seat, f"{seat}.pass2"]
    if seat == "solo":
        names.extend(("pass1", "pass2", "writer", "reviewer"))
    if seat == "writer" and "reviewer" in models:
        names.append("pass2")
    paths: list[Path] = []
    for name in names[:MAX_SEAT_LOGS]:
        path = run / f"{name}.stdout.log"
        if path not in paths and (path.is_file() or not paths):
            paths.append(path)
    return paths


def _native(
    path: Path, catalog: Mapping[str, spec.TaskContent], override: set[str] | None, task_override: str | None
) -> dict[str, Any]:
    summary = localization_score._object(path / "summary.json")
    details = _optional_object(path / "details.json")
    rows, error = read_chain(path / "events.jsonl")
    if error or not rows or rows[0].get("kind") != "world_started":
        raise ValueError(f"invalid event chain: {error or 'missing world_started'}")
    started = rows[0]["data"]
    task = str(task_override or details.get("task") or summary.get("task") or started.get("task") or "")
    mode = str(details.get("mode") or summary.get("mode") or started.get("mode") or "")
    orchestration = str(summary.get("orchestration_mode") or "")
    mode = orchestration if mode == "solo" and orchestration in ("sequential", "review-loop") else mode
    models = summary.get("seat_models")
    if not isinstance(models, dict) or not 0 < len(models) <= MAX_SEATS:
        raise ValueError("missing or invalid seat_models")
    if any(not isinstance(seat, str) or not seat or not isinstance(model, str) or not model
           for seat, model in models.items()):
        raise ValueError("invalid seat or model name")
    existing = _existing(task, catalog, override)
    accesses = {}
    for seat in sorted(models):
        accesses[seat] = [
            access for log in _native_logs(path, seat, models)
            for access in _native_accesses(log, seat, existing)
        ]
    reward, verdict = _verdict(details.get("reward", summary.get("reward")))
    return _run_report(str(summary.get("label") or path.name), path, task, mode, reward, verdict,
                       models, accesses, existing)


def _harbor_accesses(trajectory: Mapping[str, Any], seat: str, known: set[str]) -> list[Access]:
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or len(steps) > trace_audit.MAX_STEPS:
        raise ValueError("invalid or oversized trajectory steps")
    result: list[Access] = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("invalid trajectory step")
        if step.get("source") in ("user", "system"):
            continue
        calls = step.get("tool_calls") or []
        observation = step.get("observation") or {}
        if not isinstance(calls, list) or len(calls) > localization_score.MAX_CALLS or not isinstance(observation, dict):
            raise ValueError("invalid trajectory tool calls")
        raw_results = observation.get("results") or []
        if not isinstance(raw_results, list) or len(raw_results) > localization_score.MAX_CALLS:
            raise ValueError("invalid trajectory tool results")
        results = {item.get("source_call_id"): item for item in raw_results
                   if isinstance(item, dict) and isinstance(item.get("source_call_id"), str)}
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("arguments"), dict):
                raise ValueError("invalid trajectory tool call")
            call_id = call.get("tool_call_id")
            observed = results.get(call_id) if isinstance(call_id, str) else None
            if observed is None:
                raise ValueError("tool call without matching observation")
            content = str(observed.get("content") or "")
            codes = EXIT_CODE_RE.findall(content)
            if observed.get("is_error") or any(int(code) != 0 for code in codes):
                continue
            reads, writes = _file_access(str(call.get("function_name") or ""), call["arguments"], known)
            if reads or writes:
                at = _atif_stamp(step.get("timestamp"))
                result.append(Access(at, seat, len(result), tuple(sorted(reads)), tuple(sorted(writes))))
    return result


def _harbor_reward(result: Mapping[str, Any]) -> Any:
    verifier = result.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    if not isinstance(rewards, Mapping):
        return None
    if "reward" in rewards:
        return rewards["reward"]
    for value in list(rewards.values())[:MAX_SEATS]:
        if type(value) in (int, float):
            return value
    return None


def _harbor(
    path: Path, catalog: Mapping[str, spec.TaskContent], override: set[str] | None, task_override: str | None
) -> dict[str, Any]:
    result = localization_score._object(path / "result.json")
    trajectory = localization_score._object(path / "agent" / "trajectory.json")
    task = str(task_override or result.get("task_name") or path.parent.name)
    existing = _existing(task, catalog, override)
    default_model = harbor_import._extract_model(result, trajectory)
    entries = [("main", trajectory), *harbor_import._subagent_entries(trajectory.get("subagent_trajectories"))]
    if not 0 < len(entries) <= MAX_SEATS:
        raise ValueError("invalid seat count")
    models: dict[str, str] = {}
    accesses: dict[str, list[Access]] = {}
    for index, (raw_name, entry) in enumerate(entries):
        name = f"{raw_name}-{index}" if raw_name in models else raw_name
        if not name or name in models:
            raise ValueError("invalid or duplicate seat name")
        model = harbor_import._extract_model({}, entry)
        models[name] = default_model if model == "unknown" else model
        accesses[name] = _harbor_accesses(entry, name, existing)
    reward, verdict = _verdict(_harbor_reward(result))
    mode = "harbor-multi" if len(entries) > 1 else "harbor"
    return _run_report(str(result.get("trial_name") or path.name), path, task, mode, reward, verdict,
                       models, accesses, existing)


def _ordered(accesses: Mapping[str, list[Access]]) -> list[Access]:
    flat = [Access(event.at, seat, order, event.reads, event.writes)
            for seat, events in accesses.items() for order, event in enumerate(events)]
    if len(accesses) == 1:
        return [Access(event.order if event.at is None else event.at, event.seat, event.order,
                       event.reads, event.writes) for event in flat]
    if any(event.at is None for event in flat):
        raise ValueError("missing timestamp for cross-seat file access")
    return sorted(flat, key=lambda event: (event.at, event.seat, event.order))


def _new_seat(seat: str, model: str) -> dict[str, Any]:
    return {"seat": seat, "model": model, "read_count": 0, "existing_writes": 0,
            "new_file_writes": 0, "unread_writes": 0, "stale_writes": 0,
            "files_read": set(), "files_written": set(), "blind_examples": []}


def _record_blind(row: dict[str, Any], event: Access, path: str, kind: str, change: tuple[int, str] | None) -> None:
    row[f"{kind}_writes"] += 1
    if len(row["blind_examples"]) < MAX_EXAMPLES:
        row["blind_examples"].append({"path": path, "kind": kind, "at": event.at,
                                      "changed_by": change[1] if change else None})


def _rate(numerator: int, denominator: int) -> float:
    assert 0 <= numerator <= denominator
    return round(numerator / denominator, 6) if denominator else 0.0


def _score_seats(
    models: Mapping[str, str], accesses: Mapping[str, list[Access]], existing: set[str]
) -> list[dict[str, Any]]:
    rows = {seat: _new_seat(seat, model) for seat, model in models.items()}
    last_read: dict[str, dict[str, int]] = {seat: {} for seat in models}
    changes: dict[str, dict[str, int]] = {}
    for event in _ordered(accesses):
        assert event.at is not None and event.seat in rows
        row = rows[event.seat]
        for path in event.reads:
            row["read_count"] += 1
            row["files_read"].add(path)
            last_read[event.seat][path] = event.at
        for path in event.writes:
            row["files_written"].add(path)
            if path not in existing:
                row["new_file_writes"] += 1
                continue
            row["existing_writes"] += 1
            read_at = last_read[event.seat].get(path)
            external = [(at, seat) for seat, at in changes.get(path, {}).items()
                        if seat != event.seat and read_at is not None and read_at < at <= event.at]
            change = max(external, default=None)
            if read_at is None:
                _record_blind(row, event, path, "unread", None)
            elif change is not None:
                _record_blind(row, event, path, "stale", change)
            changes.setdefault(path, {})[event.seat] = event.at
    return [_final_seat(row) for _, row in sorted(rows.items())]


def _final_seat(row: dict[str, Any]) -> dict[str, Any]:
    blind = row["unread_writes"] + row["stale_writes"]
    return {**row, "files_read": sorted(row["files_read"]), "files_written": sorted(row["files_written"]),
            "blind_edits": blind, "blind_edit_rate": _rate(blind, row["existing_writes"])}


def _run_report(
    label: str, path: Path, task: str, mode: str, reward: float | None, verdict: str,
    models: Mapping[str, str], accesses: Mapping[str, list[Access]], existing: set[str],
) -> dict[str, Any]:
    seats = _score_seats(models, accesses, existing)
    for row in seats:
        row.update({"run": label, "run_id": str(path), "task": task, "mode": mode,
                    "reward": reward, "verdict": verdict})
    return {"label": label, "path": str(path), "task": task, "mode": mode, "reward": reward,
            "verdict": verdict, "existing_file_count": len(existing), "seats": seats,
            "existing_writes": sum(row["existing_writes"] for row in seats),
            "blind_edits": sum(row["blind_edits"] for row in seats)}


def _rollup(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    verdicts = {str(row["run_id"]): str(row["verdict"]) for row in rows}
    writes = sum(int(row["existing_writes"]) for row in rows)
    blind = sum(int(row["blind_edits"]) for row in rows)
    return {"run_count": len(verdicts), "seat_count": len({(row["run_id"], row["seat"]) for row in rows}),
            "pass_count": sum(value == "pass" for value in verdicts.values()),
            "fail_count": sum(value == "fail" for value in verdicts.values()),
            "unmeasured_count": sum(value == "unmeasured" for value in verdicts.values()),
            "pass_rate": _rate(sum(value == "pass" for value in verdicts.values()), len(verdicts)),
            "read_count": sum(int(row["read_count"]) for row in rows),
            "existing_writes": writes, "new_file_writes": sum(int(row["new_file_writes"]) for row in rows),
            "unread_writes": sum(int(row["unread_writes"]) for row in rows),
            "stale_writes": sum(int(row["stale_writes"]) for row in rows),
            "blind_edits": blind, "blind_edit_rate": _rate(blind, writes)}


def _groups(rows: Sequence[Mapping[str, Any]], field: str) -> dict[str, Any]:
    names = sorted({str(row[field]) for row in rows})
    return {name: _rollup([row for row in rows if row[field] == name]) for name in names}


def _suites(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    keys = sorted({(str(row["task"]), str(row["mode"])) for row in rows})
    return [{"task": task, "mode": mode,
             **_rollup([row for row in rows if (row["task"], row["mode"]) == (task, mode)])}
            for task, mode in keys]


def build_report(
    target: Path, existing: Path | None = None, task: str | None = None, model: str | None = None
) -> dict[str, Any]:
    assert isinstance(target, Path)
    if model == "":
        raise ValueError("model filter must not be empty")
    override = _override(existing)
    catalog = _catalog()
    native = store._discover_native(target)
    harbor = harbor_import.discover_harbor_trials(target)
    if len(native) + len(harbor) > MAX_RUNS:
        raise ValueError(f"selection exceeds {MAX_RUNS} runs")
    runs: list[dict[str, Any]] = []
    findings: list[str] = []
    loaders = [(path, _native) for path in native] + [(path, _harbor) for path in harbor]
    for path, loader in loaders:
        try:
            run = loader(path, catalog, override, task)
            if model is not None:
                run["seats"] = [row for row in run["seats"] if row["model"] == model]
            if model is None or run["seats"]:
                runs.append(run)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            findings.append(f"{path.name}: {exc}")
    if not loaders:
        findings.append(f"no runs found: {target}")
    rows = [row for run in runs for row in run["seats"]]
    overall = _rollup(rows)
    return {"schema": SCHEMA, "ok": not findings, "filters": {"model": model, "task": task},
            **overall, "runs": runs, "by_seat": _groups(rows, "seat"), "by_model": _groups(rows, "model"),
            "by_suite": _suites(rows), "findings": findings,
            "method": "Successful tool reads precede writes in the same call. Only initial existing files enter the rate. "
                      "A write is unread without a prior same-seat read, or stale when another seat wrote after that read. "
                      "Cross-seat order uses timestamps; ties do not prove staleness. Strict fails on blind edits or findings."}


def _format_row(label: str, row: Mapping[str, Any]) -> str:
    return (f"{label}: blind={row['blind_edits']}/{row['existing_writes']} "
            f"rate={row['blind_edit_rate']:.3f} unread={row['unread_writes']} stale={row['stale_writes']} "
            f"new={row['new_file_writes']} runs={row['run_count']} pass={row['pass_count']} "
            f"fail={row['fail_count']} unmeasured={row['unmeasured_count']}")


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Blind edits: {report['blind_edits']}/{report['existing_writes']} "
             f"rate={report['blind_edit_rate']:.3f} runs={report['run_count']} seats={report['seat_count']}"]
    for run in report["runs"]:
        lines.append(f"{run['label']} task={run['task']} mode={run['mode']} verdict={run['verdict']} "
                     f"blind={run['blind_edits']}/{run['existing_writes']}")
        for row in run["seats"]:
            lines.append(f"  {row['seat']} ({row['model']}): blind={row['blind_edits']}/{row['existing_writes']} "
                         f"rate={row['blind_edit_rate']:.3f} unread={row['unread_writes']} stale={row['stale_writes']}")
    for model, row in report["by_model"].items():
        lines.append(_format_row(f"model {model}", row))
    for row in report["by_suite"]:
        lines.append(_format_row(f"suite {row['task']}/{row['mode']}", row))
    lines.extend(f"finding: {finding}" for finding in report["findings"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.target, args.existing, args.task, args.model)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return int(args.strict and (not report["ok"] or report["blind_edits"] > 0))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Any) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _call(call_id: str, command: str, at: int, error: bool = False) -> list[dict[str, Any]]:
    return [{"type": "tool_execution_start", "timestamp": at, "toolCallId": call_id,
             "toolName": "bash", "args": {"command": command}},
            {"type": "tool_execution_end", "timestamp": at + 1, "toolCallId": call_id,
             "isError": error, "result": {"content": [{"text": "ok"}]}}]


def _write_log(path: Path, calls: Sequence[dict[str, Any]]) -> None:
    path.write_text("\n".join(canon(event) for event in calls) + "\n", encoding="utf-8")


def _make_native(root: Path, name: str, models: Mapping[str, str], reward: int) -> Path:
    run = root / name
    run.mkdir(parents=True)
    row = make_row(GENESIS, 1, 1.0, "world_started", None,
                   {"task": "example", "mode": "team", "seats": list(models)})
    (run / "events.jsonl").write_text(canon(row) + "\n", encoding="utf-8")
    (run / "summary.json").write_text(canon({"label": name, "task": "example", "mode": "team",
                                               "reward": reward, "seat_models": models}), encoding="utf-8")
    return run


def _dst_blind_run(root: Path, existing: Path) -> Path:
    run = _make_native(root, "blind", {"a": "m1", "b": "m2"}, 0)
    a_calls = [*_call("a1", "cat src/a.py", 1000), *_call("a2", "echo a > src/a.py", 3000),
               *_call("a2b", "echo a > src/a.py", 3500), *_call("a3", "cat src/a.py", 4000),
               *_call("a4", "echo a > src/a.py", 5000), *_call("a5", "echo new > src/new.py", 5500)]
    b_calls = [*_call("b1", "echo b > src/a.py", 2000), *_call("b2", "cat src/a.py", 6000, True),
               *_call("b3", "echo b > src/a.py", 7000)]
    _write_log(run / "a.stdout.log", a_calls)
    _write_log(run / "b.stdout.log", b_calls)
    first = build_report(run, existing)
    assert canon(first) == canon(build_report(run, existing))
    assert first["ok"] and first["existing_writes"] == 5 and first["blind_edits"] == 4
    assert first["unread_writes"] == 2 and first["stale_writes"] == 2
    assert first["new_file_writes"] == 1 and first["blind_edit_rate"] == 0.8
    a, b = first["runs"][0]["seats"]
    assert a["verdict"] == "fail" and a["stale_writes"] == 2 and a["blind_edits"] == 2
    assert b["unread_writes"] == 2 and b["blind_edit_rate"] == 1.0
    assert first["by_model"]["m1"]["blind_edits"] == 2
    assert first["by_suite"][0]["fail_count"] == 1
    filtered = build_report(run, existing, model="m1")
    assert filtered["seat_count"] == 1 and filtered["stale_writes"] == 2
    return run


def _dst_cli(root: Path, existing: Path, blind: Path) -> None:
    clean = _make_native(root, "clean", {"solo": "m1"}, 1)
    _write_log(clean / "solo.stdout.log", [*_call("c1", "cat src/a.py", 1000),
                                           *_call("c2", "echo ok > src/a.py", 2000)])
    target = root / "nested" / "clean.json"
    argv = [str(clean), "--existing", str(existing), "--json", "--strict", "--out", str(target)]
    code, output, errors = _capture(lambda: main(argv))
    assert code == 0 and output == errors == ""
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["blind_edits"] == 0 and report["pass_count"] == 1
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(lambda: main([str(blind), "--existing", str(existing), "--json"]))
    assert code == 0 and errors == "" and json.loads(output)["blind_edits"] == 4
    code, _, errors = _capture(lambda: main([str(blind), "--existing", str(existing), "--strict"]))
    assert code == 1 and errors == ""
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == "" and "--existing" in output


def _dst_harbor(root: Path, existing: Path) -> None:
    trial = root / "harbor"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(canon({"task_name": "example", "trial_name": "harbor-pass",
        "agent_info": {"model_info": {"name": "m3"}},
        "verifier_result": {"rewards": {"reward": 1.0}}}), encoding="utf-8")
    steps = []
    for index, command in enumerate(("cat src/a.py", "echo ok > src/a.py"), 1):
        steps.append({"step_id": index, "source": "agent", "timestamp": f"2026-01-01T00:00:0{index}Z",
            "tool_calls": [{"tool_call_id": str(index), "function_name": "bash",
                            "arguments": {"command": command}}],
            "observation": {"results": [{"source_call_id": str(index), "content": "exit code 0"}]}})
    (trial / "agent" / "trajectory.json").write_text(canon({"steps": steps}), encoding="utf-8")
    report = build_report(trial, existing)
    assert report["ok"] and report["run_count"] == report["pass_count"] == 1
    assert report["existing_writes"] == 1 and report["blind_edits"] == 0
    assert report["by_model"]["m3"]["pass_rate"] == 1.0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    existing = root / "existing.json"
    existing.write_text(canon(["src/a.py"]), encoding="utf-8")
    blind = _dst_blind_run(root, existing)
    _dst_harbor(root, existing)
    _dst_cli(root, existing, blind)
    log = blind / "b.stdout.log"
    events = log.read_text(encoding="utf-8").splitlines()
    log.write_text("\n".join(events[:-1]) + "\n", encoding="utf-8")
    fault = build_report(blind, existing)
    assert not fault["ok"] and fault["run_count"] == 0
    assert "incomplete log" in fault["findings"][0]
    code, _, errors = _capture(lambda: main([str(blind), "--existing", str(existing), "--strict"]))
    assert code == 1 and errors == ""


if __name__ == "__main__":
    raise SystemExit(main())

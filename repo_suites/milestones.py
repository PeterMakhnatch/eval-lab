from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import harbor_import, store, trace_audit
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 4096
MAX_SEATS = 16_384
MAX_EVENTS = 1_000_000
MAX_TRACE_BYTES = 32 << 20
MAX_TOTAL_BYTES = 512 << 20
MICROS_PER_SECOND = 1_000_000
MILESTONES = ("first_edit", "first_test", "first_passing_check")
METRICS = ("seconds", "turns", "tokens_in", "tokens_out", "tokens_total")
PERCENTILES = (50, 90, 95, 99)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
EXIT_ZERO_RE = re.compile(r"\bexit code\s*[:=]?\s*0\b", re.IGNORECASE)


class Event(NamedTuple):
    micros: int | None
    kind: str
    phase: str = "other"
    call_id: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    passed: bool = False


class RunSeat(NamedTuple):
    run_key: str
    label: str
    task: str
    mode: str
    path: Path
    seat: str
    model: str


class Budget:
    def __init__(self) -> None:
        self.trace_bytes = 0
        self.events = 0

    def add_event(self) -> None:
        self.events += 1
        if self.events > MAX_EVENTS:
            raise ValueError(f"selection exceeds {MAX_EVENTS} trace events")


def _timestamp(raw: Any, *, millis: bool = False) -> int | None:
    if millis:
        if type(raw) not in (int, float) or not math.isfinite(raw):
            return None
        if not -62_135_596_800_000 <= raw <= 253_402_300_799_999:
            return None
        return round(raw * 1000)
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


def _phase(arguments: Any) -> str:
    command = arguments.get("command") if isinstance(arguments, Mapping) else None
    return trace_audit.classify_phase(command) if isinstance(command, str) else "other"


def _read_trace(path: Path, budget: Budget) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or linked trace: {path}")
    with path.open("rb") as handle:
        data = handle.read(MAX_TRACE_BYTES + 1)
    if len(data) > MAX_TRACE_BYTES:
        raise ValueError(f"trace exceeds byte limit: {path}")
    budget.trace_bytes += len(data)
    if budget.trace_bytes > MAX_TOTAL_BYTES:
        raise ValueError("selection exceeds total trace byte limit")
    return data.decode("utf-8")


def _append(events: list[Event], budget: Budget, event: Event) -> None:
    budget.add_event()
    events.append(event)


def _native_events(text: str, budget: Budget) -> list[Event]:
    events: list[Event] = []
    for number, line in enumerate(StringIO(text), 1):
        if number > trace_audit.MAX_LOG_LINES:
            raise ValueError("seat log exceeds line limit")
        if not line.strip():
            continue
        raw = json.loads(line)
        if not isinstance(raw, Mapping):
            raise ValueError("invalid seat log event")
        micros = _timestamp(raw.get("timestamp"), millis=True)
        kind = raw.get("type")
        if kind == "message_end" and isinstance(raw.get("message"), Mapping):
            message = raw["message"]
            if message.get("role") == "assistant":
                tokens_in, tokens_out = trace_audit._usage(raw, message)
                _append(events, budget, Event(micros, "turn", tokens_in=tokens_in, tokens_out=tokens_out))
            else:
                _append(events, budget, Event(micros, "marker"))
        elif kind == "tool_execution_start":
            call_id = str(raw.get("toolCallId") or f"line:{number}")
            _append(events, budget, Event(micros, "tool", _phase(raw.get("args")), call_id))
        elif kind == "tool_execution_end":
            call_id = str(raw.get("toolCallId") or "")
            _append(events, budget, Event(micros, "result", call_id=call_id, passed=not raw.get("isError", False)))
        else:
            _append(events, budget, Event(micros, "marker"))
    return events


def _metric(metrics: Mapping[str, Any], name: str) -> int:
    value = metrics.get(name)
    return value if type(value) is int and value >= 0 else 0


def _result_map(step: Mapping[str, Any]) -> dict[str, str]:
    observation = step.get("observation")
    results = observation.get("results") if isinstance(observation, Mapping) else None
    if not isinstance(results, list) or len(results) > 64:
        return {}
    return {
        str(item.get("source_call_id") or ""): str(item.get("content") or "")
        for item in results if isinstance(item, Mapping)
    }


def _atif_events(trajectory: Mapping[str, Any], budget: Budget) -> list[Event]:
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or len(steps) > trace_audit.MAX_STEPS:
        raise ValueError("invalid or oversized trajectory steps")
    events: list[Event] = []
    for step in steps:
        if not isinstance(step, Mapping):
            raise ValueError("invalid trajectory step")
        micros = _timestamp(step.get("timestamp"))
        if step.get("source") != "agent":
            _append(events, budget, Event(micros, "marker"))
            continue
        metrics = step.get("metrics")
        metrics = metrics if isinstance(metrics, Mapping) else {}
        tokens_in = _metric(metrics, "prompt_tokens")
        tokens_out = _metric(metrics, "completion_tokens")
        _append(events, budget, Event(micros, "turn", tokens_in=tokens_in, tokens_out=tokens_out))
        calls = step.get("tool_calls") or []
        if not isinstance(calls, list) or len(calls) > 64:
            raise ValueError("invalid or oversized step tool calls")
        results = _result_map(step)
        for call in calls:
            if not isinstance(call, Mapping):
                raise ValueError("invalid trajectory tool call")
            call_id = str(call.get("tool_call_id") or "")
            phase = _phase(call.get("arguments"))
            _append(events, budget, Event(micros, "tool", phase, call_id))
            output = results.get(call_id, "")
            passed = bool(output) and ("exit code" not in output.lower() or bool(EXIT_ZERO_RE.search(output)))
            _append(events, budget, Event(micros, "result", call_id=call_id, passed=passed))
    return events


def _load_seats(
    db: Path, task: str | None, mode: str | None, model: str | None, label: str | None
) -> list[RunSeat]:
    with closing(store._readonly(db)) as conn:
        rows = conn.execute(
            "SELECT runs.run_key,runs.label,runs.task,runs.mode,runs.path,seats.seat,"
            "COALESCE(seats.model,'unknown') FROM runs JOIN seats USING(run_key) "
            "WHERE (? IS NULL OR runs.task=?) AND (? IS NULL OR runs.mode=?) "
            "AND (? IS NULL OR COALESCE(seats.model,'unknown')=?) "
            "AND (? IS NULL OR runs.label=?) ORDER BY runs.run_key,seats.seat LIMIT ?",
            (task, task, mode, mode, model, model, label, label, MAX_SEATS + 1),
        ).fetchall()
    if len(rows) > MAX_SEATS:
        raise ValueError(f"selection exceeds {MAX_SEATS} seats; narrow filters")
    result = []
    for key, run_label, run_task, run_mode, path, seat, seat_model in rows:
        values = (key, run_label, run_task, run_mode, path, seat, seat_model)
        if not all(isinstance(value, str) and value for value in values):
            raise ValueError("run-seat row lacks required identity, source path, or model")
        result.append(RunSeat(key, run_label, run_task, run_mode, Path(path), seat, seat_model))
    if len({row.run_key for row in result}) > MAX_RUNS:
        raise ValueError(f"selection exceeds {MAX_RUNS} runs; narrow filters")
    return result


def _native_paths(row: RunSeat) -> list[Path]:
    names = [row.seat, f"{row.seat}.pass2"]
    if row.seat == "solo":
        names.extend(("pass1", "pass2", "writer", "reviewer"))
    paths: list[Path] = []
    seen: set[Path] = set()
    for name in names:
        path = row.path / f"{name}.stdout.log"
        if path not in seen and path.is_file() and not path.is_symlink():
            paths.append(path)
            seen.add(path)
    return paths[: trace_audit.MAX_SOURCES]


def _harbor_trajectories(path: Path, budget: Budget) -> dict[str, Mapping[str, Any]]:
    trajectory = json.loads(_read_trace(path / "agent" / "trajectory.json", budget))
    if not isinstance(trajectory, Mapping):
        raise ValueError("trajectory must be an object")
    result = {"main": trajectory}
    raw = trajectory.get("subagent_trajectories")
    entries = harbor_import._subagent_entries(raw)
    if raw is not None and len(entries) != len(raw):
        raise ValueError("invalid subagent trajectory")
    for index, (name, sub) in enumerate(entries, 1):
        seat = f"{name}-{index}" if name in result else name
        if not seat or seat in result:
            raise ValueError("invalid or duplicate seat name")
        result[seat] = sub
    return result


def _ordered(events: list[Event]) -> list[Event]:
    if all(event.micros is not None for event in events):
        return sorted(events, key=lambda event: event.micros if event.micros is not None else 0)
    return events


def _sample(event: Event, origin: int | None, turns: int, tokens_in: int, tokens_out: int) -> dict[str, Any]:
    seconds = None
    if event.micros is not None and origin is not None:
        seconds = round((event.micros - origin) / MICROS_PER_SECOND, 6)
        assert seconds >= 0
    return {
        "seconds": seconds,
        "turns": turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_total": tokens_in + tokens_out,
    }


def _seat_milestones(events: list[Event]) -> dict[str, dict[str, Any] | None]:
    ordered = _ordered(events)
    stamps = [event.micros for event in ordered if event.micros is not None]
    origin = min(stamps) if stamps else None
    turns = tokens_in = tokens_out = 0
    marks: dict[str, dict[str, Any] | None] = dict.fromkeys(MILESTONES)
    pending_tests: set[str] = set()
    for event in ordered:
        if event.kind == "turn":
            turns += 1
            tokens_in += event.tokens_in
            tokens_out += event.tokens_out
        elif event.kind == "tool":
            milestone = "first_edit" if event.phase == "edit" else "first_test" if event.phase == "test" else ""
            if milestone and marks[milestone] is None:
                marks[milestone] = _sample(event, origin, turns, tokens_in, tokens_out)
            if event.phase == "test" and marks["first_passing_check"] is None:
                pending_tests.add(event.call_id)
        elif event.kind == "result" and event.call_id in pending_tests:
            pending_tests.discard(event.call_id)
            if event.passed and marks["first_passing_check"] is None:
                marks["first_passing_check"] = _sample(event, origin, turns, tokens_in, tokens_out)
    return marks


def _distribution(values: Sequence[int | float], missing: int) -> dict[str, Any]:
    assert 0 <= len(values) <= MAX_SEATS and 0 <= missing <= MAX_SEATS
    ordered = sorted(values)
    count = len(ordered)
    result: dict[str, Any] = {"count": count, "missing": missing}
    result["min"] = ordered[0] if count else None
    result["max"] = ordered[-1] if count else None
    for percentile in PERCENTILES:
        result[f"p{percentile}"] = ordered[(percentile * count + 99) // 100 - 1] if count else None
    return result


def _model_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    milestones: dict[str, Any] = {}
    for milestone in MILESTONES:
        metrics: dict[str, Any] = {}
        for metric in METRICS:
            values = [row["milestones"][milestone][metric] for row in rows
                      if row["milestones"][milestone] is not None
                      and row["milestones"][milestone][metric] is not None]
            metrics[metric] = _distribution(values, len(rows) - len(values))
        milestones[milestone] = metrics
    complete = sum(row["complete"] for row in rows)
    return {"seat_count": len(rows), "complete_seats": complete, "milestones": milestones}


def _empty_seat(row: RunSeat) -> dict[str, Any]:
    return {
        "run_key": row.run_key, "label": row.label, "task": row.task, "mode": row.mode,
        "seat": row.seat, "model": row.model, "milestones": dict.fromkeys(MILESTONES),
        "complete": False, "measured": False,
    }


def analyze_milestones(
    db: Path, task: str | None = None, mode: str | None = None,
    model: str | None = None, label: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db, Path)
    for name, value in (("task", task), ("mode", mode), ("model", model), ("label", label)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be a non-empty string")
    selected = _load_seats(db, task, mode, model, label)
    grouped: dict[str, list[RunSeat]] = {}
    for row in selected:
        grouped.setdefault(row.run_key, []).append(row)
    budget = Budget()
    seat_rows: list[dict[str, Any]] = []
    for rows in grouped.values():
        first = rows[0]
        trajectories = _harbor_trajectories(first.path, budget) if first.mode in ("harbor", "harbor-multi") else {}
        for row in rows:
            if first.mode in ("harbor", "harbor-multi"):
                trajectory = trajectories.get(row.seat)
                events = _atif_events(trajectory, budget) if trajectory is not None else []
            else:
                events = []
                for path in _native_paths(row):
                    events.extend(_native_events(_read_trace(path, budget), budget))
            marks = _seat_milestones(events)
            complete = all(mark is not None and mark["seconds"] is not None for mark in marks.values())
            seat_rows.append({
                "run_key": row.run_key, "label": row.label, "task": row.task, "mode": row.mode,
                "seat": row.seat, "model": row.model, "milestones": marks,
                "complete": complete, "measured": bool(events),
            })
    models: dict[str, list[Mapping[str, Any]]] = {}
    for row in seat_rows:
        models.setdefault(str(row["model"]), []).append(row)
    complete_seats = sum(row["complete"] for row in seat_rows)
    return {
        "schema": SCHEMA, "ok": bool(seat_rows) and complete_seats == len(seat_rows),
        "run_count": len(grouped), "seat_count": len(seat_rows), "complete_seats": complete_seats,
        "unmeasured_seats": sum(not row["measured"] for row in seat_rows),
        "time_origin": "first timestamped event in each seat trace",
        "turn_definition": "assistant or agent turns through the milestone",
        "token_definition": "cumulative input and output tokens through the milestone",
        "percentile_method": "nearest rank", "seats": seat_rows,
        "models": {name: _model_report(rows) for name, rows in sorted(models.items())},
    }


def _short_distribution(row: Mapping[str, Any]) -> str:
    return f"n={row['count']} missing={row['missing']} p50={row['p50']} p95={row['p95']} max={row['max']}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Milestones: ok={report['ok']} runs={report['run_count']} seats={report['seat_count']} "
        f"complete={report['complete_seats']} unmeasured={report['unmeasured_seats']}",
        "model | milestone | seconds | turns | total tokens",
    ]
    for model, row in report["models"].items():
        for milestone in MILESTONES:
            metrics = row["milestones"][milestone]
            lines.append(" | ".join((
                model, milestone, _short_distribution(metrics["seconds"]),
                _short_distribution(metrics["turns"]), _short_distribution(metrics["tokens_total"]),
            )))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.milestones",
        description="Extract per-seat first edit, test, and passing-check milestones by model.",
    )
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--model")
    parser.add_argument("--label", help="filter by run label")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 for incomplete milestone evidence")
    parser.add_argument("--out", type=Path, help="write report to a new file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_milestones(args.db, args.task, args.mode, args.model, args.label)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with args.out.open("x", encoding="utf-8") as handle:
                handle.write(text + "\n")
        return int(args.strict and not report["ok"])
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _native_log(root: Path) -> Path:
    run = root / "native"
    run.mkdir(parents=True)
    events = [
        {"type": "message_end", "timestamp": 1000,
         "message": {"role": "assistant", "content": "edit", "usage": {"input": 10, "output": 2}}},
        {"type": "tool_execution_start", "timestamp": 1500, "toolCallId": "e1",
         "args": {"command": "apply_patch update app.py"}},
        {"type": "message_end", "timestamp": 2000,
         "message": {"role": "assistant", "content": "test", "usage": {"input": 5, "output": 3}}},
        {"type": "tool_execution_start", "timestamp": 2500, "toolCallId": "t1",
         "args": {"command": "pytest -q"}},
        {"type": "tool_execution_end", "timestamp": 2600, "toolCallId": "t1", "isError": True},
        {"type": "message_end", "timestamp": 3000,
         "message": {"role": "assistant", "content": "retest", "usage": {"input": 8, "output": 5}}},
        {"type": "tool_execution_start", "timestamp": 3500, "toolCallId": "t2",
         "args": {"command": "pytest -q"}},
        {"type": "tool_execution_end", "timestamp": 3600, "toolCallId": "t2", "isError": False},
    ]
    path = run / "alpha.stdout.log"
    path.write_text("\n".join(map(canon, events)) + "\n", encoding="utf-8")
    return path


def _harbor_log(root: Path) -> Path:
    run = root / "harbor"
    (run / "agent").mkdir(parents=True)
    def step(second: int, command: str | None, result: str = "") -> dict[str, Any]:
        calls = [] if command is None else [{
            "tool_call_id": f"c{second}", "function_name": "bash", "arguments": {"command": command},
        }]
        observation = {"results": [{"source_call_id": f"c{second}", "content": result}]} if command else {}
        return {"source": "agent", "timestamp": f"2026-01-01T00:00:{second:02d}Z",
                "metrics": {"prompt_tokens": 20, "completion_tokens": 5},
                "tool_calls": calls, "observation": observation}
    steps = [
        {"source": "user", "timestamp": "2026-01-01T00:00:00Z", "message": "fix"},
        step(1, "apply_patch update app.py"), step(3, "pytest -q", "1 failed\nexit code 1"),
        step(7, "pytest -q", "2 passed\nexit code 0"),
    ]
    path = run / "agent" / "trajectory.json"
    path.write_text(canon({"steps": steps}), encoding="utf-8")
    return path


def _fixture(root: Path) -> tuple[Path, Path, Path]:
    native = _native_log(root)
    harbor = _harbor_log(root)
    db = root / "milestones.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,label,task,mode,path) VALUES (?,?,?,?,?)", (
            ("n", "native", "task-a", "team", str(native.parent)),
            ("h", "harbor", "task-b", "harbor", str(harbor.parent.parent)),
        ))
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (
            ("n", "alpha", "m1"), ("h", "main", "m1"),
        ))
    return db, native, harbor


def _capture(argv: Sequence[str]) -> tuple[int | str | None, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_clean(db: Path, root: Path) -> None:
    report = analyze_milestones(db)
    assert report["ok"] and report["run_count"] == 2 and report["seat_count"] == 2
    native = next(row["milestones"] for row in report["seats"] if row["run_key"] == "n")
    assert native["first_edit"] == {"seconds": 0.5, "turns": 1, "tokens_in": 10, "tokens_out": 2, "tokens_total": 12}
    assert native["first_test"]["seconds"] == 1.5 and native["first_test"]["turns"] == 2
    assert native["first_passing_check"]["seconds"] == 2.6
    assert native["first_passing_check"]["tokens_total"] == 33
    model = report["models"]["m1"]["milestones"]
    assert model["first_edit"]["seconds"]["count"] == 2
    assert model["first_edit"]["seconds"]["p50"] == 0.5
    assert model["first_edit"]["seconds"]["max"] == 1.0
    assert model["first_passing_check"]["turns"]["p95"] == 3
    assert analyze_milestones(db, task="task-a")["seat_count"] == 1
    assert analyze_milestones(db, mode="harbor")["seats"][0]["seat"] == "main"
    assert analyze_milestones(db, model="absent")["ok"] is False
    assert canon(analyze_milestones(db)) == canon(report)
    prefix = ("--db", str(db), "--json", "--strict")
    code, output, errors = _capture(prefix)
    assert code == 0 and not errors and output == canon(report) + "\n"
    target = root / "reports" / "milestones.json"
    code, output, errors = _capture((*prefix, "--out", str(target)))
    assert code == 0 and not output and not errors and target.read_text() == canon(report) + "\n"
    code, output, errors = _capture(("--db", str(db)))
    assert code == 0 and "first_passing_check" in output and not errors
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--strict" in output and not errors


def _dst_faults(db: Path, native: Path, harbor: Path, root: Path) -> None:
    events = [json.loads(line) for line in native.read_text().splitlines()]
    for event in events:
        if event.get("toolCallId") == "t2" and event["type"] == "tool_execution_end":
            event["isError"] = True
    native.write_text("\n".join(map(canon, events)) + "\n", encoding="utf-8")
    report = analyze_milestones(db, label="native")
    assert not report["ok"] and report["seat_count"] == 1 and report["complete_seats"] == 0
    assert report["models"]["m1"]["milestones"]["first_passing_check"]["turns"]["missing"] == 1
    prefix = ("--db", str(db), "--label", "native", "--json")
    for flags, expected in (((), 0), (("--strict",), 1)):
        code, output, errors = _capture((*prefix, *flags))
        assert code == expected and not errors and not json.loads(output)["ok"]
    code, output, errors = _capture(("--db", str(db), "--label", "absent", "--strict"))
    assert code == 1 and output and not errors
    original = db.read_bytes()
    code, output, errors = _capture((*prefix, "--out", str(db)))
    assert code == 2 and not output and "error:" in errors and db.read_bytes() == original
    harbor.write_text("{broken", encoding="utf-8")
    code, output, errors = _capture(("--db", str(db), "--label", "harbor"))
    assert code == 2 and not output and "error:" in errors
    empty = analyze_milestones(db, label="absent")
    assert empty["models"] == {} and empty["seat_count"] == 0
    assert _distribution([], 0)["p99"] is None
    assert _timestamp("2026-01-01T00:00:00") is None
    assert _timestamp(float("nan"), millis=True) is None


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        case = Path(temporary)
        db, native, harbor = _fixture(case)
        _dst_clean(db, case)
        _dst_faults(db, native, harbor, case)


if __name__ == "__main__":
    raise SystemExit(main())

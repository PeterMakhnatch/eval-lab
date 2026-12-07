from __future__ import annotations

import argparse
import json
import math
import os
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import rt_common, rt_coord
from .rt_common import GENESIS, canon, make_row

SCHEMA = 1
WAL_NAMES = ("events.wal", "events.jsonl")
MARKERS = frozenset((*WAL_NAMES, "summary.json"))
MAX_RUNS = 5000
MAX_SCAN_ENTRIES = 100_000
MAX_SEATS = 256
MAX_ANOMALY_SAMPLES = 16
DEFAULT_MAX_BACKLOG = 100
DEFAULT_MAX_SATURATION = 0.8
DEFAULT_MAX_WAIT = 300.0
DST_SEEDS = (1, 7, 42, 2026)
Reader = Callable[[Path], tuple[list[dict[str, Any]], str]]


class Limits(NamedTuple):
    max_backlog: int
    max_saturation: float
    max_wait: float
    message_capacity: int
    task_capacity: int


DEFAULT_LIMITS = Limits(DEFAULT_MAX_BACKLOG, DEFAULT_MAX_SATURATION, DEFAULT_MAX_WAIT, rt_coord.MAX_MESSAGES, rt_coord.MAX_TASKS)


@dataclass
class _Replay:
    inbox: dict[str, dict[str, float]] = field(default_factory=dict)
    tasks: dict[str, str] = field(default_factory=dict)
    task_added: dict[str, float] = field(default_factory=dict)
    seat_peaks: dict[str, int] = field(default_factory=dict)
    anomalies: list[dict[str, Any]] = field(default_factory=list)
    messages: int = 0
    backlog: int = 0
    done: int = 0
    message_peak: int = 0
    task_peak: int = 0
    message_area: float = 0.0
    task_area: float = 0.0
    message_wait: float = 0.0
    task_wait: float = 0.0
    quota_denials: int = 0
    anomaly_count: int = 0
    first_ts: float | None = None
    last_ts: float = 0.0


def _bounded(kind: type[int] | type[float], low: float, high: float) -> Callable[[str], int | float]:
    def parse(raw: str) -> int | float:
        try:
            value = kind(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid number: {raw}") from exc
        if not math.isfinite(value) or not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be a finite number between {low} and {high}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.queue_depth",
        description="Report runtime message and task queue backlog and saturation from run event logs.",
    )
    parser.add_argument("--runs-dir", type=Path, required=True)
    parser.add_argument("--limit", type=_bounded(int, 1, MAX_RUNS), default=MAX_RUNS)
    parser.add_argument("--max-backlog", type=_bounded(int, 0, math.inf), default=DEFAULT_MAX_BACKLOG)
    parser.add_argument("--max-saturation", type=_bounded(float, 0.0, 1.0), default=DEFAULT_MAX_SATURATION)
    parser.add_argument("--max-wait", type=_bounded(float, 0.0, math.inf), default=DEFAULT_MAX_WAIT)
    parser.add_argument("--message-capacity", type=_bounded(int, 1, rt_coord.MAX_MESSAGES * 100), default=rt_coord.MAX_MESSAGES)
    parser.add_argument("--task-capacity", type=_bounded(int, 1, rt_coord.MAX_TASKS * 100), default=rt_coord.MAX_TASKS)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _anomaly(state: _Replay, seq: int, code: str) -> None:
    assert code
    state.anomaly_count += 1
    if len(state.anomalies) < MAX_ANOMALY_SAMPLES:
        state.anomalies.append({"seq": seq, "code": code})


def _text(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    return value if isinstance(value, str) and value else None


def _on_send(state: _Replay, row: Mapping[str, Any], ts: float) -> None:
    target, message_id = _text(row["data"], "to"), _text(row["data"], "id")
    if target is None or message_id is None:
        _anomaly(state, row["seq"], "malformed")
        return
    if target not in state.inbox and len(state.inbox) >= MAX_SEATS:
        _anomaly(state, row["seq"], "seat_overflow")
        return
    queue = state.inbox.setdefault(target, {})
    if message_id in queue:
        _anomaly(state, row["seq"], "duplicate_message")
        return
    queue[message_id] = ts
    state.messages += 1
    state.seat_peaks[target] = max(state.seat_peaks.get(target, 0), len(queue))


def _on_recv(state: _Replay, row: Mapping[str, Any], ts: float) -> None:
    seat, ids = row["seat"], row["data"].get("ids")
    if not isinstance(seat, str) or not isinstance(ids, list) or len(ids) > rt_coord.MAX_MESSAGES:
        _anomaly(state, row["seq"], "malformed")
        return
    queue = state.inbox.get(seat, {})
    for message_id in ids:
        sent = queue.pop(message_id, None) if isinstance(message_id, str) else None
        if sent is None:
            _anomaly(state, row["seq"], "recv_unknown")
            continue
        state.messages -= 1
        state.message_wait = max(state.message_wait, ts - sent)


def _on_task_add(state: _Replay, row: Mapping[str, Any], ts: float) -> None:
    task_id = _text(row["data"], "id")
    if task_id is None:
        _anomaly(state, row["seq"], "malformed")
        return
    if task_id in state.tasks:
        _anomaly(state, row["seq"], "duplicate_task")
        return
    state.tasks[task_id] = "open"
    state.task_added[task_id] = ts
    state.backlog += 1


def _known_task(state: _Replay, row: Mapping[str, Any]) -> tuple[str, str] | None:
    task_id = _text(row["data"], "id")
    current = state.tasks.get(task_id) if task_id is not None else None
    if task_id is None or current is None:
        _anomaly(state, row["seq"], "unknown_task")
        return None
    return task_id, current


def _on_task_claim(state: _Replay, row: Mapping[str, Any], ts: float) -> None:
    known = _known_task(state, row)
    if known is not None and known[1] != "open":
        _anomaly(state, row["seq"], "claim_state")
    elif known is not None:
        state.tasks[known[0]] = "claimed"
        state.task_wait = max(state.task_wait, ts - state.task_added[known[0]])


def _on_task_done(state: _Replay, row: Mapping[str, Any], ts: float) -> None:
    known = _known_task(state, row)
    if known is not None and known[1] == "done":
        _anomaly(state, row["seq"], "done_state")
    elif known is not None:
        if known[1] == "open":
            state.task_wait = max(state.task_wait, ts - state.task_added[known[0]])
        state.tasks[known[0]] = "done"
        state.backlog -= 1
        state.done += 1


def _on_denied(state: _Replay, row: Mapping[str, Any], ts: float) -> None:
    assert math.isfinite(ts)
    if row["data"].get("reason") == "quota":
        state.quota_denials += 1


HANDLERS: dict[str, Callable[[_Replay, Mapping[str, Any], float], None]] = {
    "send": _on_send, "recv": _on_recv, "task_add": _on_task_add,
    "task_claim": _on_task_claim, "task_done": _on_task_done, "denied": _on_denied,
}


def _row_ts(state: _Replay, row: Mapping[str, Any]) -> float:
    raw = row["ts"]
    if type(raw) not in (int, float) or not math.isfinite(raw):
        _anomaly(state, row["seq"], "bad_ts")
        return state.last_ts
    if state.first_ts is not None and raw < state.last_ts:
        _anomaly(state, row["seq"], "clock_regression")
        return state.last_ts
    return float(raw)


def _step(state: _Replay, row: Mapping[str, Any]) -> None:
    ts = _row_ts(state, row)
    if state.first_ts is None:
        state.first_ts = ts
        state.last_ts = ts
    elapsed = ts - state.last_ts
    assert elapsed >= 0.0
    state.message_area += state.messages * elapsed
    state.task_area += state.backlog * elapsed
    state.last_ts = ts
    handler = HANDLERS.get(row["kind"])
    if handler is not None:
        handler(state, row, ts)
    assert state.messages >= 0 and state.backlog >= 0
    state.message_peak = max(state.message_peak, state.messages)
    state.task_peak = max(state.task_peak, state.backlog)


def replay(rows: Sequence[Mapping[str, Any]]) -> _Replay:
    assert len(rows) <= rt_common.MAX_ROWS
    state = _Replay()
    for row in rows:
        _step(state, row)
    assert state.messages == sum(len(queue) for queue in state.inbox.values())
    assert state.backlog + state.done == len(state.tasks)
    return state


def _mean(area: float, duration: float, final: int) -> float:
    return round(area / duration, 6) if duration > 0 else float(final)


def _queue_metrics(state: _Replay, limits: Limits) -> tuple[dict[str, Any], dict[str, Any]]:
    duration = state.last_ts - state.first_ts if state.first_ts is not None else 0.0
    pending = [state.last_ts - ts for queue in state.inbox.values() for ts in queue.values()]
    open_ages = [state.last_ts - state.task_added[key] for key, value in state.tasks.items() if value == "open"]
    messages = {
        "final": state.messages, "peak": state.message_peak,
        "mean": _mean(state.message_area, duration, state.messages),
        "saturation": round(state.message_peak / limits.message_capacity, 6),
        "max_wait": round(state.message_wait, 6), "oldest_age": round(max(pending, default=0.0), 6),
    }
    claimed = sum(1 for value in state.tasks.values() if value == "claimed")
    tasks = {
        "final_open": state.backlog - claimed, "final_claimed": claimed, "done": state.done,
        "peak": state.task_peak, "mean": _mean(state.task_area, duration, state.backlog),
        "saturation": round(state.task_peak / limits.task_capacity, 6),
        "max_wait": round(state.task_wait, 6), "oldest_age": round(max(open_ages, default=0.0), 6),
    }
    return messages, tasks


def _breaches(messages: Mapping[str, Any], tasks: Mapping[str, Any], quota: int, limits: Limits) -> list[str]:
    backlog = messages["final"] + tasks["final_open"] + tasks["final_claimed"]
    saturation = max(messages["saturation"], tasks["saturation"])
    wait = max(messages["max_wait"], messages["oldest_age"], tasks["max_wait"], tasks["oldest_age"])
    checks = (("backlog", backlog > limits.max_backlog), ("saturation", saturation > limits.max_saturation),
              ("wait", wait > limits.max_wait), ("quota", quota > 0))
    return sorted(name for name, failed in checks if failed)


def _wal_path(run_dir: Path) -> Path | None:
    paths = (run_dir / name for name in WAL_NAMES)
    return next((path for path in paths if path.is_file() and not path.is_symlink()), None)


def _load(run_dir: Path, reader: Reader) -> tuple[list[dict[str, Any]], str, str]:
    path = _wal_path(run_dir)
    if path is None:
        return [], "missing", "no event log"
    try:
        rows, error = reader(path)
    except (OSError, ValueError) as exc:
        return [], "unreadable", f"{path.name}: {str(exc) or type(exc).__name__}"
    if error == "missing":
        return rows, "missing", path.name
    if error:
        return rows, "corrupt", f"{path.name}: {error}"
    return rows, "ok", ""


def analyze_run(run_dir: Path, name: str, limits: Limits, reader: Reader = rt_common.read_chain) -> dict[str, Any]:
    assert isinstance(run_dir, Path) and name
    rows, status, error = _load(run_dir, reader)
    state = replay(rows)
    messages, tasks = _queue_metrics(state, limits)
    duration = state.last_ts - state.first_ts if state.first_ts is not None else 0.0
    return {
        "run": name, "status": status, "error": error, "rows": len(rows), "duration": round(duration, 6),
        "messages": messages, "tasks": tasks, "seat_peaks": dict(sorted(state.seat_peaks.items())),
        "quota_denials": state.quota_denials, "anomaly_count": state.anomaly_count,
        "anomalies": list(state.anomalies), "breaches": _breaches(messages, tasks, state.quota_denials, limits),
    }


def _scan(directory: Path) -> tuple[bool, list[Path], int]:
    with os.scandir(directory) as scan:
        entries = sorted(scan, key=lambda entry: entry.name)
    is_run = any(entry.name in MARKERS and entry.is_file(follow_symlinks=False) for entry in entries)
    children = [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    return is_run, children, len(entries)


def discover_runs(runs_dir: Path, limit: int) -> list[Path]:
    root = runs_dir.resolve()
    if not root.is_dir():
        raise ValueError(f"runs directory not found: {runs_dir}")
    if not 0 < limit <= MAX_RUNS:
        raise ValueError(f"limit must be between 1 and {MAX_RUNS}")
    found: list[Path] = []
    pending = [root]
    scanned = 0
    for _ in range(MAX_SCAN_ENTRIES + 1):
        if not pending or len(found) == limit:
            break
        directory = pending.pop()
        is_run, children, count = _scan(directory)
        scanned += count
        if scanned > MAX_SCAN_ENTRIES:
            raise ValueError(f"directory scan exceeds {MAX_SCAN_ENTRIES} entries")
        if is_run:
            found.append(directory)
        pending.extend(reversed(children))
    assert len(found) <= limit
    return found


def build_report(
    runs_dir: Path, limits: Limits = DEFAULT_LIMITS, limit: int = MAX_RUNS, reader: Reader = rt_common.read_chain
) -> dict[str, Any]:
    assert isinstance(runs_dir, Path)
    assert limits.message_capacity > 0 and limits.task_capacity > 0
    root = runs_dir.resolve()
    runs = [
        analyze_run(run_dir, run_dir.relative_to(root).as_posix(), limits, reader)
        for run_dir in discover_runs(runs_dir, limit)
    ]
    saturations = [max(row["messages"]["saturation"], row["tasks"]["saturation"]) for row in runs]
    report = {
        "schema": SCHEMA, "limits": limits._asdict(), "runs": runs, "run_count": len(runs),
        "ok_count": sum(row["status"] == "ok" for row in runs),
        "breach_count": sum(len(row["breaches"]) for row in runs),
        "anomaly_count": sum(row["anomaly_count"] for row in runs),
        "quota_denials": sum(row["quota_denials"] for row in runs),
        "peak_message_depth": max((row["messages"]["peak"] for row in runs), default=0),
        "peak_task_depth": max((row["tasks"]["peak"] for row in runs), default=0),
        "max_saturation": max(saturations, default=0.0),
    }
    report["failed"] = report["ok_count"] < len(runs) or report["breach_count"] > 0 or report["anomaly_count"] > 0
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} runs={report['run_count']} ok={report['ok_count']} breaches={report['breach_count']} "
        f"anomalies={report['anomaly_count']} quota_denials={report['quota_denials']} peak_messages={report['peak_message_depth']} "
        f"peak_tasks={report['peak_task_depth']} max_saturation={report['max_saturation']}"
    ]
    for row in report["runs"]:
        messages, tasks = row["messages"], row["tasks"]
        lines.append(
            f"run={row['run']} status={row['status']} rows={row['rows']} messages={messages['final']}/{messages['peak']} "
            f"mean={messages['mean']} tasks={tasks['final_open'] + tasks['final_claimed']}/{tasks['peak']} mean={tasks['mean']} "
            f"anomalies={row['anomaly_count']} breaches={','.join(row['breaches']) or 'none'}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and report["failed"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    limits = Limits(args.max_backlog, args.max_saturation, args.max_wait, args.message_capacity, args.task_capacity)
    try:
        return _emit(args, build_report(args.runs_dir, limits, args.limit))
    except (OSError, ValueError) as exc:
        parser.error(str(exc) or type(exc).__name__)
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _write_rows(run_dir: Path, entries: Sequence[tuple[Any, str, str | None, dict[str, Any]]], name: str) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    rows = [make_row(GENESIS, 1, 0.0, "world_started", None, {"seats": ["a", "b", "c"]})]
    for ts, kind, seat, data in entries:
        row = make_row(rows[-1]["entry_hash"], len(rows) + 1, 0.0, kind, seat, data)
        row["ts"] = ts
        row["entry_hash"] = rt_common.entry_hash(row)
        rows.append(row)
    (run_dir / name).write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")


FIXED_TRACE: tuple[tuple[Any, str, str | None, dict[str, Any]], ...] = (
    (10.0, "send", "a", {"id": "m1", "to": "b", "kind": "note", "text": "x"}),
    (20.0, "send", "a", {"id": "m2", "to": "c", "kind": "note", "text": "y"}),
    (30.0, "recv", "b", {"ids": ["m1"]}), (40.0, "task_add", "a", {"id": "t1", "needs": [], "owner": None}),
    (50.0, "task_claim", "b", {"id": "t1"}), (60.0, "task_add", "a", {"id": "t2", "needs": [], "owner": None}),
    (70.0, "task_done", "b", {"id": "t1", "from": None, "result": {}}),
    (80.0, "denied", "c", {"route": "/coord/send", "reason": "bad_body"}),
)
ANOMALY_TRACE: tuple[tuple[Any, str, str | None, dict[str, Any]], ...] = (
    (10.0, "recv", "b", {"ids": ["m9"]}), (5.0, "task_claim", "a", {"id": "ghost"}),
    (20.0, "send", "a", {"id": "m1"}), (30.0, "task_add", "a", {"id": "t1", "needs": [], "owner": None}),
    (31.0, "task_add", "a", {"id": "t1", "needs": [], "owner": None}), (32.0, "task_done", "a", {"id": "t1"}),
    (33.0, "task_done", "a", {"id": "t1"}), ("late", "task_claim", "a", {"id": "t1"}),
)


def _dst_fixed(root: Path) -> None:
    _write_rows(root / "clean", FIXED_TRACE, "events.wal")
    row = analyze_run(root / "clean", "clean", DEFAULT_LIMITS)
    assert row["status"] == "ok" and row["rows"] == 9 and row["duration"] == 80.0
    assert row["messages"] == {"final": 1, "peak": 2, "mean": 1.0, "saturation": 0.0002, "max_wait": 20.0, "oldest_age": 60.0}
    assert row["tasks"] == {"final_open": 1, "final_claimed": 0, "done": 1, "peak": 2, "mean": 0.625,
                            "saturation": 0.0002, "max_wait": 10.0, "oldest_age": 20.0}
    assert row["seat_peaks"] == {"b": 1, "c": 1} and row["breaches"] == [] and row["anomaly_count"] == 0
    tight = Limits(1, 0.25, 30.0, 4, 8)
    assert analyze_run(root / "clean", "clean", tight)["breaches"] == ["backlog", "saturation", "wait"]
    quota = (*FIXED_TRACE[:-1], (80.0, "denied", "c", {"route": "/coord/send", "reason": "quota"}))
    _write_rows(root / "quota", quota, "events.jsonl")
    quota_row = analyze_run(root / "quota", "quota", DEFAULT_LIMITS)
    assert quota_row["quota_denials"] == 1 and quota_row["breaches"] == ["quota"]
    assert quota_row["messages"] == row["messages"] and quota_row["tasks"] == row["tasks"]


def _dst_anomalies(root: Path) -> None:
    _write_rows(root / "anomalous", ANOMALY_TRACE, "events.wal")
    row = analyze_run(root / "anomalous", "anomalous", DEFAULT_LIMITS)
    codes = [sample["code"] for sample in row["anomalies"]]
    assert codes == ["recv_unknown", "clock_regression", "unknown_task", "malformed",
                     "duplicate_task", "done_state", "bad_ts", "claim_state"], codes
    assert row["status"] == "ok" and row["anomaly_count"] == 8
    assert row["tasks"]["done"] == 1 and row["tasks"]["peak"] == 1 and row["messages"]["peak"] == 0
    overflow = tuple((1.0, "send", "a", {"id": f"m{n}", "to": f"s{n}"}) for n in range(MAX_SEATS + 20))
    _write_rows(root / "overflow", overflow, "events.wal")
    flooded = analyze_run(root / "overflow", "overflow", DEFAULT_LIMITS)
    assert flooded["anomaly_count"] == 20 and len(flooded["anomalies"]) == MAX_ANOMALY_SAMPLES
    assert len(flooded["seat_peaks"]) == MAX_SEATS and flooded["messages"]["final"] == MAX_SEATS


def _broken_reader(path: Path) -> tuple[list[dict[str, Any]], str]:
    raise OSError(f"injected read failure: {path.name}")


def _dst_faults(root: Path) -> None:
    clean = (root / "clean" / "events.wal").read_text(encoding="utf-8")
    lines = clean.splitlines(keepends=True)
    files = {"tampered/events.wal": "".join((*lines[:3], lines[3].replace('"m1"', '"m7"'), *lines[4:])),
             "truncated/events.wal": clean.rstrip("\n"), "garbage/events.wal": "\udcff\n", "missing/summary.json": "{}\n"}
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(text.encode("utf-8", "surrogateescape"))
    expected = {"tampered": ("corrupt", 3, "events.wal: line 4"), "truncated": ("corrupt", 8, "events.wal: line 9"),
                "garbage": ("corrupt", 0, "events.wal: line 1"), "missing": ("missing", 0, "no event log")}
    for name, (status, count, error) in expected.items():
        row = analyze_run(root / name, name, DEFAULT_LIMITS)
        assert (row["status"], row["rows"], row["error"]) == (status, count, error), row
    row = analyze_run(root / "clean", "clean", DEFAULT_LIMITS, _broken_reader)
    assert row["status"] == "unreadable" and row["error"] == "events.wal: injected read failure: events.wal"
    report = build_report(root, DEFAULT_LIMITS)
    names = [run["run"] for run in report["runs"]]
    assert names == ["anomalous", "clean", "garbage", "missing", "overflow", "quota", "tampered", "truncated"]
    assert report["ok_count"] == 4 and report["failed"] and report["peak_message_depth"] == MAX_SEATS
    assert build_report(root, DEFAULT_LIMITS, 2)["run_count"] == 2
    assert canon(build_report(root, DEFAULT_LIMITS)) == canon(report)


def _dst_action(coord: rt_coord.Coord, rng: random.Random, seat: str, step: int) -> rt_coord.Decision:
    ids = sorted(coord.tasks)
    choice = rng.randrange(6)
    if choice in (0, 1):
        target = rng.choice(("*", *(name for name in coord.inbox if name != seat)))
        return coord.send(seat, {"to": target, "text": f"s{step}"})
    if choice == 2:
        return coord.receive(seat)
    if choice == 3 or not ids:
        needs = [rng.choice(ids)] if ids and rng.random() < 0.3 else []
        return coord.task_add(seat, {"id": f"t{step}", "needs": needs})
    if choice == 4:
        return coord.task_claim(seat, rng.choice(ids))
    return coord.task_done(seat, {"id": rng.choice(ids)})


def _dst_workload(seed: int, run_dir: Path, steps: int) -> dict[str, int]:
    assert 0 < steps <= 2000
    rng = random.Random(seed)
    coord = rt_coord.Coord({"seats": ["a", "b", "c"]})
    entries: list[tuple[Any, str, str | None, dict[str, Any]]] = []
    peaks = {"messages": 0, "tasks": 0, "quota": 0}
    clock = 0.0
    for step in range(steps):
        clock += rng.choice((0.0, 0.5, 1.0, 2.5))
        seat = rng.choice(("a", "b", "c"))
        _, _, events = _dst_action(coord, rng, seat, step)
        for kind, data in events:
            entries.append((clock, kind, seat, dict(data)))
            coord.apply({"seq": len(entries) + 1, "kind": kind, "seat": seat, "data": data})
            peaks["messages"] = max(peaks["messages"], sum(len(queue) for queue in coord.inbox.values()))
            peaks["tasks"] = max(peaks["tasks"], sum(task["state"] != "done" for task in coord.tasks.values()))
        if rng.random() < 0.05:
            entries.append((clock, "denied", seat, {"route": "/coord/send", "reason": "quota"}))
            peaks["quota"] += 1
    _write_rows(run_dir, entries, "events.wal")
    states = [task["state"] for task in coord.tasks.values()]
    return {**peaks, "final": sum(len(queue) for queue in coord.inbox.values()), "open": states.count("open"),
            "claimed": states.count("claimed"), "done": states.count("done")}


def _dst_seeds(root: Path) -> None:
    for seed in DST_SEEDS:
        expected = _dst_workload(seed, root / f"seed-{seed}", 160)
        row = analyze_run(root / f"seed-{seed}", "seed", DEFAULT_LIMITS)
        messages, tasks = row["messages"], row["tasks"]
        assert row["status"] == "ok" and row["anomaly_count"] == 0, (seed, row["anomalies"])
        assert (messages["final"], messages["peak"], tasks["peak"], row["quota_denials"]) == (
            expected["final"], expected["messages"], expected["tasks"], expected["quota"]), seed
        assert (tasks["final_open"], tasks["final_claimed"], tasks["done"]) == (
            expected["open"], expected["claimed"], expected["done"]), seed
        assert 0.0 <= messages["mean"] <= messages["peak"] and 0.0 <= tasks["mean"] <= tasks["peak"]
        assert min(messages["max_wait"], tasks["max_wait"], messages["oldest_age"]) >= 0.0
        assert canon(analyze_run(root / f"seed-{seed}", "seed", DEFAULT_LIMITS)) == canon(row)


def _dst_cli_errors(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-saturation" in output and errors == ""
    invalid = (
        (), ("--runs-dir", str(root / "absent")), ("--runs-dir", str(root), "--limit", "0"),
        ("--runs-dir", str(root), "--limit", str(MAX_RUNS + 1)), ("--runs-dir", str(root), "--max-saturation", "1.5"),
        ("--runs-dir", str(root), "--max-wait", "nan"), ("--runs-dir", str(root), "--message-capacity", "-3"),
        ("--runs-dir", str(root), "--max-backlog", "x"),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors and "Traceback" not in errors, argv


def _dst_cli(root: Path) -> None:
    clean = root / "cli"
    _write_rows(clean / "one", FIXED_TRACE, "events.wal")
    base = ("--runs-dir", str(clean), "--json")
    code, output, errors = _capture(lambda: main((*base, "--strict")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and not report["failed"]
    tight = (*base, "--strict", "--max-backlog", "1", "--max-wait", "30", "--message-capacity", "4", "--max-saturation", "0.25")
    code, output, errors = _capture(lambda: main(tight))
    assert code == 1 and errors == "" and json.loads(output)["runs"][0]["breaches"] == ["backlog", "saturation", "wait"]
    code, _, errors = _capture(lambda: main(tight[:3] + tight[4:]))
    assert code == 0 and errors == ""
    target = root / "nested" / "depth.json"
    code, output, errors = _capture(lambda: main((*tight, "--out", str(target))))
    assert code == 1 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    code, output, errors = _capture(lambda: main(("--runs-dir", str(clean))))
    assert code == 0 and errors == "" and output.startswith("schema=1 runs=1 ok=1") and "run=one" in output
    _dst_cli_errors(root)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    fixtures = root / "fixtures"
    _dst_fixed(fixtures)
    _dst_anomalies(fixtures)
    _dst_faults(fixtures)
    _dst_seeds(root / "seeds")
    _dst_cli(root)
    args = build_parser().parse_args(("--runs-dir", str(root)))
    assert args.limit == MAX_RUNS and args.max_backlog == DEFAULT_MAX_BACKLOG and args.out is None and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())

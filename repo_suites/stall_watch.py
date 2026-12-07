from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .analyze import WORK_KINDS
from .rt_common import GENESIS, MAX_ROWS, canon, make_row, read_chain

SCHEMA = 1
CLOCK = "simulated"
DEFAULT_STALL_SEC = 60.0
DEFAULT_LIVELOCK_SEC = 30.0
DEFAULT_MIN_ACTS = 3
MAX_EVENTS = MAX_ROWS
MAX_SEATS = 64
MAX_WINDOWS = 1_024
MAX_MIN_ACTS = 10_000
MAX_SEAT_CHARS = 64
BOOKKEEPING = frozenset(("world_started", "world_closed", "heartbeat", "seat_started", "seat_joined"))
DONE_KINDS = frozenset(("seat_done", "seat_closed", "seat_left"))
REPORT_KEYS = frozenset((
    "chain_error", "chain_events", "chain_ok", "clock", "closed", "closed_ts", "event_count",
    "finding_count", "livelock_sec", "livelock_windows", "min_acts", "no_progress", "now",
    "now_source", "ok", "path", "run", "schema", "seat_filter", "seats", "stall_sec",
))
Event = tuple[float, str, str | None, dict[str, Any]]


def _finite_arg(raw: str, *, positive: bool) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number") from exc
    if not math.isfinite(value) or (positive and value <= 0):
        message = "must be a finite number > 0" if positive else "must be a finite number"
        raise argparse.ArgumentTypeError(message)
    return value


def _stall_arg(raw: str) -> float:
    return _finite_arg(raw, positive=True)


def _now_arg(raw: str) -> float:
    return _finite_arg(raw, positive=False)


def _acts_arg(raw: str) -> int:
    if not raw.isdigit() or (len(raw) > 1 and raw.startswith("0")):
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_MIN_ACTS}")
    value = int(raw)
    if not 1 <= value <= MAX_MIN_ACTS:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_MIN_ACTS}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.stall_watch",
        description="Detect no-progress seats and livelock windows on the simulated clock.",
    )
    parser.add_argument("run", type=Path, help="run directory or events.jsonl")
    parser.add_argument("--now", type=_now_arg, help="simulated clock reading; default is the last event")
    parser.add_argument("--stall-sec", type=_stall_arg, default=DEFAULT_STALL_SEC)
    parser.add_argument("--livelock-sec", type=_stall_arg, default=DEFAULT_LIVELOCK_SEC)
    parser.add_argument("--min-acts", type=_acts_arg, default=DEFAULT_MIN_ACTS)
    parser.add_argument("--seat", help="report only this seat")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a stall, livelock, or chain fault")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return round(float(value), 3)


def _require_positive(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be > 0")
    return number


def _seat_ok(seat: Any) -> bool:
    if not isinstance(seat, str) or not 0 < len(seat) <= MAX_SEAT_CHARS or not seat.isascii():
        return False
    if seat.startswith(".") or seat.startswith("-"):
        return False
    return all(char.isalnum() or char in "-_" for char in seat)


def _require_ts(row: Mapping[str, Any]) -> float:
    if not isinstance(row, Mapping):
        raise ValueError("event row must be a mapping")
    return _finite(row.get("ts"), f"event timestamp at seq {row.get('seq')}")


def _checked(row: Mapping[str, Any]) -> tuple[float, str, str | None, Mapping[str, Any]]:
    ts = _require_ts(row)
    kind, seat, data = row.get("kind"), row.get("seat"), row.get("data")
    if not isinstance(kind, str) or not kind or len(kind) > MAX_SEAT_CHARS:
        raise ValueError("event kind must be a non-empty string")
    if seat is not None and not _seat_ok(seat):
        raise ValueError(f"invalid seat: {seat!r}")
    if not isinstance(data, Mapping):
        raise ValueError("event data must be a mapping")
    return ts, kind, seat, data


def _visible(rows: Sequence[Mapping[str, Any]], now: float) -> list[Mapping[str, Any]]:
    assert len(rows) <= MAX_EVENTS
    visible: list[Mapping[str, Any]] = []
    previous: float | None = None
    for row in rows:
        ts = _require_ts(row)
        if ts > now:
            break
        if previous is not None and ts < previous:
            raise ValueError(f"simulated clock moved backwards at seq {row.get('seq')}")
        previous = ts
        visible.append(row)
    assert len(visible) <= MAX_EVENTS
    return visible


def _declared(rows: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, ...], float]:
    found, seats, origin = False, [], 0.0
    for row in rows:
        if row.get("kind") != "world_started":
            continue
        if found:
            raise ValueError("duplicate world_started")
        found, origin = True, _require_ts(row)
        data = row.get("data")
        listed = data.get("seats", []) if isinstance(data, Mapping) else None
        if not isinstance(listed, list) or len(listed) > MAX_SEATS:
            raise ValueError(f"world_started seats exceed {MAX_SEATS}")
        for seat in listed:
            if not _seat_ok(seat) or seat in seats:
                raise ValueError(f"invalid declared seat: {seat!r}")
            seats.append(seat)
    return tuple(seats), origin


def _closed_ts(rows: Sequence[Mapping[str, Any]]) -> float | None:
    closed: float | None = None
    for row in rows:
        if row.get("kind") != "world_closed":
            continue
        if closed is not None:
            raise ValueError("duplicate world_closed")
        closed = _require_ts(row)
    return closed


def _fresh(anchor: float) -> dict[str, Any]:
    assert math.isfinite(anchor)
    return {
        "anchor": anchor, "last_progress": None, "last_event": None, "last_activity": None,
        "acts": 0, "window_start": None, "done": False, "token": "", "windows": [],
    }


def _close_episode(state: dict[str, Any], livelock_sec: float, min_acts: int) -> None:
    start, end, acts, windows = state["window_start"], state["last_activity"], state["acts"], state["windows"]
    assert isinstance(windows, list) and isinstance(acts, int) and livelock_sec > 0 and min_acts >= 1
    qualified = isinstance(start, float) and isinstance(end, float) and acts >= min_acts and end - start >= livelock_sec
    if qualified:
        if len(windows) >= MAX_WINDOWS:
            raise ValueError(f"livelock windows exceed {MAX_WINDOWS}")
        assert isinstance(start, float) and isinstance(end, float) and start <= end
        windows.append({
            "anchor_ts": round(state["anchor"], 3), "start_ts": round(start, 3), "end_ts": round(end, 3),
            "duration_sec": round(end - start, 3), "acts": acts, "open": False,
        })
    state["acts"], state["window_start"], state["last_activity"] = 0, None, None


def _apply(state: dict[str, Any], kind: str, data: Mapping[str, Any], ts: float, livelock_sec: float, min_acts: int) -> None:
    if state["done"]:
        return
    if kind in DONE_KINDS:
        _close_episode(state, livelock_sec, min_acts)
        state["done"], state["last_event"] = True, ts
        return
    if kind in BOOKKEEPING:
        state["last_event"] = ts
        return
    raw = data.get("progress")
    token = raw if isinstance(raw, str) and raw else ""
    if kind in WORK_KINDS or (token and token != state["token"]):
        _close_episode(state, livelock_sec, min_acts)
        state["anchor"] = state["last_progress"] = state["last_event"] = ts
        if token:
            state["token"] = token
        return
    acts = state["acts"]
    assert isinstance(acts, int)
    if acts >= MAX_EVENTS:
        raise ValueError(f"seat activity exceeds {MAX_EVENTS}")
    state["acts"] = acts + 1
    if state["window_start"] is None:
        state["window_start"] = ts
    state["last_activity"] = state["last_event"] = ts


def _scan(rows: Sequence[Mapping[str, Any]], livelock_sec: float, min_acts: int) -> tuple[dict[str, dict[str, Any]], float | None]:
    declared, origin = _declared(rows)
    states = {seat: _fresh(origin) for seat in declared}
    for index, row in enumerate(rows):
        assert index < MAX_EVENTS
        ts, kind, seat, data = _checked(row)
        if seat is None:
            continue
        if seat not in states:
            if len(states) >= MAX_SEATS:
                raise ValueError(f"seat count exceeds {MAX_SEATS}")
            states[seat] = _fresh(ts)
        _apply(states[seat], kind, data, ts, livelock_sec, min_acts)
    assert len(states) <= MAX_SEATS
    return states, _closed_ts(rows)


def _current(state: Mapping[str, Any], livelock_sec: float, min_acts: int, world_open: bool, now: float) -> dict[str, Any] | None:
    start, end, acts = state["window_start"], state["last_activity"], state["acts"]
    if not isinstance(start, float) or not isinstance(end, float) or not isinstance(acts, int):
        return None
    if acts < min_acts or end - start < livelock_sec:
        return None
    return {
        "anchor_ts": round(state["anchor"], 3), "start_ts": round(start, 3), "end_ts": round(end, 3),
        "duration_sec": round(end - start, 3), "acts": acts,
        "open": world_open and not state["done"] and now - end < livelock_sec,
    }


def _collect(states: Mapping[str, Mapping[str, Any]], now: float, stall_sec: float, livelock_sec: float, min_acts: int, world_open: bool, seat_filter: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    stalls, windows = [], []
    for seat in (seat_filter,) if seat_filter else tuple(sorted(states)):
        state = states[seat]
        stored = state["windows"]
        assert isinstance(stored, list)
        windows.extend({"seat": seat, **window} for window in stored)
        current = _current(state, livelock_sec, min_acts, world_open, now)
        if current is not None:
            windows.append({"seat": seat, **current})
        gap = now - state["anchor"]
        if world_open and not state["done"] and gap >= stall_sec:
            last = state["last_event"]
            stalls.append({
                "seat": seat, "kind": "livelock" if current is not None and current["open"] else "idle",
                "anchor_ts": round(state["anchor"], 3), "gap_sec": round(gap, 3),
                "last_event_ts": None if last is None else round(last, 3), "acts": state["acts"],
            })
    if len(windows) > MAX_WINDOWS:
        raise ValueError(f"livelock windows exceed {MAX_WINDOWS}")
    return stalls, windows


def _assert_report(report: Mapping[str, Any]) -> None:
    stalls, windows = report["no_progress"], report["livelock_windows"]
    assert set(report) == REPORT_KEYS and report["schema"] == SCHEMA and report["clock"] == CLOCK
    assert report["finding_count"] == len(stalls) + len(windows) + int(not report["chain_ok"])
    assert report["ok"] is (report["finding_count"] == 0)
    assert 0 <= report["event_count"] <= report["chain_events"] <= MAX_EVENTS
    previous = ("", -math.inf)
    for window in windows:
        key = (window["seat"], window["start_ts"])
        assert key >= previous and window["acts"] >= report["min_acts"]
        assert window["duration_sec"] >= report["livelock_sec"] and window["anchor_ts"] <= window["start_ts"] <= window["end_ts"]
        previous = key
    seen: set[str] = set()
    for row in stalls:
        assert row["seat"] not in seen and row["kind"] in ("idle", "livelock") and row["gap_sec"] >= report["stall_sec"]
        seen.add(row["seat"])


def _report(label: str, source: str, now: float, now_source: str, stall_sec: float, livelock_sec: float, min_acts: int, seat_filter: str | None, closed_ts: float | None, chain_error: str, event_count: int, chain_events: int, states: Mapping[str, Mapping[str, Any]], stalls: Sequence[Mapping[str, Any]], windows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    report = {
        "schema": SCHEMA, "clock": CLOCK, "run": label, "path": source, "now": now, "now_source": now_source,
        "stall_sec": stall_sec, "livelock_sec": livelock_sec, "min_acts": min_acts, "seat_filter": seat_filter,
        "closed": closed_ts is not None, "closed_ts": closed_ts, "chain_ok": chain_error == "",
        "chain_error": chain_error, "event_count": event_count, "chain_events": chain_events,
        "seats": sorted(states), "no_progress": list(stalls), "livelock_windows": list(windows),
        "finding_count": len(stalls) + len(windows) + int(chain_error != ""),
        "ok": not stalls and not windows and chain_error == "",
    }
    _assert_report(report)
    return report


def watch_rows(rows: Sequence[Mapping[str, Any]], *, now: float | None, stall_sec: float = DEFAULT_STALL_SEC, livelock_sec: float = DEFAULT_LIVELOCK_SEC, min_acts: int = DEFAULT_MIN_ACTS, seat: str | None = None, chain_error: str = "", label: str = "memory", source: str = "memory") -> dict[str, Any]:
    assert WORK_KINDS and isinstance(rows, Sequence)
    stall, livelock = _require_positive(stall_sec, "stall_sec"), _require_positive(livelock_sec, "livelock_sec")
    if type(min_acts) is not int or not 1 <= min_acts <= MAX_MIN_ACTS:
        raise ValueError(f"min_acts must be an integer from 1 to {MAX_MIN_ACTS}")
    if seat is not None and not _seat_ok(seat):
        raise ValueError("seat filter must be one seat name")
    if not isinstance(chain_error, str) or not isinstance(label, str) or not label or not isinstance(source, str) or not source:
        raise ValueError("label, source, and chain_error must be strings")
    if len(rows) > MAX_EVENTS:
        raise ValueError(f"event log exceeds {MAX_EVENTS} rows")
    if now is None and not rows:
        raise ValueError("simulated clock has no reading; pass --now")
    chosen, now_source = (_require_ts(rows[-1]), "log") if now is None else (_finite(now, "now"), "flag")
    visible = _visible(rows, chosen)
    states, closed_ts = _scan(visible, livelock, min_acts)
    if seat is not None and seat not in states:
        raise ValueError(f"unknown seat: {seat}")
    stalls, windows = _collect(states, chosen, stall, livelock, min_acts, closed_ts is None or chosen < closed_ts, seat)
    return _report(label, source, chosen, now_source, stall, livelock, min_acts, seat, closed_ts, chain_error, len(visible), len(rows), states, stalls, windows)


def _events_file(target: Path) -> Path:
    assert isinstance(target, Path)
    if target.is_symlink():
        raise ValueError(f"refusing symlink: {target}")
    path = target if target.is_file() else target / "events.jsonl" if target.is_dir() else None
    if path is None or path.is_symlink() or not path.is_file() or path.name != "events.jsonl":
        raise ValueError(f"no events.jsonl at {target}")
    return path


def watch_path(target: Path, *, now: float | None = None, stall_sec: float = DEFAULT_STALL_SEC, livelock_sec: float = DEFAULT_LIVELOCK_SEC, min_acts: int = DEFAULT_MIN_ACTS, seat: str | None = None) -> dict[str, Any]:
    path = _events_file(target)
    rows, chain_error = read_chain(path)
    assert isinstance(chain_error, str)
    if len(rows) > MAX_EVENTS:
        raise ValueError(f"event log exceeds {MAX_EVENTS} rows")
    label = path.parent.name or path.stem
    return watch_rows(rows, now=now, stall_sec=stall_sec, livelock_sec=livelock_sec, min_acts=min_acts, seat=seat, chain_error=chain_error, label=label, source=str(path))


def format_text(report: Mapping[str, Any]) -> str:
    _assert_report(report)
    lines = [
        f"stall-watch clock={report['clock']} now={report['now']} now_source={report['now_source']} "
        f"stall_sec={report['stall_sec']} livelock_sec={report['livelock_sec']} min_acts={report['min_acts']} "
        f"ok={str(report['ok']).lower()}",
        f"run={report['run']} events={report['event_count']} closed={str(report['closed']).lower()} "
        f"chain_ok={str(report['chain_ok']).lower()} findings={report['finding_count']}",
    ]
    if report["chain_error"]:
        lines.append(f"chain_error={report['chain_error']}")
    if report["seat_filter"]:
        lines.append(f"seat_filter={report['seat_filter']}")
    for row in report["no_progress"]:
        lines.append(f"no-progress seat={row['seat']} kind={row['kind']} gap_sec={row['gap_sec']} anchor_ts={row['anchor_ts']} acts={row['acts']}")
    for row in report["livelock_windows"]:
        lines.append(
            f"livelock seat={row['seat']} start_ts={row['start_ts']} end_ts={row['end_ts']} "
            f"duration_sec={row['duration_sec']} acts={row['acts']} open={str(row['open']).lower()}"
        )
    return "\n".join(lines) + "\n"


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) + "\n" if args.json else format_text(report)
    if args.out is None:
        sys.stdout.write(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = watch_path(args.run, now=args.now, stall_sec=args.stall_sec, livelock_sec=args.livelock_sec, min_acts=args.min_acts, seat=args.seat)
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _write_run(root: Path, events: Sequence[Event]) -> Path:
    assert 0 < len(events) <= 64
    root.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    prev = GENESIS
    for index, (ts, kind, seat, data) in enumerate(events, 1):
        row = make_row(prev, index, ts, kind, seat, data)
        rows.append(row)
        prev = row["entry_hash"]
    (root / "events.jsonl").write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    return root


def _dst_progress(root: Path) -> Path:
    happy = _write_run(root / "happy", (
        (0.0, "world_started", None, {"seats": ["a", "b"]}),
        (10.0, "push", "a", {"paths": ["src/a.py"]}), (20.0, "task_done", "b", {"id": "t1"}),
        (30.0, "push", "a", {"paths": ["src/b.py"]}), (30.0, "task_done", "b", {"id": "t2"}),
    ))
    report = watch_path(happy, now=30, stall_sec=60, livelock_sec=30, min_acts=3)
    assert report["ok"] and report["clock"] == CLOCK and report["seats"] == ["a", "b"] and report["event_count"] == 5
    assert canon(report) == canon(watch_path(happy, now=30)) and watch_path(happy)["now_source"] == "log"
    assert watch_path(happy, now=89, stall_sec=60)["ok"]
    late = watch_path(happy, now=90, stall_sec=60)
    assert [row["seat"] for row in late["no_progress"]] == ["a", "b"] and late["no_progress"][0]["gap_sec"] == 60.0
    assert {row["kind"] for row in late["no_progress"]} == {"idle"} and not late["ok"]
    clock = _write_run(root / "clock", (
        (0.0, "world_started", None, {"seats": ["a", "b"]}), (10.0, "push", "a", {}), (20.0, "push", "a", {}),
    ))
    assert watch_path(clock, now=29, stall_sec=30)["ok"]
    stalled = watch_path(clock, now=30, stall_sec=30)
    assert stalled["no_progress"] == [{"seat": "b", "kind": "idle", "anchor_ts": 0.0, "gap_sec": 30.0, "last_event_ts": None, "acts": 0}]
    assert canon(stalled) == canon(watch_path(clock, now=30, stall_sec=30))
    return happy


def _dst_livelock(root: Path) -> None:
    spun = _write_run(root / "spin", (
        (0.0, "world_started", None, {"seats": ["a"]}), (0.0, "denied", "a", {"reason": "not_owner"}),
        (20.0, "denied", "a", {"reason": "not_owner"}), (40.0, "send", "a", {"to": "a", "text": "retry"}),
    ))
    hot = watch_path(spun, now=40, stall_sec=60, livelock_sec=30, min_acts=3)
    quiet = watch_path(spun, now=80, stall_sec=60, livelock_sec=30, min_acts=3)
    window = hot["livelock_windows"][0]
    assert not hot["no_progress"] and window["open"] and window == {
        "seat": "a", "anchor_ts": 0.0, "start_ts": 0.0, "end_ts": 40.0, "duration_sec": 40.0, "acts": 3, "open": True,
    }
    assert not quiet["livelock_windows"][0]["open"] and quiet["no_progress"] == [{
        "seat": "a", "kind": "idle", "anchor_ts": 0.0, "gap_sec": 80.0, "last_event_ts": 40.0, "acts": 3,
    }]
    assert watch_path(spun, now=10, livelock_sec=30, min_acts=3)["event_count"] == 2
    reset = _write_run(root / "reset", (
        (0.0, "world_started", None, {"seats": ["a"]}), (0.0, "denied", "a", {}), (20.0, "denied", "a", {}),
        (40.0, "denied", "a", {}), (41.0, "push", "a", {"progress": "v2"}),
        (50.0, "denied", "a", {"progress": "v2"}), (60.0, "denied", "a", {"progress": "v2"}),
        (80.0, "denied", "a", {"progress": "v2"}),
    ))
    windows = watch_path(reset, now=80, stall_sec=100, livelock_sec=30, min_acts=3)["livelock_windows"]
    assert len(windows) == 2 and not windows[0]["open"] and windows[0]["end_ts"] == 40.0 and windows[0]["acts"] == 3
    assert windows[1]["anchor_ts"] == 41.0 and windows[1]["start_ts"] == 50.0 and windows[1]["acts"] == 3 and windows[1]["open"]
    assert watch_path(reset, now=80, stall_sec=100, min_acts=4)["livelock_windows"] == []
    closed = _write_run(root / "closed", (
        (0.0, "world_started", None, {"seats": ["a"]}), (0.0, "denied", "a", {}), (20.0, "denied", "a", {}),
        (40.0, "denied", "a", {}), (50.0, "world_closed", None, {}),
    ))
    done = watch_path(closed, now=90, stall_sec=10, livelock_sec=30, min_acts=3)
    assert done["closed"] and done["closed_ts"] == 50.0 and not done["no_progress"] and not done["livelock_windows"][0]["open"]


def _expect_error(rows: Sequence[Mapping[str, Any]], now: float, text: str) -> None:
    try:
        watch_rows(rows, now=now)
    except ValueError as exc:
        assert text in str(exc)
    else:
        raise AssertionError(text)


def _dst_fault(root: Path) -> None:
    path = _write_run(root, (
        (0.0, "world_started", None, {"seats": ["a"]}), (0.0, "denied", "a", {}), (20.0, "denied", "a", {}),
        (40.0, "denied", "a", {}), (41.0, "push", "a", {}),
    ))
    intact = watch_path(path, now=41, stall_sec=60, livelock_sec=30, min_acts=3)
    assert intact["chain_ok"] and intact["chain_events"] == 5 and not intact["livelock_windows"][0]["open"]
    log = path / "events.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines()
    lines[-1] = lines[-1][:-4] + "ffff"
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    broken = watch_path(path, now=41, stall_sec=60, livelock_sec=30, min_acts=3)
    assert broken["chain_error"] == "line 5" and broken["chain_events"] == 4 and broken["livelock_windows"][0]["open"]
    assert not broken["ok"] and not broken["chain_ok"]
    backwards = [make_row(GENESIS, 1, 10.0, "world_started", None, {"seats": ["a"]})]
    backwards.append(make_row(backwards[-1]["entry_hash"], 2, 5.0, "denied", "a", {}))
    _expect_error(backwards, 10, "backwards")
    duplicate = [make_row(GENESIS, 1, 0.0, "world_started", None, {"seats": ["a"]})]
    duplicate.append(make_row(duplicate[-1]["entry_hash"], 2, 1.0, "world_started", None, {"seats": ["a"]}))
    _expect_error(duplicate, 1, "duplicate world_started")
    _expect_error(({"seq": 1, "kind": "denied", "seat": "a", "data": {}, "ts": "nope"},), 1, "timestamp")


def _dst_cli(root: Path, happy: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == "" and "--json" in output and "--strict" in output and "--out" in output
    assert "simulated clock" in output and "--stall-sec" in output
    code, output, errors = _capture(())
    assert code == 2 and output == "" and "error:" in errors
    selected = (str(happy), "--now", "30", "--json", "--strict")
    code, output, errors = _capture(selected)
    assert code == 0 and errors == "" and output == canon(watch_path(happy, now=30)) + "\n"
    target = root / "nested" / "watch.json"
    code, output, errors = _capture((*selected, "--out", str(target)))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(watch_path(happy, now=30)) + "\n"
    code, output, errors = _capture((str(happy), "--now", "90", "--stall-sec", "60", "--strict"))
    assert code == 1 and errors == "" and "no-progress seat=a kind=idle" in output
    code, output, errors = _capture((str(happy), "--now", "90", "--stall-sec", "60"))
    assert code == 0 and "no-progress seat=b kind=idle" in output
    code, output, errors = _capture((str(happy), "--now", "90", "--seat", "b", "--json"))
    filtered = json.loads(output)
    assert code == 0 and [row["seat"] for row in filtered["no_progress"]] == ["b"] and filtered["seats"] == ["a", "b"]
    for extra in (("--stall-sec", "0"), ("--stall-sec", "nan"), ("--now", "inf"), ("--min-acts", "0"), ("--seat", "")):
        code, output, errors = _capture((str(happy), *extra))
        assert code == 2 and output == "" and "error:" in errors, extra
    code, output, errors = _capture((str(root / "missing"), "--now", "1"))
    assert code == 2 and "error:" in errors
    code, output, errors = _capture((str(happy), "--seat", "missing", "--now", "30"))
    assert code == 2 and "unknown seat" in errors
    empty = root / "empty"
    empty.mkdir(parents=True, exist_ok=True)
    (empty / "events.jsonl").write_text("", encoding="utf-8")
    try:
        watch_path(empty)
    except ValueError as exc:
        assert "simulated clock" in str(exc)
    else:
        raise AssertionError("empty log")
    assert watch_path(empty, now=5)["ok"] and watch_path(empty, now=5)["event_count"] == 0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    happy = _dst_progress(root / "progress")
    _dst_livelock(root / "livelock")
    _dst_fault(root / "fault")
    _dst_cli(root / "cli", happy)
    args = build_parser().parse_args((str(happy),))
    assert args.now is None and args.seat is None and args.out is None and not args.strict and not args.json
    assert args.stall_sec == DEFAULT_STALL_SEC and args.livelock_sec == DEFAULT_LIVELOCK_SEC and args.min_acts == DEFAULT_MIN_ACTS


if __name__ == "__main__":
    raise SystemExit(main())

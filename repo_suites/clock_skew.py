from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from . import rt_common, store
from .rt_common import canon

SCHEMA = 1
MAX_FINDINGS = 100
KINDS = ("non_monotonic", "seat_non_monotonic", "cross_seat_order")


@dataclass(frozen=True)
class Event:
    seq: int
    ts: float
    seat: str | None
    kind: str


def _tolerance(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected finite nonnegative seconds") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("expected finite nonnegative seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.clock_skew",
        epilog="Counts overlap: adjacent log reversals, per-seat high-water reversals, "
               "and reversals against any earlier event from another seat.",
        description="Detect timestamp reversals in authoritative event sequence order.",
    )
    parser.add_argument("path", nargs="?", type=Path, help="native run directory or events.jsonl")
    parser.add_argument("--db", type=Path, help="read events from a repo suites store")
    parser.add_argument("--run-key", help="select exactly one stored run (requires --db)")
    parser.add_argument("--tolerance-seconds", type=_tolerance, default=0.0,
                        help="ignore reversals no larger than this many seconds")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if reversals are found")
    parser.add_argument("--out", type=Path, help="write report to this file instead of stdout")
    return parser


def _event(seq: Any, ts: Any, seat: Any, kind: Any, expected: int) -> Event:
    if type(seq) is not int or seq != expected:
        raise ValueError(f"expected event sequence {expected}")
    if type(ts) not in (int, float) or not math.isfinite(ts):
        raise ValueError(f"event {seq}: expected finite numeric timestamp")
    if seat is not None and (not isinstance(seat, str) or not seat):
        raise ValueError(f"event {seq}: invalid seat")
    if not isinstance(kind, str) or not kind:
        raise ValueError(f"event {seq}: invalid event kind")
    return Event(seq, float(ts), seat, kind)


def _load_log(path: Path) -> list[Event]:
    rows, error = rt_common.read_chain(path)
    if error:
        raise ValueError(f"event chain invalid: {error}")
    return [_event(row["seq"], row["ts"], row["seat"], row["kind"], index)
            for index, row in enumerate(rows, 1)]


def _load_db(path: Path, run_key: str) -> list[Event]:
    with closing(store._readonly(path)) as conn:
        run = conn.execute("SELECT chain_ok FROM runs WHERE run_key=?", (run_key,)).fetchone()
        if run is None or run[0] != 1:
            raise ValueError("stored run is missing or has an invalid event chain")
        rows = conn.execute(
            "SELECT seq,ts,seat,kind FROM events WHERE run_key=? ORDER BY seq LIMIT ?",
            (run_key, rt_common.MAX_ROWS + 1),
        )
        events = []
        for index, (seq, ts, seat, kind) in enumerate(rows, 1):
            if index > rt_common.MAX_ROWS:
                raise ValueError("stored run exceeds event limit")
            events.append(_event(seq, ts, seat, kind, index))
    return events


def _reference(event: Event) -> dict[str, Any]:
    return {"seq": event.seq, "ts": event.ts, "seat": event.seat, "kind": event.kind}


def _record(
    kind: str, previous: Event | None, current: Event, tolerance: float,
    counts: dict[str, int], findings: list[dict[str, Any]],
) -> None:
    if previous is None or previous.ts <= current.ts:
        return
    assert previous.seq < current.seq
    seconds = previous.ts - current.ts
    if seconds <= tolerance:
        return
    if not math.isfinite(seconds):
        raise ValueError(f"event {current.seq}: timestamp difference exceeds numeric range")
    counts[kind] += 1
    if len(findings) < MAX_FINDINGS:
        findings.append({"kind": kind, "previous": _reference(previous),
                         "current": _reference(current), "seconds": seconds})


def diagnose(events: Sequence[Event], tolerance_seconds: float = 0.0) -> dict[str, Any]:
    if not 0 < len(events) <= rt_common.MAX_ROWS:
        raise ValueError("expected a nonempty bounded event sequence")
    if not math.isfinite(tolerance_seconds) or tolerance_seconds < 0:
        raise ValueError("expected finite nonnegative tolerance")
    counts = dict.fromkeys(KINDS, 0)
    findings: list[dict[str, Any]] = []
    seat_high: dict[str, Event] = {}
    top: list[Event] = []
    previous = None
    for index, current in enumerate(events, 1):
        assert current.seq == index and math.isfinite(current.ts)
        _record("non_monotonic", previous, current, tolerance_seconds, counts, findings)
        previous = current
        if current.seat is None:
            continue
        same = seat_high.get(current.seat)
        other = next((event for event in top if event.seat != current.seat), None)
        _record("seat_non_monotonic", same, current, tolerance_seconds, counts, findings)
        _record("cross_seat_order", other, current, tolerance_seconds, counts, findings)
        if same is None or current.ts > same.ts:
            seat_high[current.seat] = current
            top = sorted([event for event in top if event.seat != current.seat] + [current],
                         key=lambda event: (-event.ts, event.seq))[:2]
        assert len(top) <= 2
    total = sum(counts.values())
    assert 0 <= len(findings) <= min(total, MAX_FINDINGS)
    return {"schema": SCHEMA, "ok": total == 0, "event_count": len(events),
            "seat_count": len(seat_high), "tolerance_seconds": tolerance_seconds,
            "counts": counts, "violation_count": total, "findings": findings,
            "omitted_findings": total - len(findings)}


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Clock skew: {'PASS' if report['ok'] else 'FAIL'}",
             f"events={report['event_count']} seats={report['seat_count']} "
             f"tolerance_seconds={report['tolerance_seconds']} violations={report['violation_count']}"]
    lines.extend(f"{kind}={report['counts'][kind]}" for kind in KINDS)
    for finding in report["findings"]:
        previous, current = finding["previous"], finding["current"]
        lines.append(f"{finding['kind']}: seq={previous['seq']} seat={previous['seat']} "
                     f"ts={previous['ts']} -> seq={current['seq']} seat={current['seat']} "
                     f"ts={current['ts']} reversal={finding['seconds']}s")
    if report["omitted_findings"]:
        lines.append(f"omitted_findings={report['omitted_findings']}")
    return "\n".join(lines)


def _source(args: argparse.Namespace) -> tuple[Path, list[Event]]:
    if args.db is not None:
        if args.path is not None or not args.run_key:
            raise ValueError("--db requires --run-key and excludes a log path")
        return args.db, _load_db(args.db, args.run_key)
    if args.path is None or args.run_key is not None:
        raise ValueError("provide a log path or --db with --run-key")
    path = args.path / "events.jsonl" if args.path.is_dir() else args.path
    return path, _load_log(path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        source, events = _source(args)
        report = diagnose(events, args.tolerance_seconds)
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is None:
            print(rendered, end="")
        else:
            if args.out.resolve() == source.resolve() or (
                args.out.exists() and args.out.samefile(source)
            ):
                raise ValueError("output must not overwrite input evidence")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (ValueError, OverflowError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _simulate(seed: int, fault: str) -> list[Event]:
    assert fault in ("none", "rollback", "offset")
    rng = random.Random(seed)
    now = 1000.0
    events = []
    for index, seat in enumerate(("a", "b", "a", "b", "a", "b", "c"), 1):
        now += rng.randrange(1, 5) * 0.25
        offset = 0.0
        if fault == "rollback" and index == 5:
            offset = -8.0
        if fault == "offset" and seat == "b":
            offset = -8.0
        events.append(Event(index, now + offset, seat, "claim"))
    return events


def _dst_clocks() -> None:
    for seed in range(16):
        clean = _simulate(seed, "none")
        assert diagnose(clean)["ok"]
        rollback = _simulate(seed, "rollback")
        report = diagnose(rollback)
        assert report["counts"] == dict.fromkeys(KINDS, 1)
        assert all(finding["current"]["seq"] == 5 for finding in report["findings"])
        assert report == diagnose(_simulate(seed, "rollback"))
        offset = _simulate(seed, "offset")
        report = diagnose(offset)
        assert report["counts"] == {"non_monotonic": 3, "seat_non_monotonic": 0,
                                    "cross_seat_order": 3}
        assert [finding["current"]["seq"] for finding in report["findings"]
                if finding["kind"] == "cross_seat_order"] == [2, 4, 6]
        assert diagnose(offset, 8.0)["ok"]
    events = [Event(i, ts, seat, "claim") for i, (ts, seat) in enumerate(
        ((10.0, "a"), (9.0, "b"), (8.0, "a"), (8.5, "b"), (10.0, "c")), 1)]
    report = diagnose(events)
    assert report["counts"] == {"non_monotonic": 2, "seat_non_monotonic": 2,
                                "cross_seat_order": 3}
    assert report["findings"][-1]["previous"]["seq"] == 1
    assert diagnose(events, 2.0)["ok"]
    tied = [Event(i, 10.0, seat, "claim") for i, seat in enumerate(("a", None, "b"), 1)]
    assert diagnose(tied)["ok"]
    many = [Event(i, 1000.0 - i, "a", "claim") for i in range(1, 201)]
    report = diagnose(many)
    assert report["violation_count"] == 398 and len(report["findings"]) == MAX_FINDINGS
    assert report["omitted_findings"] == 398 - MAX_FINDINGS


def _write_log(path: Path, events: Sequence[Event]) -> None:
    prev = rt_common.GENESIS
    with path.open("w", encoding="utf-8") as handle:
        for event in events:
            row = rt_common.make_row(prev, event.seq, event.ts, event.kind, event.seat, {})
            handle.write(canon(row) + "\n")
            prev = row["entry_hash"]


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    log = root / "events.jsonl"
    _write_log(log, _simulate(42, "none"))
    code, output, errors = _capture((str(root), "--strict", "--json"))
    assert code == 0 and not errors and json.loads(output)["ok"]
    assert output == canon(json.loads(output)) + "\n"
    _write_log(log, _simulate(42, "offset"))
    args = (str(log), "--json")
    code, output, errors = _capture(args)
    assert code == 0 and not errors and not json.loads(output)["ok"]
    assert _capture((*args, "--strict")) == (1, output, "")
    target = root / "nested" / "report.json"
    assert _capture((*args, "--strict", "--out", str(target))) == (1, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, text, errors = _capture((str(log),))
    assert code == 0 and not errors and "cross_seat_order=3" in text
    assert _capture((*args, "--strict", "--tolerance-seconds", "8"))[0] == 0
    code, text, errors = _capture(("--help",))
    assert code == 0 and not errors and "--tolerance-seconds" in text
    original = log.read_bytes()
    for invalid in ((), ("--db", str(log)), (str(log), "--run-key", "x"),
                    (*args, "--tolerance-seconds", "nan"), (*args, "--tolerance-seconds", "-1"),
                    (*args, "--out", str(log)), (str(root / "missing"),)):
        code, text, errors = _capture(invalid)
        assert code == 2 and not text and "error:" in errors
    assert log.read_bytes() == original
    log.write_bytes(original + b"broken\n")
    assert _capture(args)[0] == 2
    log.write_bytes(b"")
    assert _capture(args)[0] == 2
    log.write_bytes(original)


def _dst_db(root: Path) -> None:
    path = root / "events.db"
    events = _simulate(42, "offset")
    with closing(sqlite3.connect(path)) as conn, conn:
        store._init_db(conn)
        conn.execute("INSERT INTO runs(run_key,chain_ok) VALUES ('test',1),('other',0)")
        for event in reversed(events):
            conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                         ("test", event.seq, event.ts, 0.0, event.seat, event.kind, "{}"))
        conn.execute("INSERT INTO events VALUES ('other',1,9999,0,'x','claim','{}')")
    args = ("--db", str(path), "--run-key", "test", "--json", "--strict")
    code, output, errors = _capture(args)
    assert code == 1 and not errors and json.loads(output) == diagnose(events)
    assert _capture(("--db", str(path), "--run-key", "missing"))[0] == 2
    assert _capture(("--db", str(path), "--run-key", "other"))[0] == 2
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM events WHERE run_key='test' AND seq=2")
    assert _capture(args)[0] == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_clocks()
    with tempfile.TemporaryDirectory(prefix="clock-skew-", dir=root) as temporary:
        _dst_cli(Path(temporary))
        _dst_db(Path(temporary))


if __name__ == "__main__":
    raise SystemExit(main())

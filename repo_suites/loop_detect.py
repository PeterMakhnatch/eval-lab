from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from . import store, trace_audit
from .rt_common import canon

SCHEMA = 1
DEFAULT_REPEAT = 3
MAX_REPEATS = 64
DEFAULT_STALL_SECONDS = 120.0
MAX_PERIOD = 4
MAX_RUNS = 10_000
MAX_ROWS = 200_000


class Action(NamedTuple):
    at: str
    digest: str | None


class Record(NamedTuple):
    at: str
    kind: str
    digest: str | None


class Event(NamedTuple):
    seq: int
    offset: float


TraceKey = tuple[str, str, str]
SeatKey = tuple[str, str]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.loop_detect",
        description="Flag repeated tool actions and observed seat inactivity in stored trajectories.",
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--run", help="select a run key or label (all runs by default)")
    parser.add_argument("--min-repeats", type=int, default=DEFAULT_REPEAT,
                        help=f"minimum repetitions of an exact action pattern (2 to {MAX_REPEATS}, period 1 to 4)")
    parser.add_argument("--stall-seconds", type=float, default=DEFAULT_STALL_SECONDS,
                        help="minimum gap between observed WAL events of the same seat")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any finding is present")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _bounded_rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...],
                  cap: int) -> list[tuple[Any, ...]]:
    assert 0 < cap <= MAX_ROWS
    rows = conn.execute(sql + " LIMIT ?", (*params, cap + 1)).fetchall()
    if len(rows) > cap:
        raise ValueError(f"scan exceeds {cap} rows; select a narrower warehouse or run")
    return rows


def _position(at: str) -> tuple[int, ...]:
    parts = at.split(".")
    if len(parts) != 3 or not all(part.isascii() and part.isdecimal() for part in parts):
        raise ValueError(f"invalid record position: {at!r}")
    return tuple(int(part) for part in parts)


def _digest(text: str) -> str | None:
    if not text.strip() or "\n[clipped " in text:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_records(conn: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> dict[TraceKey, list[Record]]:
    rows = _bounded_rows(conn, """
        SELECT r.run_key, r.seat, r.source, r.at, r.kind, r.prefix_digest, p.text, r.suffix_text
        FROM records r JOIN runs u ON r.run_key=u.run_key
        LEFT JOIN prefixes p ON r.prefix_digest=p.digest
        WHERE r.kind IN ('prompt','assistant','tool_input','tool_result')
        """ + where, params, MAX_ROWS)
    groups: dict[TraceKey, list[Record]] = defaultdict(list)
    for key, seat, source, at, kind, prefix, text, suffix in rows:
        if not all(isinstance(value, str) and value for value in (key, seat, source, at)):
            raise ValueError("invalid stored trajectory identity")
        if prefix is not None and not isinstance(text, str):
            raise ValueError(f"missing trace prefix at {key}:{at}")
        if not isinstance(suffix, str):
            raise ValueError(f"invalid trace suffix at {key}:{at}")
        digest = _digest((text or "") + suffix) if kind == "tool_input" else None
        groups[key, seat, source].append(Record(at, kind, digest))
    for records in groups.values():
        records.sort(key=lambda record: _position(record.at))
    return groups


def _load_events(conn: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> dict[SeatKey, list[Event]]:
    rows = _bounded_rows(conn, """
        SELECT e.run_key,e.seat,e.seq,e.offset_sec
        FROM events e JOIN runs u ON e.run_key=u.run_key
        WHERE e.seat IS NOT NULL AND e.seat != ''
        """ + where + " ORDER BY e.run_key,e.seat,e.seq", params, MAX_ROWS)
    groups: dict[SeatKey, list[Event]] = defaultdict(list)
    for key, seat, seq, offset in rows:
        if type(seq) is not int or seq < 1 or type(offset) not in (int, float):
            raise ValueError(f"invalid event position or time for {key}:{seat}")
        if not math.isfinite(offset) or offset < 0:
            raise ValueError(f"invalid event offset for {key}:{seat}")
        events = groups[key, seat]
        if events and offset < events[-1].offset:
            raise ValueError(f"nonmonotonic event offset for {key}:{seat}")
        events.append(Event(seq, float(offset)))
    return groups


def _match_period(actions: Sequence[Action], start: int, minimum: int) -> int:
    assert 0 <= start < len(actions) <= MAX_ROWS
    assert minimum >= 2
    for period in range(1, MAX_PERIOD + 1):
        if start + period * minimum > len(actions):
            break
        pattern = tuple(action.digest for action in actions[start:start + period])
        if None in pattern:
            continue
        if all(actions[start + i].digest == pattern[i % period] for i in range(period, period * minimum)):
            return period
    return 0


def _loops(actions: Sequence[Action], minimum: int) -> list[dict[str, Any]]:
    assert len(actions) <= MAX_ROWS
    findings: list[dict[str, Any]] = []
    start = 0
    while start < len(actions):
        period = _match_period(actions, start, minimum)
        if not period:
            start += 1
            continue
        end = start + period * minimum
        while end < len(actions) and actions[end].digest == actions[start + (end - start) % period].digest:
            end += 1
        end -= (end - start) % period
        findings.append({
            "kind": "repeated_action_loop", "start_at": actions[start].at,
            "end_at": actions[end - 1].at, "period": period, "repetitions": (end - start) // period,
            "action_digests": [action.digest for action in actions[start:start + period]],
        })
        assert end > start
        start = end
    return findings


def _trace_findings(records: Sequence[Record], minimum: int) -> list[dict[str, Any]]:
    assert 0 < len(records) <= MAX_ROWS
    if all(record.kind == "prompt" for record in records):
        return [{"kind": "no_response", "start_at": records[0].at, "end_at": records[-1].at}]
    actions = [Action(record.at, record.digest) for record in records if record.kind == "tool_input"]
    return _loops(actions, minimum)


def _event_findings(events: Sequence[Event], seconds: float) -> list[dict[str, Any]]:
    assert 0 < len(events) <= MAX_ROWS
    findings = []
    for previous, current in pairwise(events):
        gap = current.offset - previous.offset
        assert gap >= 0
        if gap >= seconds:
            findings.append({"kind": "seat_stall", "start_seq": previous.seq, "end_seq": current.seq,
                             "gap_seconds": round(gap, 6)})
    return findings


def build_report(db: Path, run: str | None = None, min_repeats: int = DEFAULT_REPEAT,
                 stall_seconds: float = DEFAULT_STALL_SECONDS) -> dict[str, Any]:
    assert isinstance(db, Path)
    if run == "":
        raise ValueError("run selector must not be empty")
    if type(min_repeats) is not int or not 2 <= min_repeats <= MAX_REPEATS:
        raise ValueError(f"min-repeats must be between 2 and {MAX_REPEATS}")
    if not math.isfinite(stall_seconds) or stall_seconds <= 0:
        raise ValueError("stall-seconds must be finite and positive")
    where = " AND (u.run_key=? OR u.label=?)" if run is not None else ""
    params = (run, run) if run is not None else ()
    with closing(store._readonly(db)) as conn:
        conn.execute("BEGIN")
        runs = _bounded_rows(conn, "SELECT u.run_key,u.label FROM runs u WHERE 1=1" + where,
                             params, MAX_RUNS)
        if run is not None and not runs:
            raise ValueError(f"unknown run: {run}")
        traces = _load_records(conn, where, params)
        events = _load_events(conn, where, params)
    labels = dict(runs)
    findings = []
    for (key, seat, source), records in sorted(traces.items()):
        for finding in _trace_findings(records, min_repeats):
            findings.append({"run_key": key, "label": labels[key], "seat": seat, "source": source, **finding})
    for (key, seat), seat_events in sorted(events.items()):
        for finding in _event_findings(seat_events, stall_seconds):
            findings.append({"run_key": key, "label": labels[key], "seat": seat, "source": "events", **finding})
    trace_seats = {(key, seat) for key, seat, _ in traces}
    timed_seats = {key for key, seat_events in events.items() if len(seat_events) >= 2}
    return {
        "schema": SCHEMA, "ok": not findings, "run_count": len(runs),
        "trace_count": len(traces), "trajectory_seat_count": len(trace_seats),
        "timed_seat_count": len(timed_seats), "finding_count": len(findings),
        "min_repeats": min_repeats, "stall_seconds": stall_seconds, "findings": findings,
    }


def format_text(report: dict[str, Any]) -> str:
    lines = [f"runs={report['run_count']} traces={report['trace_count']} "
             f"trajectory_seats={report['trajectory_seat_count']} timed_seats={report['timed_seat_count']} "
             f"findings={report['finding_count']}"]
    for finding in report["findings"]:
        identity = f"{finding['run_key']} {finding['seat']} {finding['source']}"
        if finding["kind"] == "seat_stall":
            evidence = f"seq={finding['start_seq']}..{finding['end_seq']} gap_seconds={finding['gap_seconds']}"
        else:
            evidence = f"at={finding['start_at']}..{finding['end_at']}"
            if finding["kind"] == "repeated_action_loop":
                evidence += f" period={finding['period']} repetitions={finding['repetitions']}"
        lines.append(f"{identity} {finding['kind']} {evidence}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, args.run, args.min_repeats, args.stall_seconds)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is None:
            print(text, end="")
        else:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the warehouse")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_trace(commands: Sequence[str], seat: str, source_index: int, rng: random.Random) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    source = f"{seat}.stdout.log"
    trace_audit._add_record(records, f"{source_index}.0.0", "prompt", source, seat, "Do the work", 800)
    for turn, command in enumerate(commands, start=8):
        trace_audit._add_record(records, f"{source_index}.{turn}.0", "tool_input", source, seat, command, 800)
        trace_audit._add_record(records, f"{source_index}.{turn}.1", "tool_result", source, seat, "output", 800)
    prefixes = trace_audit._dedupe_prefixes(records)
    rng.shuffle(records)
    return {"records": records, "prefix_table": prefixes}


def _dst_seed(db: Path, seed: int, fault: bool) -> None:
    rng = random.Random(seed)
    repeated = "cat " + "long-directory/" * 12 + "file"
    alternating = ("ls", "pwd") * 3
    clean = [f"{repeated}-{i}" for i in range(12)]
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for key, label in (("native", "native-label"), ("harbor", "harbor-label")):
            conn.execute("INSERT INTO runs(run_key,label) VALUES (?,?)", (key, label))
        for index, (key, seat, commands) in enumerate((
            ("native", "a", ["ls", repeated, repeated, repeated] if fault else clean),
            ("native", "b", ["other"] if fault else clean),
            ("harbor", "main", alternating if fault else clean),
            ("harbor", "helper", [] if fault else clean),
        )):
            store._store_trace(conn, key, key, _dst_trace(commands, seat, index, rng))
        gap = 120.0 if fault else 1.0
        start = float(rng.randrange(100))
        rows = [("native", 1, start, 0.0, "a", "claim", "{}"),
                ("native", 2, start + 1, 1.0, "b", "push", "{}"),
                ("native", 3, start + gap, gap, "a", "push", "{}")]
        rng.shuffle(rows)
        conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?)", rows)


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(db: Path, root: Path, report: dict[str, Any]) -> None:
    base = ("--db", str(db), "--json")
    code, output, errors = _capture((*base, "--strict"))
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    code, output, errors = _capture(base)
    assert code == 0 and errors == "" and json.loads(output) == report
    target = root / "nested" / "loops.json"
    code, output, errors = _capture((*base, "--out", str(target)))
    assert code == 0 and not output and not errors
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(("--db", str(db), "--run", "native-label"))
    assert code == 0 and not errors and "seat_stall" in output and "harbor" not in output
    code, output, errors = _capture((*base, "--run", "native", "--min-repeats", "4", "--stall-seconds", "121", "--strict"))
    assert code == 0 and not errors and json.loads(output)["ok"]
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--stall-seconds" in output and not errors
    for extra in (("--min-repeats", "1"), ("--min-repeats", str(MAX_REPEATS + 1)),
                  ("--stall-seconds", "nan"), ("--run", "missing"), ("--out", str(db))):
        code, output, errors = _capture((*base, *extra))
        assert code == 2 and not output and "error:" in errors


def _dst_fault(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM prefixes")
    code, output, errors = _capture(("--db", str(db), "--json"))
    assert code == 2 and not output and "missing trace prefix" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="loop-dst-", dir=root) as raw:
        local = Path(raw)
        clean = local / "clean.db"
        _dst_seed(clean, 17, False)
        assert build_report(clean)["ok"]
        assert _capture(("--db", str(clean), "--strict"))[0] == 0
        baseline = None
        for seed in (17, 53, 101):
            db = local / f"fault-{seed}.db"
            _dst_seed(db, seed, True)
            report = build_report(db)
            assert not report["ok"] and report["finding_count"] == 4
            assert report["timed_seat_count"] == 1 and report["trajectory_seat_count"] == 4
            loops = [f for f in report["findings"] if f["kind"] == "repeated_action_loop"]
            assert {(f["seat"], f["period"], f["repetitions"]) for f in loops} == {("a", 1, 3), ("main", 2, 3)}
            assert next(f for f in loops if f["seat"] == "a")["end_at"] == "0.11.0"
            assert any(f["kind"] == "seat_stall" and f["gap_seconds"] == 120 for f in report["findings"])
            assert any(f["kind"] == "no_response" and f["seat"] == "helper" for f in report["findings"])
            assert baseline is None or report == baseline
            baseline = report
            _dst_cli(db, local, report)
            _dst_fault(db)
        assert _capture(("--db", str(local / "missing.db")))[0] == 2
        clipped = [Action(str(i), None) for i in range(5)]
        assert not _loops(clipped, 2)


if __name__ == "__main__":
    raise SystemExit(main())

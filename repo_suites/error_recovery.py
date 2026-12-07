from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from . import error_fingerprint, store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 100_000
MAX_RECORDS = 400_000
MAX_WINDOW = 1_000
DEFAULT_WINDOW = 5
DEFAULT_MIN_RECOVERY = 0.5
OUTCOMES = ("recovered", "repeated", "abandoned", "run-ending")
UNKNOWN = "unknown"

_RUN_SQL = """
SELECT r.run_key FROM runs r
WHERE (? IS NULL OR r.task=?) AND (? IS NULL OR r.mode=?)
AND (? IS NULL OR EXISTS (
    SELECT 1 FROM seats s WHERE s.run_key=r.run_key AND COALESCE(s.model,'unknown')=?
))
AND (? IS NULL OR EXISTS (
    SELECT 1 FROM seats s WHERE s.run_key=r.run_key AND (s.seat=? OR s.seat||'.pass2'=?)
))
ORDER BY r.run_key LIMIT ?
"""

_RECORD_SQL = """
SELECT rec.run_key,rec.at,rec.source,rec.seat,COALESCE(s.model,'unknown'),rec.is_error,
       COALESCE(p.text,'')||COALESCE(rec.suffix_text,'')
FROM records rec JOIN runs r ON r.run_key=rec.run_key
LEFT JOIN seats s ON s.run_key=rec.run_key AND (s.seat=rec.seat OR s.seat||'.pass2'=rec.seat)
LEFT JOIN prefixes p ON p.digest=rec.prefix_digest
WHERE rec.kind='tool_result'
AND (? IS NULL OR r.task=?) AND (? IS NULL OR r.mode=?)
AND (? IS NULL OR COALESCE(s.model,'unknown')=?)
AND (? IS NULL OR rec.seat=? OR rec.seat=?||'.pass2')
LIMIT ?
"""

StreamKey = tuple[str, str, str, str, str]
Stats = dict[str, Any]


@dataclass(frozen=True)
class Call:
    failed: bool
    error_class: str = ""


@dataclass(frozen=True)
class Event:
    error_class: str
    model: str
    seat: str
    outcome: str
    steps: int | None


def _bounded(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return value

    return parse


def _probability(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.error_recovery",
        description="Classify what follows failed tool calls within a bounded per-seat step window.",
    )
    parser.add_argument("--db", required=True, type=Path, help="repo-suites trace store")
    for name in ("task", "mode", "model", "seat"):
        parser.add_argument(f"--{name}")
    parser.add_argument(
        "--window", type=_bounded(1, MAX_WINDOW), default=DEFAULT_WINDOW,
        help="maximum number of later tool calls to inspect",
    )
    parser.add_argument(
        "--min-recovery-probability", type=_probability, default=DEFAULT_MIN_RECOVERY,
        help="minimum probability for every nonempty aggregate in strict mode",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 on a recovery-probability breach")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _at_key(raw: str) -> tuple[int, ...]:
    parts = raw.split(".")
    if not 1 <= len(parts) <= 8 or any(
        not part.isascii() or not part.isdigit() or len(part) > 12 for part in parts
    ):
        raise ValueError(f"invalid record position: {raw!r}")
    return tuple(int(part) for part in parts)


def _selected_runs(conn: sqlite3.Connection, filters: Sequence[str | None]) -> set[str]:
    task, mode, model, seat = filters
    params = (task, task, mode, mode, model, model, seat, seat, seat, MAX_RUNS + 1)
    rows = conn.execute(_RUN_SQL, params).fetchall()
    if len(rows) > MAX_RUNS:
        raise ValueError(f"error recovery exceeds {MAX_RUNS} matching runs")
    selected = {row[0] for row in rows}
    assert len(selected) == len(rows)
    assert all(isinstance(key, str) and key for key in selected)
    return selected


def _load_ordered_streams(
    db_path: Path, filters: Sequence[str | None]
) -> tuple[int, dict[StreamKey, list[Call]]]:
    task, mode, model, seat = filters
    params = (task, task, mode, mode, model, model, seat, seat, seat, MAX_RECORDS + 1)
    rows_with_positions: dict[StreamKey, list[tuple[tuple[int, ...], Call]]] = {}
    with closing(store._readonly(db_path)) as conn:
        selected = _selected_runs(conn, filters)
        rows = conn.execute(_RECORD_SQL, params)
        for index, (key, at, source, raw_seat, row_model, failed, text) in enumerate(rows):
            if index >= MAX_RECORDS:
                raise ValueError(f"error recovery exceeds {MAX_RECORDS} matching tool calls")
            assert key in selected
            if not all(isinstance(value, str) for value in (at, source, raw_seat, row_model, text)):
                raise ValueError(f"invalid tool record in run {key}")
            stream = (key, source, raw_seat, row_model, raw_seat.removesuffix(".pass2"))
            error_class = error_fingerprint.fingerprint(text)[1] if failed else ""
            rows_with_positions.setdefault(stream, []).append((_at_key(at), Call(bool(failed), error_class)))
    streams = {
        stream: [call for _, call in sorted(values, key=lambda item: item[0])]
        for stream, values in rows_with_positions.items()
    }
    return len(selected), streams


def _classify(calls: Sequence[Call], index: int, window: int) -> tuple[str, int | None]:
    assert calls[index].failed and 1 <= window <= MAX_WINDOW
    error_class = calls[index].error_class
    repeated = False
    stop = min(len(calls), index + window + 1)
    for later in range(index + 1, stop):
        call = calls[later]
        if not call.failed:
            return "recovered", later - index
        repeated = repeated or call.error_class == error_class
    if index + 1 == len(calls):
        return "run-ending", None
    return ("repeated" if repeated else "abandoned"), None


def _events(streams: Mapping[StreamKey, Sequence[Call]], window: int) -> list[Event]:
    found: list[Event] = []
    for (_, _, _, model, seat), calls in sorted(streams.items()):
        assert len(calls) <= MAX_RECORDS
        for index, call in enumerate(calls):
            if call.failed:
                outcome, steps = _classify(calls, index, window)
                found.append(Event(call.error_class, model, seat, outcome, steps))
    assert len(found) <= MAX_RECORDS
    return found


def _new_stats() -> Stats:
    return {"failures": 0, **dict.fromkeys(OUTCOMES, 0), "recovery_steps": []}


def _add(stats: Stats, event: Event) -> None:
    assert event.outcome in OUTCOMES and stats["failures"] < MAX_RECORDS
    stats["failures"] += 1
    stats[event.outcome] += 1
    if event.steps is not None:
        assert event.outcome == "recovered" and 1 <= event.steps <= MAX_WINDOW
        stats["recovery_steps"].append(event.steps)
    else:
        assert event.outcome != "recovered"


def _finish(stats: Stats) -> dict[str, Any]:
    failures = stats["failures"]
    recovered = stats["recovered"]
    steps = stats["recovery_steps"]
    assert failures <= MAX_RECORDS and len(steps) == recovered
    assert sum(stats[outcome] for outcome in OUTCOMES) == failures
    return {
        "failures": failures,
        **{outcome: stats[outcome] for outcome in OUTCOMES},
        "recovery_probability": round(recovered / failures, 6) if failures else 0.0,
        "median_steps_to_recover": statistics.median(steps) if steps else None,
    }


def _groups(events: Sequence[Event]) -> tuple[Stats, dict[str, dict[str, Stats]]]:
    total = _new_stats()
    grouped = {name: {} for name in ("error_class", "model", "seat")}
    for event in events:
        _add(total, event)
        for name in grouped:
            value = getattr(event, name)
            stats = grouped[name].setdefault(value, _new_stats())
            _add(stats, event)
    assert total["failures"] == len(events)
    return total, grouped


def _format_groups(grouped: Mapping[str, Mapping[str, Stats]]) -> dict[str, list[dict[str, Any]]]:
    return {
        dimension: [
            {dimension: value, **_finish(stats)}
            for value, stats in sorted(values.items())
        ]
        for dimension, values in grouped.items()
    }


def _breaches(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    limit = report["min_recovery_probability"]
    cells = [("overall", "all", report["totals"])]
    for dimension in ("error_class", "model", "seat"):
        cells.extend((dimension, row[dimension], row) for row in report[f"by_{dimension}"])
    return [
        {"dimension": dimension, "name": name, "failures": row["failures"],
         "recovery_probability": row["recovery_probability"], "limit": limit}
        for dimension, name, row in cells
        if row["failures"] and row["recovery_probability"] < limit
    ]


def analyze_recovery(
    db_path: Path, task: str | None = None, mode: str | None = None,
    model: str | None = None, seat: str | None = None, window: int = DEFAULT_WINDOW,
    min_recovery_probability: float = DEFAULT_MIN_RECOVERY,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(window) is not int or not 1 <= window <= MAX_WINDOW:
        raise ValueError(f"window must be an integer from 1 to {MAX_WINDOW}")
    if not math.isfinite(min_recovery_probability) or not 0.0 <= min_recovery_probability <= 1.0:
        raise ValueError("min_recovery_probability must be a number from 0 to 1")
    filters = (task, mode, model, seat)
    if any(value is not None and (not isinstance(value, str) or not value.strip()) for value in filters):
        raise ValueError("task, mode, model and seat filters must be nonempty strings")
    run_count, streams = _load_ordered_streams(db_path, filters)
    total, grouped = _groups(_events(streams, window))
    report = {
        "schema": SCHEMA,
        "filters": dict(zip(("task", "mode", "model", "seat"), filters, strict=True)),
        "window": window,
        "min_recovery_probability": min_recovery_probability,
        "run_count": run_count,
        "totals": _finish(total),
        **_format_groups(grouped),
    }
    report["by_error_class"] = report.pop("error_class")
    report["by_model"] = report.pop("model")
    report["by_seat"] = report.pop("seat")
    report["breaches"] = _breaches(report)
    report["ok"] = not report["breaches"]
    return report


def _summary_text(name: str, stats: Mapping[str, Any]) -> str:
    median = stats["median_steps_to_recover"]
    rendered = "n/a" if median is None else str(median)
    counts = " ".join(f"{outcome}={stats[outcome]}" for outcome in OUTCOMES)
    return (
        f"{name} failures={stats['failures']} {counts} "
        f"recovery_probability={stats['recovery_probability']:.6f} median_steps_to_recover={rendered}"
    )


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} ok={report['ok']} run_count={report['run_count']} "
        f"window={report['window']}",
        _summary_text("overall", report["totals"]),
    ]
    for dimension, title in (("error_class", "class"), ("model", "model"), ("seat", "seat")):
        for row in report[f"by_{dimension}"]:
            lines.append(_summary_text(f"{title}={row[dimension]}", row))
    lines.extend(
        f"breach dimension={row['dimension']} name={row['name']} "
        f"recovery_probability={row['recovery_probability']} limit={row['limit']}"
        for row in report["breaches"]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_recovery(
            args.db, args.task, args.mode, args.model, args.seat,
            args.window, args.min_recovery_probability,
        )
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(rendered)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _seed_dst(db: Path) -> None:
    scenarios = (
        ("recovered", "a", "m-a", ((True, "TimeoutError: timed out"), (True, "TimeoutError: timed out"), (False, "ok"))),
        ("repeated", "b", "m-b", ((True, "PermissionError: denied"), (True, "PermissionError: denied"))),
        ("abandoned", "c", "m-c", ((True, "FileNotFoundError: missing"), (True, "ValueError: bad"))),
        ("ending", "d", "m-d", ((True, "TimeoutError: timed out"),)),
    )
    records = []
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for run, seat, model, calls in scenarios:
            conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", (run, "api", "team", 0.0))
            conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (run, seat, model))
            for index, (failed, text) in enumerate(calls):
                records.append((run, f"0.{index + 1}.1", "tool_result", f"{seat}.stdout.log", seat,
                                text, int(failed)))
        random.Random(17).shuffle(records)
        conn.executemany(
            "INSERT INTO records(run_key,at,kind,source,seat,suffix_text,is_error) VALUES (?,?,?,?,?,?,?)",
            records,
        )


def _dst_reports(db: Path) -> None:
    report = analyze_recovery(db, window=2)
    assert report["run_count"] == 4 and report["totals"] == {
        "failures": 7, "recovered": 2, "repeated": 1, "abandoned": 1, "run-ending": 3,
        "recovery_probability": round(2 / 7, 6), "median_steps_to_recover": 1.5,
    }
    assert [row["error_class"] for row in report["by_error_class"]] == [
        "FileNotFoundError: missing", "PermissionError: denied", "TimeoutError: timed out", "ValueError: bad",
    ]
    assert report["by_model"][0]["model"] == "m-a" and report["by_model"][0]["recovery_probability"] == 1.0
    assert report["by_seat"][2]["seat"] == "c" and report["by_seat"][2]["abandoned"] == 1
    assert not report["ok"] and len(report["breaches"]) == 10
    narrow = analyze_recovery(db, window=1)
    assert narrow["totals"]["recovered"] == 1 and narrow["totals"]["repeated"] == 2
    assert narrow["totals"]["median_steps_to_recover"] == 1
    filtered = analyze_recovery(db, model="m-a", seat="a", task="api", mode="team", window=2)
    assert filtered["run_count"] == 1 and filtered["ok"] and filtered["totals"]["failures"] == 2
    assert analyze_recovery(db, task="missing")["run_count"] == 0
    assert canon(report) == canon(analyze_recovery(db, window=2))


def _dst_cli(db: Path, root: Path) -> None:
    base = ("--db", str(db), "--window", "2")
    code, output, errors = _capture(lambda: main((*base, "--json")))
    assert code == 0 and errors == "" and output == canon(analyze_recovery(db, window=2)) + "\n"
    code, output, errors = _capture(lambda: main(base))
    assert code == 0 and errors == "" and output == format_text(analyze_recovery(db, window=2)) + "\n"
    code, output, errors = _capture(lambda: main((*base, "--model", "m-a", "--strict")))
    assert code == 0 and output and errors == ""
    code, _, errors = _capture(lambda: main((*base, "--strict")))
    assert code == 1 and errors == ""
    target = root / "nested" / "recovery.json"
    code, output, errors = _capture(lambda: main((*base, "--json", "--out", str(target))))
    assert code == 0 and output == errors == ""
    assert target.read_text(encoding="utf-8") == canon(analyze_recovery(db, window=2)) + "\n"
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--window" in output and errors == ""
    for argv in ((), (*base, "--window", "0"), (*base, "--min-recovery-probability", "nan"),
                 ("--db", str(root / "missing.db"))):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors


def _dst_faults(db: Path) -> None:
    for call in (
        lambda: analyze_recovery(db, window=0),
        lambda: analyze_recovery(db, min_recovery_probability=math.inf),
        lambda: analyze_recovery(db, task=""),
    ):
        try:
            call()
        except ValueError:
            pass
        else:
            raise AssertionError("invalid input accepted")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO records(run_key,at,kind,source,seat,suffix_text,is_error) VALUES (?,?,?,?,?,?,?)",
            ("ending", "bad", "tool_result", "d.stdout.log", "d", "fault", 1),
        )
    try:
        analyze_recovery(db)
    except ValueError as exc:
        assert "invalid record position" in str(exc)
    else:
        raise AssertionError("malformed record position accepted")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = root / "recovery.db"
    _seed_dst(db)
    _dst_reports(db)
    _dst_cli(db, root)
    _dst_faults(db)
    args = build_parser().parse_args(("--db", str(db)))
    assert args.window == DEFAULT_WINDOW and args.min_recovery_probability == DEFAULT_MIN_RECOVERY
    assert args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

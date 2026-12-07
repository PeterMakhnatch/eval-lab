from __future__ import annotations

import argparse
import importlib
import math
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import builder, store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 100_000
MAX_SEAT_ROWS = 800_000
MIN_TIMEOUT_SEC = 60.0
MAX_TIMEOUT_SEC = 86_400.0
AT_LIMIT_RATIO = 0.98
DEFAULT_QUANTILE = 0.95
DEFAULT_HEADROOM = 1.25
DEFAULT_LOOSE_RATIO = 1.5
DEFAULT_MIN_SAMPLES = 5
DEFAULT_ROUND_TO = 30.0
DEFAULT_SEAT_TIMEOUT = 540.0
MEASURES = {"suite": "wall_seconds", "seat": "last_event_offset_sec"}
VERDICTS = ("tight", "loose", "ok", "insufficient", "unconfigured")
FLAGGED = ("tight", "loose")
_RANGES = {
    "quantile": (0.01, 1.0), "headroom": (1.0, 10.0), "loose_ratio": (1.0, 100.0),
    "round_to": (1.0, 3600.0), "seat_timeout": (1.0, MAX_TIMEOUT_SEC),
    "suite_timeout": (1.0, MAX_TIMEOUT_SEC),
}
_RUN_FILTER = """
    (:task IS NULL OR COALESCE(runs.task,'unknown')=:task)
    AND (:mode IS NULL OR COALESCE(runs.mode,'unknown')=:mode)
    AND (:passed_only=0 OR runs.reward=1)
"""
_SUITE_SQL = f"""
    SELECT run_key, COALESCE(task,'unknown'), COALESCE(mode,'unknown'), NULL,
           wall_seconds, wall_seconds, COALESCE(reward=1,0)
    FROM runs WHERE wall_seconds IS NOT NULL AND {_RUN_FILTER}
    ORDER BY run_key LIMIT :row_limit
"""
_SEAT_SQL = f"""
    SELECT runs.run_key, COALESCE(runs.task,'unknown'), COALESCE(runs.mode,'unknown'), seats.seat,
           MIN(events.offset_sec), MAX(events.offset_sec), COALESCE(runs.reward=1,0)
    FROM seats
    JOIN runs ON runs.run_key=seats.run_key
    JOIN events ON events.run_key=seats.run_key AND events.seat=seats.seat
    WHERE {_RUN_FILTER}
    GROUP BY seats.run_key, seats.seat ORDER BY seats.run_key, seats.seat LIMIT :row_limit
"""
_UNMEASURED_SQL = f"SELECT COUNT(*) FROM runs WHERE wall_seconds IS NULL AND {_RUN_FILTER}"
_TEXT_KEYS = (
    "samples", "quantile_sec", "max_sec", "current_timeout_sec", "recommended_timeout_sec",
    "verdict", "censored", "saved_per_timeout_sec", "observed_saved_sec", "clipped_runs",
)


class Options(NamedTuple):
    quantile: float = DEFAULT_QUANTILE
    headroom: float = DEFAULT_HEADROOM
    loose_ratio: float = DEFAULT_LOOSE_RATIO
    min_samples: int = DEFAULT_MIN_SAMPLES
    round_to: float = DEFAULT_ROUND_TO
    seat_timeout: float = DEFAULT_SEAT_TIMEOUT
    suite_timeout: float | None = None
    passed_only: bool = False
    task: str | None = None
    mode: str | None = None


class Sample(NamedTuple):
    seconds: float
    passed: bool


Groups = dict[tuple[str, ...], list[Sample]]


def _validate(options: Options) -> None:
    values = options._asdict()
    for name, (low, high) in _RANGES.items():
        value = values[name]
        if value is None and name == "suite_timeout":
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{name} must be a number between {low} and {high}")
    if type(options.min_samples) is not int or not 1 <= options.min_samples <= MAX_RUNS:
        raise ValueError(f"min_samples must be an integer between 1 and {MAX_RUNS}")
    for name in ("task", "mode"):
        value = values[name]
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be a non-empty string")


def _valid_seconds(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _load(
    conn: sqlite3.Connection, sql: str, params: Mapping[str, Any], bound: int,
) -> tuple[Groups, int]:
    assert 0 < bound <= MAX_SEAT_ROWS
    groups: Groups = {}
    skipped = 0
    for index, row in enumerate(conn.execute(sql, {**params, "row_limit": bound + 1})):
        if index >= bound:
            raise ValueError(f"timeout advisor exceeds {bound} duration rows; restrict --task or --mode")
        key, task, mode, seat, low, high, passed = row
        assert all(isinstance(name, str) for name in (key, task, mode)) and passed in (0, 1)
        if not (_valid_seconds(low) and _valid_seconds(high)):
            skipped += 1
            continue
        group = (task, mode) if seat is None else (task, mode, str(seat))
        groups.setdefault(group, []).append(Sample(float(high), bool(passed)))
    return groups, skipped


def _quantile(ordered: Sequence[float], quantile: float) -> float:
    count = len(ordered)
    assert 0 < count <= MAX_SEAT_ROWS and 0 < quantile <= 1
    rank = min(count, max(1, math.ceil(quantile * count - 1e-9)))
    return ordered[rank - 1]


def _recommend(basis: float, options: Options) -> float:
    assert math.isfinite(basis) and basis >= 0
    steps = math.ceil(basis * options.headroom / options.round_to - 1e-9)
    recommended = min(MAX_TIMEOUT_SEC, max(MIN_TIMEOUT_SEC, steps * options.round_to))
    assert MIN_TIMEOUT_SEC <= recommended <= MAX_TIMEOUT_SEC
    return recommended


def _advice(
    samples: Sequence[Sample], quantile_sec: float, current: float | None, options: Options,
) -> dict[str, Any]:
    censored = current is not None and quantile_sec >= current * AT_LIMIT_RATIO
    basis = quantile_sec
    if current is not None and censored:
        basis = max(quantile_sec, current)
    recommended = _recommend(basis, options)
    saved = 0.0
    if current is None:
        verdict = "unconfigured"
    elif censored or recommended > current:
        verdict = "tight"
    elif current > recommended * options.loose_ratio:
        verdict = "loose"
        saved = current - recommended
    else:
        verdict = "ok"
    clipped = [sample for sample in samples if sample.seconds > recommended]
    observed = math.fsum(sample.seconds - recommended for sample in clipped)
    return {
        "censored": censored, "recommended_timeout_sec": recommended, "verdict": verdict,
        "delta_sec": None if current is None else recommended - current,
        "saved_per_timeout_sec": saved,
        "observed_saved_sec": observed if verdict == "loose" else 0.0,
        "clipped_runs": len(clipped), "clipped_passed": sum(sample.passed for sample in clipped),
    }


def _row(
    group: tuple[str, ...], samples: Sequence[Sample], current: float | None, options: Options,
) -> dict[str, Any]:
    ordered = sorted(sample.seconds for sample in samples)
    count = len(ordered)
    assert 0 < count <= MAX_SEAT_ROWS and len(group) in (2, 3)
    assert current is None or 0 < current <= MAX_TIMEOUT_SEC, current
    quantile_sec = _quantile(ordered, options.quantile)
    limit = math.inf if current is None else current * AT_LIMIT_RATIO
    row: dict[str, Any] = {
        "scope": "seat" if len(group) == 3 else "suite", "task": group[0], "mode": group[1],
        "samples": count, "passed": sum(sample.passed for sample in samples),
        "min_sec": ordered[0], "p50_sec": _quantile(ordered, 0.5), "quantile_sec": quantile_sec,
        "max_sec": ordered[-1], "current_timeout_sec": current,
        "at_limit": sum(value >= limit for value in ordered), "censored": False,
        "recommended_timeout_sec": None, "verdict": "insufficient", "delta_sec": None,
        "saved_per_timeout_sec": 0.0, "observed_saved_sec": 0.0, "clipped_runs": 0,
        "clipped_passed": 0,
    }
    if len(group) == 3:
        row["seat"] = group[2]
    if count >= options.min_samples:
        row.update(_advice(samples, quantile_sec, current, options))
    return row


def _summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    counts = dict.fromkeys(VERDICTS, 0)
    for row in rows:
        counts[row["verdict"]] += 1
    return {
        "groups": len(rows), "evaluated": counts["tight"] + counts["loose"] + counts["ok"], **counts,
        "saved_per_timeout_sec": math.fsum(row["saved_per_timeout_sec"] for row in rows),
        "observed_saved_sec": math.fsum(row["observed_saved_sec"] for row in rows),
    }


def _findings(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    keys = ("scope", "task", "mode", "seat", "verdict", "censored", "current_timeout_sec", "recommended_timeout_sec", "delta_sec")
    flagged = [row for row in rows if row["verdict"] in FLAGGED]
    flagged.sort(key=lambda row: (FLAGGED.index(row["verdict"]), row["scope"] == "seat", row["task"], row["mode"], row.get("seat", "")))
    return [{key: row[key] for key in keys if key in row} for row in flagged]


def _suite_timeouts(options: Options, suite_timeouts: Mapping[str, float] | None) -> Mapping[str, float]:
    if options.suite_timeout is not None:
        return {}
    if suite_timeouts is not None:
        return suite_timeouts
    return {content.name: content.agent_timeout_sec for content in builder.all_contents()}


def advise(db_path: Path, options: Options | None = None, suite_timeouts: Mapping[str, float] | None = None) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    options = Options() if options is None else options
    _validate(options)
    timeouts = _suite_timeouts(options, suite_timeouts)
    params = {"task": options.task, "mode": options.mode, "passed_only": int(options.passed_only)}
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        suites, skipped_suite = _load(conn, _SUITE_SQL, params, MAX_RUNS)
        seats, skipped_seat = _load(conn, _SEAT_SQL, params, MAX_SEAT_ROWS)
        unmeasured, = conn.execute(_UNMEASURED_SQL, params).fetchone()
    suite_rows = [
        _row(group, samples, timeouts.get(group[0], options.suite_timeout), options)
        for group, samples in sorted(suites.items())
    ]
    seat_rows = [_row(group, samples, options.seat_timeout, options) for group, samples in sorted(seats.items())]
    summary = {"suite": _summary(suite_rows), "seat": _summary(seat_rows)}
    findings = _findings([*suite_rows, *seat_rows])
    evaluated = summary["suite"]["evaluated"] + summary["seat"]["evaluated"]
    assert len(findings) <= evaluated <= len(suite_rows) + len(seat_rows)
    return {
        "schema": SCHEMA,
        "ok": evaluated > 0 and not findings and skipped_suite + skipped_seat == 0,
        "params": options._asdict(), "measures": MEASURES,
        "run_count": sum(map(len, suites.values())), "unmeasured_runs": unmeasured,
        "skipped_rows": {"suite": skipped_suite, "seat": skipped_seat},
        "suites": suite_rows, "seats": seat_rows, "findings": findings, "summary": summary,
    }


def format_text(report: Mapping[str, Any]) -> str:
    skipped = report["skipped_rows"]
    lines = [
        f"schema={report['schema']} ok={report['ok']} run_count={report['run_count']} "
        f"unmeasured_runs={report['unmeasured_runs']} skipped_suite_rows={skipped['suite']} "
        f"skipped_seat_rows={skipped['seat']} findings={len(report['findings'])}"
    ]
    for row in (*report["suites"], *report["seats"]):
        seat = f" seat={row['seat']}" if "seat" in row else ""
        values = " ".join(f"{key}={row[key]}" for key in _TEXT_KEYS)
        lines.append(f"{row['scope']} task={row['task']} mode={row['mode']}{seat} {values}")
    for scope in ("suite", "seat"):
        values = " ".join(f"{key}={value}" for key, value in report["summary"][scope].items())
        lines.append(f"summary scope={scope} measure={report['measures'][scope]} {values}")
    return "\n".join(lines)


def _finite(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number") from exc
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be a finite number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.timeout_advisor", description="Recommend suite and seat timeouts from observed duration quantiles.")
    parser.add_argument("--db", required=True, type=Path, help="warehouse database from store ingest")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--quantile", type=_finite, default=DEFAULT_QUANTILE)
    parser.add_argument("--headroom", type=_finite, default=DEFAULT_HEADROOM, help="multiplier applied to the duration quantile")
    parser.add_argument("--loose-ratio", type=_finite, default=DEFAULT_LOOSE_RATIO, help="flag a timeout above this multiple of the recommendation")
    parser.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES)
    parser.add_argument("--round-to", type=_finite, default=DEFAULT_ROUND_TO, help="round recommendations up to this many seconds")
    parser.add_argument("--seat-timeout", type=_finite, default=DEFAULT_SEAT_TIMEOUT, help="current timeout of 1 seat in seconds")
    parser.add_argument("--suite-timeout", type=_finite, help="current suite timeout in seconds; default is the registered agent timeout")
    parser.add_argument("--passed-only", action="store_true", help="use durations of passed runs only")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a tight or loose timeout, a skipped row, or no evaluated group")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _options(args: argparse.Namespace) -> Options:
    return Options(
        quantile=args.quantile, headroom=args.headroom, loose_ratio=args.loose_ratio,
        min_samples=args.min_samples, round_to=args.round_to, seat_timeout=args.seat_timeout,
        suite_timeout=args.suite_timeout, passed_only=args.passed_only, task=args.task,
        mode=args.mode,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = advise(args.db, _options(args))
        text = canon(report) if args.json else format_text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return int(args.strict and not report["ok"])


DST_TIMEOUTS = {"steady": 600.0, "slack": 1800.0, "pinned": 300.0, "creep": 300.0, "thin": 600.0}
_DST_KEYS = (
    "samples", "passed", "quantile_sec", "current_timeout_sec", "at_limit", "censored",
    "recommended_timeout_sec", "verdict", "delta_sec", "saved_per_timeout_sec",
    "observed_saved_sec", "clipped_runs", "clipped_passed",
)


def _dst_walls() -> dict[tuple[str, str], list[tuple[int | None, int | None]]]:
    return {
        ("steady", "team"): [*((300 + 10 * index, 1) for index in range(20)), (None, 1)],
        ("slack", "team"): [*((100 + 5 * index, 1) for index in range(19)), (1800, 0)],
        ("pinned", "team"): [*((150 + index, 1) for index in range(16)), *([(300, None)] * 4)],
        ("creep", "solo"): [(200 + 5 * index, index % 2) for index in range(20)],
        ("thin", "team"): [(100, 1)] * 3,
        ("orphan", "team"): [(50, 1)] * 10,
    }


def _seed_dst(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    runs: list[tuple[Any, ...]] = []
    seats: list[tuple[Any, ...]] = []
    events: list[tuple[Any, ...]] = []
    for (task, mode), rows in _dst_walls().items():
        for index, (wall, reward) in enumerate(rows):
            key = f"{rng.getrandbits(32):08x}-{task}-{index:02d}"
            runs.append((key, task, mode, reward, wall))
            if wall is None or task not in ("steady", "slack"):
                continue
            tops = {"a": wall // 2, "b": wall * 9 // 10} if task == "steady" else {"a": wall}
            seats.extend((key, seat) for seat in tops)
            marks = [("hub", 9999.0)]
            for seat, top in tops.items():
                marks.extend((seat, value) for value in (0.0, top / 2, float(top)))
            rng.shuffle(marks)
            events.extend((key, seq, seat, offset) for seq, (seat, offset) in enumerate(marks))
    for table in (runs, seats, events):
        rng.shuffle(table)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany(
            "INSERT INTO runs(run_key,task,mode,reward,wall_seconds) VALUES (?,?,?,?,?)", runs
        )
        conn.executemany("INSERT INTO seats(run_key,seat) VALUES (?,?)", seats)
        conn.executemany("INSERT INTO events(run_key,seq,seat,offset_sec) VALUES (?,?,?,?)", events)


def _pick(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(row[key] for key in _DST_KEYS)


def _dst_metrics(report: Mapping[str, Any]) -> None:
    suites = {row["task"]: row for row in report["suites"]}
    seats = {(row["task"], row["seat"]): row for row in report["seats"]}
    expected_suites = {
        "steady": (20, 20, 480.0, 600.0, 0, False, 600.0, "ok", 0.0, 0.0, 0.0, 0, 0),
        "slack": (20, 19, 190.0, 1800.0, 1, False, 240.0, "loose", -1560.0, 1560.0, 1560.0, 1, 0),
        "pinned": (20, 16, 300.0, 300.0, 4, True, 390.0, "tight", 90.0, 0.0, 0.0, 0, 0),
        "creep": (20, 10, 290.0, 300.0, 1, False, 390.0, "tight", 90.0, 0.0, 0.0, 0, 0),
        "thin": (3, 3, 100.0, 600.0, 0, False, None, "insufficient", None, 0.0, 0.0, 0, 0),
        "orphan": (10, 10, 50.0, None, 0, False, 90.0, "unconfigured", None, 0.0, 0.0, 0, 0),
    }
    expected_seats = {
        ("steady", "a"): (20, 20, 240.0, 540.0, 0, False, 300.0, "loose", -240.0, 240.0, 0.0, 0, 0),
        ("steady", "b"): (20, 20, 432.0, 540.0, 0, False, 540.0, "ok", 0.0, 0.0, 0.0, 0, 0),
        ("slack", "a"): (20, 19, 190.0, 540.0, 1, False, 240.0, "loose", -300.0, 300.0, 1560.0, 1, 0),
    }
    assert {task: _pick(row) for task, row in suites.items()} == expected_suites
    assert {key: _pick(row) for key, row in seats.items()} == expected_seats
    assert suites["steady"]["min_sec"] == 300.0 and suites["steady"]["p50_sec"] == 390.0
    assert suites["steady"]["max_sec"] == 490.0 and "seat" not in suites["steady"]
    assert report["run_count"] == 93 and report["unmeasured_runs"] == 1 and not report["ok"]
    assert report["skipped_rows"] == {"suite": 0, "seat": 0}
    assert report["summary"]["suite"] == {
        "groups": 6, "evaluated": 4, "tight": 2, "loose": 1, "ok": 1, "insufficient": 1,
        "unconfigured": 1, "saved_per_timeout_sec": 1560.0, "observed_saved_sec": 1560.0,
    }
    assert report["summary"]["seat"] == {
        "groups": 3, "evaluated": 3, "tight": 0, "loose": 2, "ok": 1, "insufficient": 0,
        "unconfigured": 0, "saved_per_timeout_sec": 540.0, "observed_saved_sec": 1560.0,
    }
    order = [(row["verdict"], row["scope"], row["task"]) for row in report["findings"]]
    assert order == [
        ("tight", "suite", "creep"), ("tight", "suite", "pinned"), ("loose", "suite", "slack"),
        ("loose", "seat", "slack"), ("loose", "seat", "steady"),
    ]
    assert report["findings"][1]["censored"] and report["findings"][4]["seat"] == "a"


def _dst_options(db: Path) -> None:
    def run(**changes: Any) -> dict[str, Any]:
        return advise(db, Options(**changes), DST_TIMEOUTS)

    clean = run(task="steady", loose_ratio=2.0)
    assert clean["ok"] and not clean["findings"] and clean["summary"]["seat"]["ok"] == 2
    passed = run(task="pinned", passed_only=True)
    assert passed["ok"] and passed["run_count"] == 16 and passed["unmeasured_runs"] == 0
    assert _pick(passed["suites"][0])[:8] == (16, 16, 165.0, 300.0, 0, False, 210.0, "ok")
    assert run(task="steady", passed_only=True)["unmeasured_runs"] == 1
    fitted = run(task="orphan", suite_timeout=120.0)
    assert fitted["ok"] and fitted["suites"][0]["verdict"] == "ok"
    short = run(task="orphan", suite_timeout=60.0)["suites"][0]
    assert (short["verdict"], short["censored"], short["delta_sec"]) == ("tight", False, 30.0)
    worst = run(task="slack", quantile=1.0)
    for row in (*worst["suites"], *worst["seats"]):
        assert (row["verdict"], row["censored"], row["recommended_timeout_sec"]) == ("tight", True, 2250.0)
    thin = run(task="thin", min_samples=3)["suites"][0]
    assert (thin["verdict"], thin["recommended_timeout_sec"], thin["saved_per_timeout_sec"]) == ("loose", 150.0, 450.0)
    exact = run(task="creep", round_to=1.0)["suites"][0]
    assert exact["recommended_timeout_sec"] == 363.0 and exact["verdict"] == "tight"
    absent = run(mode="absent")
    assert absent["run_count"] == 0 and not absent["ok"] and not absent["findings"]
    assert absent["suites"] == absent["seats"] == []
    injected = run(task="' OR 1=1")
    assert injected["run_count"] == 0 and not injected["ok"]
    for changes in (
        {"quantile": 0.0}, {"quantile": 1.5}, {"quantile": math.nan}, {"headroom": 0.9},
        {"loose_ratio": 0.5}, {"min_samples": 0}, {"min_samples": 2.0}, {"round_to": 0.0},
        {"seat_timeout": 0.0}, {"seat_timeout": math.inf}, {"suite_timeout": 1e9}, {"task": " "},
        {"mode": ""},
    ):
        try:
            run(**changes)
        except ValueError:
            continue
        raise AssertionError(f"invalid options accepted: {changes}")


def _dst_faults(db: Path, root: Path) -> Path:
    bad = root / "skewed.db"
    bad.write_bytes(db.read_bytes())
    with closing(sqlite3.connect(bad)) as conn, conn:
        keys = [key for key, in conn.execute(
            "SELECT run_key FROM runs WHERE task='steady' AND wall_seconds IS NOT NULL "
            "ORDER BY wall_seconds LIMIT 3"
        )]
        assert len(keys) == 3
        for key, value in zip(keys, (-1, "slow", math.inf), strict=True):
            conn.execute("UPDATE runs SET wall_seconds=? WHERE run_key=?", (value, key))
        changed = conn.execute(
            "UPDATE events SET offset_sec=-5 WHERE run_key=? AND seat='a' AND offset_sec=0", (keys[0],)
        ).rowcount
        assert changed == 1
    report = advise(bad, Options(task="steady", loose_ratio=2.0), DST_TIMEOUTS)
    assert report["skipped_rows"] == {"suite": 3, "seat": 1} and report["run_count"] == 17
    assert _pick(report["suites"][0])[:8] == (17, 17, 490.0, 600.0, 0, False, 630.0, "tight")
    assert [row["samples"] for row in report["seats"]] == [19, 20]
    masked = advise(bad, Options(task="steady", loose_ratio=2.0, suite_timeout=700.0))
    assert not masked["findings"] and masked["summary"]["suite"]["ok"] == 1 and not masked["ok"]
    params = {"task": None, "mode": None, "passed_only": 0}
    with closing(store._readonly(db)) as conn:
        assert sum(map(len, _load(conn, _SUITE_SQL, params, 93)[0].values())) == 93
        for sql, bound in ((_SUITE_SQL, 92), (_SEAT_SQL, 59)):
            try:
                _load(conn, sql, params, bound)
            except ValueError as exc:
                assert f"exceeds {bound} duration rows" in str(exc)
            else:
                raise AssertionError("row bound not enforced")
    return bad


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(db: Path, bad: Path, root: Path) -> None:
    prefix = ("--db", str(db))
    original = db.read_bytes()
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--quantile", "--db"))
    for strict, expected in ((False, 0), (True, 1)):
        argv = (*prefix, "--json", *(("--strict",) if strict else ()))
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == expected and errors == "" and output == canon(advise(db)) + "\n"
    code, output, errors = _capture(lambda: main(prefix))
    assert code == 0 and errors == "" and output == format_text(advise(db)) + "\n"
    assert "seat task=slack mode=team seat=a" in output and "verdict=loose" in output
    clean = (*prefix, "--task", "steady", "--suite-timeout", "600", "--loose-ratio", "2", "--strict")
    options = Options(task="steady", suite_timeout=600.0, loose_ratio=2.0)
    target = root / "nested" / "advice.json"
    code, output, errors = _capture(lambda: main((*clean, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(advise(db, options)) + "\n"
    code, output, errors = _capture(lambda: main(("--db", str(bad), *clean[2:])))
    assert code == 1 and errors == "" and "skipped_suite_rows=3 skipped_seat_rows=1" in output
    missing, garbage, bare = root / "missing.db", root / "garbage.db", root / "bare.db"
    garbage.write_bytes(bytes(range(256)) * 16)
    bare.write_bytes(b"")
    assert not missing.exists()
    rejected: list[tuple[str, ...]] = [
        (), ("--db", str(missing)), ("--db", str(garbage)), ("--db", str(bare)),
        (*prefix, "--out", str(db)), (*prefix, "--out", str(target / "child.json")),
        (*prefix, "--min-samples", "0"), (*prefix, "--min-samples", "many"),
    ]
    for option in ("--quantile", "--headroom", "--loose-ratio", "--round-to", "--seat-timeout", "--suite-timeout"):
        rejected.extend((*prefix, option, value) for value in ("0", "-1", "nan", "inf", "soon"))
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    assert db.read_bytes() == original and not missing.exists()


def _dst_registered(root: Path) -> None:
    content = builder.all_contents()[0]
    db = root / "registered.db"
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany(
            "INSERT INTO runs(run_key,task,mode,reward,wall_seconds) VALUES (?,?,?,?,?)",
            [(f"run-{index}", content.name, "team", 1, 100.0) for index in range(6)],
        )
    row = advise(db)["suites"][0]
    assert row["current_timeout_sec"] == content.agent_timeout_sec
    assert row["recommended_timeout_sec"] == 150.0 and row["verdict"] == "loose"
    assert row["saved_per_timeout_sec"] == content.agent_timeout_sec - 150.0
    override = advise(db, Options(suite_timeout=150.0))
    assert override["ok"] and override["suites"][0]["verdict"] == "ok" and not override["seats"]
    runner = importlib.import_module(".runner", __package__)
    assert runner.DEFAULT_TIMEOUT_SEC == DEFAULT_SEAT_TIMEOUT


def _dst_empty(root: Path) -> None:
    db = root / "empty.db"
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
    empty = advise(db, suite_timeouts={})
    assert empty["run_count"] == 0 and not empty["ok"] and not empty["findings"]
    assert empty["summary"]["suite"]["groups"] == empty["summary"]["seat"]["groups"] == 0
    for strict, expected in ((False, 0), (True, 1)):
        argv = ("--db", str(db), "--suite-timeout", "600", *(("--strict",) if strict else ()))
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == expected and errors == "" and output.startswith("schema=1 ok=False run_count=0 ")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    reports = []
    for seed in range(20261207, 20261211):
        db = root / f"advisor-{seed}.db"
        _seed_dst(db, seed)
        report = advise(db, suite_timeouts=DST_TIMEOUTS)
        _dst_metrics(report)
        reports.append(canon(report))
    assert len(set(reports)) == 1
    db = root / "advisor-20261210.db"
    _dst_options(db)
    bad = _dst_faults(db, root)
    _dst_cli(db, bad, root)
    _dst_registered(root)
    _dst_empty(root)
    args = build_parser().parse_args(("--db", str(db)))
    assert _options(args) == Options() and not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())

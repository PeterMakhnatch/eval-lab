from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import statistics
import tempfile
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .rt_common import canon

MAX_RUNS = 100_000
DEFAULT_MIN_RUNS = 3
DEFAULT_PASS_DROP = 0.15
DEFAULT_DURATION_RATIO = 1.5
DEFAULT_ERROR_RISE = 0.10
_SQL = """
SELECT r.run_key, r.task, r.mode, r.reward, r.tool_calls,
       CASE WHEN s.calls = r.tool_calls THEN s.errors END,
       r.chain_ok, e.start_ts, e.end_ts, e.valid
FROM runs r
LEFT JOIN (
    SELECT run_key, MIN(ts) AS start_ts, MAX(ts) AS end_ts,
           MIN(CASE WHEN typeof(ts) IN ('integer','real') THEN 1 ELSE 0 END) AS valid
    FROM events GROUP BY run_key
) e USING(run_key)
LEFT JOIN (
    SELECT run_key, SUM(tool_calls) AS calls,
           CASE WHEN COUNT(error_calls) = COUNT(*) THEN SUM(error_calls) END AS errors
    FROM seats GROUP BY run_key
) s USING(run_key)
ORDER BY r.run_key LIMIT ?
"""


class Run(NamedTuple):
    key: str
    task: str
    mode: str
    reward: float | None
    calls: int
    errors: int | None
    start: float
    end: float


class Limits(NamedTuple):
    min_runs: int = DEFAULT_MIN_RUNS
    pass_drop: float = DEFAULT_PASS_DROP
    duration_ratio: float = DEFAULT_DURATION_RATIO
    error_rise: float = DEFAULT_ERROR_RISE


DEFAULT_LIMITS = Limits()


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _validate(limits: Limits, task: str | None, mode: str | None) -> None:
    if type(limits.min_runs) is not int or not 1 <= limits.min_runs <= MAX_RUNS:
        raise ValueError(f"min-runs must be between 1 and {MAX_RUNS}")
    for name, value in (("pass-drop", limits.pass_drop), ("error-rise", limits.error_rise)):
        if not _number(value) or not 0 < value <= 1:
            raise ValueError(f"{name} must be in (0, 1]")
    if not _number(limits.duration_ratio) or limits.duration_ratio <= 1:
        raise ValueError("duration-ratio must be finite and greater than 1")
    if task == "" or mode == "":
        raise ValueError("task and mode filters must not be empty")


def _timing_reason(chain: Any, start: Any, end: Any, valid: Any) -> str | None:
    if valid is None:
        return "missing_events"
    if chain != 1:
        return "invalid_chain"
    if valid != 1 or not _number(start) or not _number(end) or start >= end:
        return "invalid_interval"
    if not math.isfinite(end - start):
        return "invalid_interval"
    return None


def _load_rows(db: Path) -> tuple[list[Run], list[dict[str, str]]]:
    runs: list[Run] = []
    excluded: list[dict[str, str]] = []
    with closing(store._readonly(db)) as conn:
        for index, raw in enumerate(conn.execute(_SQL, (MAX_RUNS + 1,))):
            if index >= MAX_RUNS:
                raise ValueError(f"store exceeds {MAX_RUNS} runs")
            key, task, mode, reward, calls, errors, chain, start, end, valid = raw
            if not all(isinstance(name, str) and name for name in (key, task, mode)):
                raise ValueError(f"invalid run identity: {key!r}")
            reason = _timing_reason(chain, start, end, valid)
            if reason is not None:
                excluded.append({"run_key": key, "task": task, "mode": mode, "reason": reason})
                continue
            if reward is not None and not _number(reward):
                raise ValueError(f"invalid reward for {key}")
            if type(calls) is not int or calls < 0:
                raise ValueError(f"invalid tool calls for {key}")
            if errors is not None and (type(errors) is not int or not 0 <= errors <= calls):
                raise ValueError(f"invalid error calls for {key}")
            runs.append(Run(key, task, mode, reward, calls, errors, float(start), float(end)))
    assert len(runs) + len(excluded) <= MAX_RUNS
    return runs, excluded


def _concurrency(runs: Sequence[Run]) -> dict[str, int]:
    assert len(runs) <= MAX_RUNS
    starts = sorted(run.start for run in runs)
    ends = sorted(run.end for run in runs)
    load = {}
    for run in runs:
        assert run.start < run.end and run.key not in load
        active = bisect_right(starts, run.start) - bisect_right(ends, run.start)
        assert 1 <= active <= len(runs)
        load[run.key] = active
    return load


def _ratio(numerator: int, denominator: int) -> float | None:
    assert 0 <= numerator <= denominator
    return numerator / denominator if denominator else None


def _bucket(level: int, runs: Sequence[Run]) -> dict[str, Any]:
    assert 0 < len(runs) <= MAX_RUNS and level >= 1
    measured = sum(run.reward is not None for run in runs)
    passed = sum(run.reward == 1 for run in runs)
    error_samples = [run for run in runs if run.errors is not None and run.calls > 0]
    calls = sum(run.calls for run in error_samples)
    errors = sum(run.errors or 0 for run in error_samples)
    return {
        "concurrency": level, "runs": len(runs), "measured_runs": measured,
        "passed": passed, "pass_rate": _ratio(passed, measured),
        "mean_duration_seconds": statistics.fmean(run.end - run.start for run in runs),
        "error_sample_runs": len(error_samples), "tool_calls": calls,
        "error_calls": errors, "error_rate": _ratio(errors, calls),
    }


def _buckets(runs: Sequence[Run], load: Mapping[str, int]) -> list[dict[str, Any]]:
    groups: dict[int, list[Run]] = {}
    for run in runs:
        groups.setdefault(load[run.key], []).append(run)
    result = [_bucket(level, groups[level]) for level in sorted(groups)]
    assert sum(bucket["runs"] for bucket in result) == len(runs)
    return result


def _compare(low: Mapping[str, Any], high: Mapping[str, Any], limits: Limits) -> list[str]:
    metrics = []
    if (min(low["measured_runs"], high["measured_runs"]) >= limits.min_runs
            and low["pass_rate"] - high["pass_rate"] >= limits.pass_drop):
        metrics.append("pass_rate")
    if high["mean_duration_seconds"] / low["mean_duration_seconds"] >= limits.duration_ratio:
        metrics.append("mean_duration_seconds")
    if (min(low["error_sample_runs"], high["error_sample_runs"]) >= limits.min_runs
            and low["error_rate"] is not None and high["error_rate"] is not None
            and high["error_rate"] - low["error_rate"] >= limits.error_rise):
        metrics.append("error_rate")
    return metrics


def _findings(buckets: Sequence[dict[str, Any]], limits: Limits) -> list[dict[str, Any]]:
    eligible = [bucket for bucket in buckets if bucket["runs"] >= limits.min_runs]
    if len(eligible) < 2:
        return []
    low = eligible[0]
    findings = []
    for high in eligible[1:]:
        metrics = _compare(low, high, limits)
        if metrics:
            findings.append({"baseline_concurrency": low["concurrency"],
                             "concurrency": high["concurrency"], "metrics": metrics})
    return findings


def _suites(runs: Sequence[Run], load: Mapping[str, int], limits: Limits) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[Run]] = {}
    for run in runs:
        groups.setdefault((run.task, run.mode), []).append(run)
    suites = []
    for (task, mode), members in sorted(groups.items()):
        buckets = _buckets(members, load)
        findings = _findings(buckets, limits)
        suites.append({"task": task, "mode": mode, "buckets": buckets, "findings": findings,
                       "degraded": bool(findings)})
    return suites


def analyze_load(
    db: Path, task: str | None = None, mode: str | None = None, limits: Limits = DEFAULT_LIMITS,
) -> dict[str, Any]:
    assert isinstance(db, Path)
    _validate(limits, task, mode)
    runs, excluded = _load_rows(db)
    load = _concurrency(runs)
    selected = [run for run in runs if (task is None or task == run.task)
                and (mode is None or mode == run.mode)]
    selected_excluded = sum((task is None or task == row["task"]) and
                            (mode is None or mode == row["mode"]) for row in excluded)
    suites = _suites(selected, load, limits)
    degraded = sum(suite["degraded"] for suite in suites)
    return {
        "schema": 1, "filters": {"task": task, "mode": mode}, "limits": limits._asdict(),
        "concurrency_basis": "recorded event intervals [start, end), including the starting run",
        "store_run_count": len(runs) + len(excluded), "timed_run_count": len(runs),
        "selected_run_count": len(selected) + selected_excluded,
        "selected_timed_runs": len(selected), "excluded_runs": excluded,
        "complete_timing": not excluded, "buckets": _buckets(selected, load),
        "suites": suites, "degraded_suite_count": degraded,
        "run_load": {run.key: load[run.key] for run in selected},
        "ok": bool(selected) and not excluded and not degraded,
    }


def _format_bucket(bucket: Mapping[str, Any]) -> str:
    return (f"  concurrency={bucket['concurrency']} runs={bucket['runs']} "
            f"measured={bucket['measured_runs']} pass_rate={bucket['pass_rate']} "
            f"mean_duration_seconds={bucket['mean_duration_seconds']:.3f} "
            f"tool_calls={bucket['tool_calls']} error_rate={bucket['error_rate']}")


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites load effect", report["concurrency_basis"],
             f"timed={report['timed_run_count']}/{report['store_run_count']} "
             f"selected={report['selected_timed_runs']}/{report['selected_run_count']} "
             f"degraded_suites={report['degraded_suite_count']} ok={report['ok']}",
             "Overall:"]
    lines.extend(_format_bucket(bucket) for bucket in report["buckets"])
    for suite in report["suites"]:
        lines.append(f"{suite['task']} / {suite['mode']}: degraded={suite['degraded']}")
        lines.extend(_format_bucket(bucket) for bucket in suite["buckets"])
        for finding in suite["findings"]:
            lines.append(f"  degradation {finding['baseline_concurrency']} -> {finding['concurrency']}: "
                         + ", ".join(finding["metrics"]))
    for row in report["excluded_runs"]:
        lines.append(f"Excluded {row['run_key']}: {row['reason']}")
    lines.append("Error rate is error calls / tool calls; pass rate excludes missing rewards.")
    limits = report["limits"]
    lines.append(f"Compare each higher bucket with the lowest bucket having {limits['min_runs']} runs: "
                 f"pass drop >= {limits['pass_drop']}, duration ratio >= {limits['duration_ratio']}, "
                 f"error rise >= {limits['error_rise']}.")
    lines.append("Metrics without enough samples are not compared.")
    lines.append("Missing intervals make observed concurrency a lower bound; findings are associations, not causal tests.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.load_effect",
                                     description="Compare suite outcomes by recorded concurrency at run start.")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--task", help="filter outcomes by task, not the load calculation")
    parser.add_argument("--mode", help="filter outcomes by mode, not the load calculation")
    parser.add_argument("--min-runs", type=int, default=DEFAULT_MIN_RUNS)
    parser.add_argument("--pass-drop", type=float, default=DEFAULT_PASS_DROP, help="absolute drop in pass rate")
    parser.add_argument("--duration-ratio", type=float, default=DEFAULT_DURATION_RATIO)
    parser.add_argument("--error-rise", type=float, default=DEFAULT_ERROR_RISE, help="absolute rise in tool error rate")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 on degradation, missing timing or no selected runs")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        limits = Limits(args.min_runs, args.pass_drop, args.duration_ratio, args.error_rise)
        report = analyze_load(args.db, args.task, args.mode, limits)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is None:
            print(text, end="")
        else:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the store")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _insert(conn: sqlite3.Connection, run: Run, ingested: float) -> None:
    conn.execute("INSERT INTO runs(run_key,task,mode,reward,tool_calls,chain_ok,wall_seconds,ingested_at) "
                 "VALUES (?,?,?,?,?,1,?,?)", (*run[:5], run.end - run.start, ingested))
    conn.execute("INSERT INTO seats(run_key,seat,tool_calls,error_calls) VALUES (?,?,?,?)",
                 (run.key, "a", run.calls, run.errors))
    conn.executemany("INSERT INTO events(run_key,seq,ts) VALUES (?,?,?)",
                     ((run.key, 1, run.start), (run.key, 2, run.end)))


def _dst_seed(db: Path) -> None:
    rng = random.Random(20261207)
    runs = []
    for index in range(3):
        start = 100.0 + index * 40
        runs.extend((Run(f"low{index}", "api", "team", 1, 10, 0, start, start + 4),
                     Run(f"high{index}", "api", "team", 0, 10, 5, start + 4, start + 16),
                     Run(f"other{index}", "queue", "solo", 1, 0, 0, start + 4, start + 8)))
    rng.shuffle(runs)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for run in runs:
            _insert(conn, run, rng.uniform(1000, 2000))


def _dst_metrics(db: Path) -> None:
    report = analyze_load(db)
    assert report["store_run_count"] == report["timed_run_count"] == 9
    assert report["complete_timing"] and not report["ok"] and report["degraded_suite_count"] == 1
    api, queue = report["suites"]
    low, high = api["buckets"]
    assert (low["concurrency"], low["runs"], low["pass_rate"], low["mean_duration_seconds"], low["error_rate"]) == (1, 3, 1, 4, 0)
    assert (high["concurrency"], high["runs"], high["pass_rate"], high["mean_duration_seconds"], high["error_rate"]) == (2, 3, 0, 12, 0.5)
    assert api["findings"] == [{"baseline_concurrency": 1, "concurrency": 2,
                                "metrics": ["pass_rate", "mean_duration_seconds", "error_rate"]}]
    assert not queue["degraded"] and queue["buckets"][0]["error_rate"] is None
    selected = analyze_load(db, task="api", mode="team")
    assert selected["selected_run_count"] == 6 and selected["suites"] == [api]
    assert selected["run_load"] == {f"{prefix}{i}": level for prefix, level in (("low", 1), ("high", 2)) for i in range(3)}
    assert analyze_load(db, task="api", limits=Limits(min_runs=4))["ok"]
    assert canon(report) == canon(analyze_load(db))


def _dst_concurrency() -> None:
    rng = random.Random(17)
    for size in (1, 8, 64):
        runs = []
        for index in range(size):
            start = float(rng.randrange(20))
            runs.append(Run(str(index), "t", "m", None, 0, None, start, start + rng.randrange(1, 10)))
        expected = {run.key: sum(other.start <= run.start < other.end for other in runs) for run in runs}
        assert _concurrency(runs) == expected
        rng.shuffle(runs)
        assert _concurrency(runs) == expected


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(db: Path, root: Path) -> None:
    args = ("--db", str(db))
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--strict" in output and not errors
    code, output, errors = _capture(args)
    assert code == 0 and "degradation 1 -> 2" in output and not errors
    code, output, errors = _capture((*args, "--json", "--strict"))
    assert code == 1 and not errors and output == canon(analyze_load(db)) + "\n"
    assert not json.loads(output)["ok"]
    target = root / "reports" / "load.json"
    code, output, errors = _capture((*args, "--json", "--task", "queue", "--strict", "--out", str(target)))
    assert code == 0 and not output and not errors
    assert target.read_text(encoding="utf-8") == canon(analyze_load(db, task="queue")) + "\n"
    original = db.read_bytes()
    for extra in (("--min-runs", "0"), ("--pass-drop", "nan"), ("--error-rise", "-1"),
                  ("--duration-ratio", "1"), ("--out", str(db)), ("--task", "")):
        code, output, errors = _capture((*args, *extra))
        assert code == 2 and not output and "error:" in errors and "Traceback" not in errors
    missing = root / "missing.db"
    code, output, errors = _capture(("--db", str(missing)))
    assert code == 2 and not output and "error:" in errors and not missing.exists()
    assert db.read_bytes() == original


def _dst_faults(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM events WHERE run_key='other0'")
        conn.execute("UPDATE events SET ts=100 WHERE run_key='low0'")
        conn.execute("UPDATE runs SET reward=NULL WHERE run_key='high1'")
        conn.execute("UPDATE seats SET error_calls=NULL WHERE run_key='high1'")
        conn.execute("INSERT INTO seats(run_key,seat,tool_calls,error_calls) VALUES ('high1','b',0,0)")
    report = analyze_load(db, task="api")
    assert [(row["run_key"], row["reason"]) for row in report["excluded_runs"]] == [
        ("low0", "invalid_interval"), ("other0", "missing_events")]
    assert not report["complete_timing"] and not report["ok"]
    assert report["run_load"]["high0"] == 1 and report["selected_timed_runs"] == 5
    high = report["suites"][0]["buckets"][1]
    assert high["runs"] == 2 and high["measured_runs"] == high["error_sample_runs"] == 1
    assert high["pass_rate"] == 0 and high["error_rate"] == 0.5
    code, _, _ = _capture(("--db", str(db), "--task", "queue", "--strict"))
    assert code == 1
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE seats SET error_calls=11 WHERE run_key='high2'")
    code, output, errors = _capture(("--db", str(db), "--json"))
    assert code == 2 and not output and "invalid error calls" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="load-effect-", dir=root) as raw:
        work = Path(raw)
        db = work / "store.db"
        _dst_seed(db)
        _dst_metrics(db)
        _dst_concurrency()
        _dst_cli(db, work)
        _dst_faults(db)
        empty = work / "empty.db"
        with closing(sqlite3.connect(empty)) as conn, conn:
            store._init_db(conn)
        report = analyze_load(empty)
        assert report["store_run_count"] == 0 and not report["ok"] and not report["buckets"]
        assert _capture(("--db", str(empty), "--strict"))[0] == 1


if __name__ == "__main__":
    raise SystemExit(main())

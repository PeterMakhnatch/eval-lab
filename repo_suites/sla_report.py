from __future__ import annotations

import argparse
import math
import random
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .rt_common import canon

MAX_SLA_RUNS = 100_000
MAX_SLA_RUN_MODELS = 1_000_000
DEFAULT_MAX_WALL = 600.0
DEFAULT_MAX_TOKENS = 200_000
DEFAULT_MIN_PASS_RATE = 0.70
DEFAULT_MIN_RUNS = 1


class Run(NamedTuple):
    task: str
    mode: str
    passed: bool
    wall: float | None
    tokens: int


class Limits(NamedTuple):
    max_wall: float
    max_tokens: int
    min_pass_rate: float


_SELECTED_RUNS = """
    SELECT run_key, COALESCE(task,'unknown') AS task, COALESCE(mode,'unknown') AS mode,
           reward=1 AS passed, wall_seconds, COALESCE(tokens_in,0)+COALESCE(tokens_out,0)
    FROM runs
    WHERE reward IS NOT NULL
      AND (:task IS NULL OR COALESCE(task,'unknown')=:task)
      AND (:mode IS NULL OR COALESCE(mode,'unknown')=:mode)
      AND (:model IS NULL OR EXISTS (
          SELECT 1 FROM seats WHERE seats.run_key=runs.run_key
          AND COALESCE(model,'unknown')=:model
      ))
    ORDER BY run_key LIMIT :run_limit
"""


def _load_runs(conn: sqlite3.Connection, params: Mapping[str, Any]) -> dict[str, Run]:
    runs: dict[str, Run] = {}
    for key, task, mode, passed, wall, tokens in conn.execute(_SELECTED_RUNS, params):
        if len(runs) >= MAX_SLA_RUNS:
            raise ValueError(f"SLA report exceeds {MAX_SLA_RUNS} runs; restrict --task, --mode or --model")
        assert all(isinstance(name, str) for name in (key, task, mode))
        assert key not in runs and passed in (0, 1)
        assert wall is None or (type(wall) in (int, float) and math.isfinite(wall) and wall >= 0)
        assert type(tokens) is int and tokens >= 0
        runs[key] = Run(task, mode, bool(passed), wall, tokens)
    return runs


def _by_model(
    conn: sqlite3.Connection, params: Mapping[str, Any], runs: Mapping[str, Run],
) -> dict[str, list[Run]]:
    models: dict[str, list[Run]] = {}
    sql = f"""
        WITH selected AS ({_SELECTED_RUNS})
        SELECT DISTINCT selected.run_key, COALESCE(seats.model,'unknown')
        FROM selected JOIN seats USING(run_key)
        WHERE :model IS NULL OR COALESCE(seats.model,'unknown')=:model
        LIMIT :model_limit
    """
    for index, (key, model) in enumerate(conn.execute(sql, params)):
        if index >= MAX_SLA_RUN_MODELS:
            raise ValueError(f"SLA report exceeds {MAX_SLA_RUN_MODELS} run-model pairs; restrict filters")
        assert key in runs and isinstance(model, str)
        models.setdefault(model, []).append(runs[key])
    return models


def _p95(values: list[int] | list[float]) -> int | float | None:
    count = len(values)
    assert 0 <= count <= MAX_SLA_RUNS
    if not count:
        return None
    values.sort()
    return values[(95 * count + 99) // 100 - 1]


def _group_stats(
    runs: Sequence[Run], group: dict[str, str], limits: Limits,
) -> dict[str, Any]:
    count = len(runs)
    assert 0 <= count <= MAX_SLA_RUNS
    passed = sum(run.passed for run in runs)
    walls = [run.wall for run in runs if run.wall is not None]
    tokens = [run.tokens for run in runs]
    assert 0 <= passed <= count and len(walls) <= count
    pass_rate = passed / count if count else 0.0
    wall_p95 = _p95(walls)
    tokens_mean = sum(tokens) / count if count else None
    tokens_p95 = _p95(tokens)
    breaches = []
    for metric, actual, limit, below in (
        ("pass_rate", pass_rate, limits.min_pass_rate, True),
        ("wall_seconds_p95", wall_p95, limits.max_wall, False),
        ("tokens_total_mean", tokens_mean, limits.max_tokens, False),
        ("tokens_total_p95", tokens_p95, limits.max_tokens, False),
    ):
        if count and actual is not None and (actual < limit if below else actual > limit):
            breaches.append({"metric": metric, "actual": actual, "limit": limit, "group": group})
    evaluated = count > 0 and len(walls) == count
    return {
        "group": group, "run_count": count, "passed": passed, "failed": count - passed,
        "pass_rate": pass_rate, "wall_sample_count": len(walls), "wall_seconds_p95": wall_p95,
        "tokens_total_mean": tokens_mean, "tokens_total_p95": tokens_p95,
        "evaluated": evaluated, "compliant": evaluated and not breaches, "breaches": breaches,
    }


def _validate(limits: Limits, min_runs: int, filters: Mapping[str, str | None]) -> None:
    if (type(limits.max_wall) not in (int, float) or not math.isfinite(limits.max_wall)
            or limits.max_wall < 0):
        raise ValueError("max_wall must be finite and nonnegative")
    if type(limits.max_tokens) is not int or limits.max_tokens < 0:
        raise ValueError("max_tokens must be a nonnegative integer")
    if (type(limits.min_pass_rate) not in (int, float) or not 0 <= limits.min_pass_rate <= 1):
        raise ValueError("min_pass_rate must be between 0 and 1")
    if type(min_runs) is not int or not 1 <= min_runs <= MAX_SLA_RUNS:
        raise ValueError(f"min_runs must be an integer between 1 and {MAX_SLA_RUNS}")
    for name, value in filters.items():
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be a non-empty string")


def analyze_sla(
    db_path: Path, max_wall: float = DEFAULT_MAX_WALL, max_tokens: int = DEFAULT_MAX_TOKENS,
    min_pass_rate: float = DEFAULT_MIN_PASS_RATE, task_filter: str | None = None,
    mode_filter: str | None = None, model_filter: str | None = None, min_runs: int = DEFAULT_MIN_RUNS,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    limits = Limits(max_wall, max_tokens, min_pass_rate)
    filters = {"task": task_filter, "mode": mode_filter, "model": model_filter}
    _validate(limits, min_runs, filters)
    params = {**filters, "run_limit": MAX_SLA_RUNS + 1, "model_limit": MAX_SLA_RUN_MODELS + 1}
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        runs = _load_runs(conn, params)
        models = _by_model(conn, params, runs) if runs else {}
    tasks: dict[str, list[Run]] = {}
    task_modes: dict[tuple[str, str], list[Run]] = {}
    for run in runs.values():
        tasks.setdefault(run.task, []).append(run)
        task_modes.setdefault((run.task, run.mode), []).append(run)
    assert len(runs) == sum(map(len, tasks.values())) == sum(map(len, task_modes.values()))
    overall = _group_stats(list(runs.values()), {"scope": "overall"}, limits)
    by_task = [
        _group_stats(group, {"scope": "task", "task": task}, limits)
        for task, group in sorted(tasks.items()) if len(group) >= min_runs
    ]
    by_task_mode = [
        _group_stats(group, {"scope": "task_mode", "task": task, "mode": mode}, limits)
        for (task, mode), group in sorted(task_modes.items()) if len(group) >= min_runs
    ]
    by_model = [
        _group_stats(group, {"scope": "model", "model": model}, limits)
        for model, group in sorted(models.items()) if len(group) >= min_runs
    ]
    groups = [overall, *by_task, *by_task_mode, *by_model]
    return {
        "max_wall": max_wall, "max_tokens": max_tokens, "min_pass_rate": min_pass_rate,
        "min_runs": min_runs, "task_filter": task_filter, "mode_filter": mode_filter,
        "model_filter": model_filter, "run_count": len(runs),
        "overall": overall, "tasks": by_task, "task_modes": by_task_mode, "models": by_model,
        "compliant": all(row["compliant"] for row in groups),
        "breaches": [breach for row in groups for breach in row["breaches"]],
    }


def _cell(value: Any) -> str:
    return escape(str(value)).replace("\\", "&#92;").replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _group_name(group: Mapping[str, str]) -> str:
    return ", ".join([group["scope"], *(f"{key}={value}" for key, value in group.items() if key != "scope")])


def format_sla_md(report: Mapping[str, Any]) -> str:
    status = "compliant" if report["compliant"] else "not compliant"
    lines = [
        "# SLA report", "", f"Status: {status} ({report['run_count']} measured runs)", "",
        f"Limits: pass rate >= {report['min_pass_rate']}, p95 wall <= {report['max_wall']} s, "
        f"mean and p95 tokens <= {report['max_tokens']}. Minimum subgroup runs: {report['min_runs']}.", "",
        "| Group | Runs | Wall samples | Pass rate | Wall p95 (s) | Mean tokens | P95 tokens | Status |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in [report["overall"], *report["tasks"], *report["task_modes"], *report["models"]]:
        state = "pass" if row["compliant"] else "fail" if row["evaluated"] else "unmeasured"
        rate = f"{row['pass_rate']:.2%}" if row["run_count"] else "n/a"
        values = [_group_name(row["group"]), row["run_count"], row["wall_sample_count"], rate,
                  row["wall_seconds_p95"], row["tokens_total_mean"], row["tokens_total_p95"], state]
        lines.append("| " + " | ".join(_cell(value) if value is not None else "n/a" for value in values) + " |")
    lines.extend(("", "## Breaches", ""))
    if not report["breaches"]:
        lines.append("No measured threshold breaches.")
    for breach in report["breaches"]:
        lines.append(f"- {_cell(_group_name(breach['group']))}: {breach['metric']} = {breach['actual']} "
                     f"(limit {breach['limit']})")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify sla-report", description="Check run-level SLAs.")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--max-wall", type=float, default=DEFAULT_MAX_WALL)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--min-pass-rate", type=float, default=DEFAULT_MIN_PASS_RATE)
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--model")
    parser.add_argument("--min-runs", type=int, default=DEFAULT_MIN_RUNS, help="minimum runs per subgroup")
    parser.add_argument("--strict", action="store_true", help="exit 1 if SLA compliance is not established")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_sla(args.db, args.max_wall, args.max_tokens, args.min_pass_rate,
                             args.task, args.mode, args.model, args.min_runs)
        text = canon(report) if args.json else format_sla_md(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return int(args.strict and not report["compliant"])


def _seed_dst(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    rows: list[tuple[str, str, str, int | None, int, int, int]] = []
    seats: list[tuple[str, str, str]] = []
    for task in ("clean", "wall", "token-tail", "token-mean", "fail"):
        for index in range(10 if task == "fail" else 20):
            key = f"{task}-{index:02d}"
            mode = "solo" if task == "clean" and index >= 10 else "team"
            reward = int(index % 10 < (7 if task == "clean" else 6 if task == "fail" else 10))
            wall = 600 if task == "clean" else 601 if task == "wall" and index >= 18 else 100
            total = 200_000 if task == "clean" else 100_000
            if task == "token-tail" and index >= 18:
                total = 210_000
            if task == "token-mean" and index == 19:
                total = 3_000_000
            tokens_in = rng.randint(0, total)
            rows.append((key, task, mode, reward, wall, tokens_in, total - tokens_in))
            if task != "clean" or index != 19:
                seats.extend(((key, "a", task), (key, "b", task)))
            if task == "clean" and index == 0:
                seats.append((key, "c", "other"))
    rows.append(("unmeasured", "clean", "team", None, 9999, 9_000_000, 0))
    seats.append(("unmeasured", "a", "clean"))
    rng.shuffle(rows)
    rng.shuffle(seats)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT OR REPLACE INTO runs(run_key,task,mode,reward,wall_seconds,tokens_in,tokens_out) "
                         "VALUES (?,?,?,?,?,?,?)", rows)
        conn.executemany("INSERT OR REPLACE INTO seats(run_key,seat,model) VALUES (?,?,?)", seats)


def _dst_metrics(report: Mapping[str, Any]) -> None:
    assert report["run_count"] == 90 and report["overall"]["passed"] == 80
    assert report["overall"]["compliant"] and not report["compliant"]
    tasks = {row["group"]["task"]: row for row in report["tasks"]}
    clean = tasks["clean"]
    assert clean["compliant"] and not clean["breaches"] and clean["run_count"] == 20
    assert clean["pass_rate"] == 0.7 and clean["wall_seconds_p95"] == 600
    assert clean["tokens_total_mean"] == clean["tokens_total_p95"] == 200_000
    expected = {
        "wall": ("wall_seconds_p95", 601.0, 600.0),
        "token-tail": ("tokens_total_p95", 210_000, 200_000),
        "token-mean": ("tokens_total_mean", 245_000.0, 200_000),
        "fail": ("pass_rate", 0.6, 0.7),
    }
    breaches = []
    for task, (metric, actual, limit) in expected.items():
        row = tasks[task]
        assert not row["compliant"]
        assert row["breaches"] == [{"metric": metric, "actual": actual, "limit": limit, "group": row["group"]}]
        for scope in ("task", "task_mode", "model"):
            group = {"scope": scope, "model" if scope == "model" else "task": task}
            if scope == "task_mode":
                group["mode"] = "team"
            breaches.append({"metric": metric, "actual": actual, "limit": limit, "group": group})
    assert sorted(map(canon, report["breaches"])) == sorted(map(canon, breaches))
    assert len(report["models"]) == 6


def _dst_filters(db: Path) -> None:
    assert analyze_sla(db, task_filter="clean")["compliant"]
    clean = analyze_sla(db, task_filter="clean", mode_filter="solo")
    assert clean["run_count"] == 10 and clean["compliant"]
    clean_model = analyze_sla(db, model_filter="clean")
    assert clean_model["run_count"] == 19 and clean_model["compliant"]
    assert clean_model["models"][0]["run_count"] == 19 and len(clean_model["models"]) == 1
    mixed = analyze_sla(db, task_filter="clean", mode_filter="team", model_filter="other")
    assert mixed["run_count"] == 1 and mixed["compliant"] and mixed["models"][0]["group"]["model"] == "other"
    wall = analyze_sla(db, task_filter="wall")
    assert wall["overall"]["breaches"] == [
        {"metric": "wall_seconds_p95", "actual": 601.0, "limit": 600.0, "group": {"scope": "overall"}},
    ]
    assert not wall["compliant"] and analyze_sla(db, max_wall=601, task_filter="wall")["compliant"]
    assert analyze_sla(db, max_wall=601, max_tokens=245_000, min_pass_rate=0.6)["compliant"]
    limited = analyze_sla(db, min_runs=21)
    assert limited["compliant"] and limited["run_count"] == 90 and not limited["breaches"]
    assert limited["tasks"] == limited["task_modes"] == limited["models"] == []
    for empty in (
        analyze_sla(db, task_filter="' OR 1=1"),
        analyze_sla(db, mode_filter="absent"),
        analyze_sla(db, model_filter="absent"),
    ):
        assert not empty["compliant"] and empty["run_count"] == 0 and not empty["breaches"]


def _dst_cli(db: Path, root: Path) -> None:
    prefix = ["--db", str(db), "--json"]
    original = db.read_bytes()
    with redirect_stdout(StringIO()) as out:
        assert main(prefix) == 0
    assert out.getvalue() == canon(analyze_sla(db)) + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(prefix + ["--strict"]) == 1
    assert out.getvalue() == canon(analyze_sla(db)) + "\n"
    target = root / "nested" / "sla.json"
    flags = ["--task", "clean", "--strict", "--out", str(target)]
    with redirect_stdout(StringIO()) as out:
        assert main(prefix + flags) == 0
    assert not out.getvalue() and target.read_text(encoding="utf-8") == canon(analyze_sla(db, task_filter="clean")) + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db)]) == 0
    assert out.getvalue() == format_sla_md(analyze_sla(db)) + "\n"
    missing = root / "missing.db"
    assert not missing.exists()
    for argv in (["--db", str(missing)], prefix + ["--max-wall", "nan"],
                 prefix + ["--max-tokens", "-1"], prefix + ["--min-pass-rate", "1.1"],
                 prefix + ["--min-runs", "0"], prefix + ["--out", str(db)]):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            try:
                main(argv)
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError("invalid CLI arguments accepted")
        assert not out.getvalue() and "error:" in err.getvalue()
    assert db.read_bytes() == original and not missing.exists()


def _dst_empty(root: Path) -> None:
    db = root / "empty.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
    empty = analyze_sla(db)
    assert empty["run_count"] == 0 and not empty["compliant"] and not empty["breaches"]
    assert empty["tasks"] == empty["task_modes"] == empty["models"] == []
    assert empty["overall"]["wall_seconds_p95"] is None and empty["overall"]["tokens_total_mean"] is None
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--strict", "--json"]) == 1
    assert out.getvalue() == canon(empty) + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--json"]) == 0
    assert out.getvalue() == canon(empty) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    baseline = None
    for seed in range(20261206, 20261210):
        db = root / f"sla-{seed}.db"
        _seed_dst(db, seed)
        report = analyze_sla(db)
        _dst_metrics(report)
        _dst_filters(db)
        if baseline is None:
            baseline = canon(report)
        assert canon(report) == baseline
    _dst_cli(db, root)
    _dst_empty(root)


if __name__ == "__main__":
    raise SystemExit(main())

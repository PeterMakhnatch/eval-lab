from __future__ import annotations

import argparse
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_FLAKY_RUNS = 100_000
MAX_FLAKY_RUN_MODELS = 1_000_000
DEFAULT_MIN_RUNS = 2

Run = tuple[str, str, bool]
Counts = dict[tuple[str, ...], tuple[int, int]]

_SELECTED_RUNS = """
    SELECT run_key, COALESCE(task,'unknown') AS task, COALESCE(mode,'unknown') AS mode,
           reward=1 AS passed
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


def _load_runs(
    conn: sqlite3.Connection, params: Mapping[str, Any],
) -> dict[str, Run]:
    runs: dict[str, Run] = {}
    for index, (key, task, mode, passed) in enumerate(conn.execute(_SELECTED_RUNS, params)):
        if index >= MAX_FLAKY_RUNS:
            raise ValueError(f"flaky analysis exceeds {MAX_FLAKY_RUNS} runs; restrict --task, --mode or --model")
        assert all(isinstance(name, str) for name in (key, task, mode))
        assert key not in runs and passed in (0, 1)
        runs[key] = (task, mode, bool(passed))
    return runs


def _count(counts: Counts, key: tuple[str, ...], passed: bool) -> None:
    total, successes = counts.get(key, (0, 0))
    assert 0 <= successes <= total < MAX_FLAKY_RUNS
    counts[key] = (total + 1, successes + int(passed))


def _model_counts(
    conn: sqlite3.Connection, params: Mapping[str, Any], runs: Mapping[str, Run],
) -> Counts:
    counts: Counts = {}
    sql = f"""
        WITH selected AS ({_SELECTED_RUNS})
        SELECT DISTINCT selected.run_key, COALESCE(seats.model,'unknown')
        FROM selected JOIN seats USING(run_key)
        WHERE :model IS NULL OR COALESCE(seats.model,'unknown')=:model
        LIMIT :model_limit
    """
    for index, (key, model) in enumerate(conn.execute(sql, params)):
        if index >= MAX_FLAKY_RUN_MODELS:
            raise ValueError(f"flaky analysis exceeds {MAX_FLAKY_RUN_MODELS} run-model pairs; restrict filters")
        assert key in runs and isinstance(model, str)
        task, _, passed = runs[key]
        _count(counts, (task, model), passed)
    return counts


def _stats(total: int, passed: int) -> dict[str, Any]:
    assert 0 <= passed <= total <= MAX_FLAKY_RUNS
    failed = total - passed
    p = passed / total if total else 0.0
    variance = passed * failed / (total * total) if total else 0.0
    assert 0.0 <= variance <= 0.25
    return {
        "run_count": total, "passed": passed, "failed": failed, "pass_rate": p,
        "variance": variance, "flaky_score": 4 * variance, "mixed_verdict": 0 < passed < total,
    }


def _rank(counts: Counts, fields: tuple[str, ...], min_runs: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {**dict(zip(fields, key, strict=True)), **_stats(total, passed)}
        for key, (total, passed) in counts.items() if total >= min_runs
    ]
    rows.sort(key=lambda row: (-row["flaky_score"], -row["run_count"], tuple(row[field] for field in fields)))
    return rows


def analyze_flaky(
    db_path: Path, task_filter: str | None = None, mode_filter: str | None = None,
    model_filter: str | None = None, min_runs: int = DEFAULT_MIN_RUNS,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(min_runs) is not int or not 1 <= min_runs <= MAX_FLAKY_RUNS:
        raise ValueError(f"min_runs must be an integer between 1 and {MAX_FLAKY_RUNS}")
    for name, value in (("task", task_filter), ("mode", mode_filter), ("model", model_filter)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be a non-empty string")
    params = {
        "task": task_filter, "mode": mode_filter, "model": model_filter,
        "run_limit": MAX_FLAKY_RUNS + 1, "model_limit": MAX_FLAKY_RUN_MODELS + 1,
    }
    tasks: Counts = {}
    groups: Counts = {}
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        runs = _load_runs(conn, params)
        models = _model_counts(conn, params, runs) if runs else {}
    for task, mode, passed in runs.values():
        _count(tasks, (task,), passed)
        _count(groups, (task, mode), passed)
    count = len(runs)
    passed_count = sum(passed for _, passed in tasks.values())
    assert count == sum(total for total, _ in tasks.values())
    assert count == sum(total for total, _ in groups.values())
    assert passed_count == sum(passed for _, passed in groups.values())
    report = {
        "task_filter": task_filter, "mode_filter": mode_filter, "model_filter": model_filter,
        "min_runs": min_runs, **_stats(count, passed_count),
    }
    for name, counts, fields in (
        ("task_modes", groups, ("task", "mode")), ("tasks", tasks, ("task",)),
        ("task_models", models, ("task", "model")),
    ):
        ranked = _rank(counts, fields, min_runs)
        report[name] = ranked
        report[f"mixed_{name}_count"] = sum(row["mixed_verdict"] for row in ranked)
    return report


def _cell(value: Any) -> str:
    return escape(str(value)).replace("\\", "&#92;").replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _table(title: str, rows: Sequence[Mapping[str, Any]], fields: tuple[str, ...]) -> list[str]:
    headers = [field.title() for field in fields] + [
        "Runs", "Passed", "Failed", "Pass rate", "Variance", "Flaky score", "Mixed",
    ]
    lines = ["", f"### {title}", "", "| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(fields) + ["---:"] * 6 + ["---"]) + " |"]
    for row in rows:
        keys = " | ".join(_cell(row[field]) for field in fields)
        mixed = "yes" if row["mixed_verdict"] else "no"
        lines.append(
            f"| {keys} | {row['run_count']} | {row['passed']} | {row['failed']} | "
            f"{row['pass_rate']:.2%} | {row['variance']:.4f} | {row['flaky_score']:.4f} | {mixed} |"
        )
    if not rows:
        lines.append("| " + " | ".join(["none"] + ["—"] * (len(headers) - 1)) + " |")
    return lines


def format_flaky_md(report: Mapping[str, Any]) -> str:
    lines = [
        "## Verdict variability", "",
        f"Task: {_cell(report['task_filter'] or 'all')}; mode: {_cell(report['mode_filter'] or 'all')}; "
        f"model: {_cell(report['model_filter'] or 'all')}.",
        f"Runs: {report['run_count']}; passed: {report['passed']}; failed: {report['failed']}. "
        f"Minimum runs per group: {report['min_runs']}.",
        f"Mixed verdicts: {report['mixed_task_modes_count']} task-mode groups, "
        f"{report['mixed_tasks_count']} tasks, {report['mixed_task_models_count']} task-model groups.",
    ]
    for title, name, fields in (
        ("Flakiest task-mode groups", "task_modes", ("task", "mode")),
        ("Flakiest tasks", "tasks", ("task",)),
        ("Flakiest task-model groups", "task_models", ("task", "model")),
    ):
        lines.extend(_table(title, report[name], fields))
    lines.extend([
        "", "Flaky score is 4 × empirical Bernoulli variance: 1 for an even split, 0 for uniform verdicts.",
        "Groups rank by descending score, then descending run count, then name.",
        "Reward 1 is a pass; other measured rewards are failures. Missing rewards are excluded.",
        "Each run counts once per distinct participating model. Model groups may overlap; runs without seats",
        "have no model group. A model filter selects runs involving that model and reports only that model.",
        "Mixed verdicts across modes or models do not by themselves prove nondeterminism.",
    ])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify flaky", description="Rank groups by verdict variability.")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--model")
    parser.add_argument("--min-runs", type=int, default=DEFAULT_MIN_RUNS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_flaky(args.db, args.task, args.mode, args.model, args.min_runs)
        text = canon(report) if args.json else format_flaky_md(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return 0


def _seed_dst(db: Path, seed: int) -> None:
    cases = (
        ("alpha", "team", 1, ("m", "m")), ("alpha", "team", 0, ("m", "m", "n")),
        ("alpha", "team", 1, ("n",)), ("alpha", "team", 0, ("m", "n")),
        ("alpha", "solo", 1, ("m",)), ("alpha", "solo", 1, ()),
        ("beta", "team", 0, ("n",)), ("beta", "team", 0, ("n",)),
        ("beta", "team", 0.5, ("n",)), ("gamma", "solo", 1, (None,)),
        ("split", "team", 1, ("m",)), ("split", "team", 1, ("m",)),
        ("split", "solo", 0, ("m",)), ("split", "solo", 0, ("m",)),
        ("alpha", "team", None, ("m",)),
    )
    rows = []
    seats = []
    for index, (task, mode, reward, models) in enumerate(cases):
        key = f"run-{index}"
        rows.append((key, task, mode, reward))
        seats.extend((key, str(seat), model) for seat, model in enumerate(models))
    rng = random.Random(seed)
    rng.shuffle(rows)
    rng.shuffle(seats)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT OR REPLACE INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", rows)
        conn.executemany("INSERT OR REPLACE INTO seats(run_key,seat,model) VALUES (?,?,?)", seats)


def _dst_metrics(report: Mapping[str, Any]) -> None:
    assert report["run_count"] == 14 and report["passed"] == 7 and report["failed"] == 7
    assert report["variance"] == 0.25 and report["flaky_score"] == 1.0
    assert report["mixed_task_modes_count"] == 1
    assert report["mixed_tasks_count"] == 2 and report["mixed_task_models_count"] == 3
    groups = report["task_modes"]
    assert [(row["task"], row["mode"]) for row in groups] == [
        ("alpha", "team"), ("beta", "team"), ("alpha", "solo"), ("split", "solo"), ("split", "team"),
    ]
    assert groups[0] == {"task": "alpha", "mode": "team", "run_count": 4, "passed": 2,
                         "failed": 2, "pass_rate": 0.5, "variance": 0.25,
                         "flaky_score": 1.0, "mixed_verdict": True}
    assert all(row["flaky_score"] == 0.0 and not row["mixed_verdict"] for row in groups[1:])
    tasks = report["tasks"]
    assert [row["task"] for row in tasks] == ["split", "alpha", "beta"]
    assert tasks[1]["variance"] == 2 / 9 and tasks[1]["pass_rate"] == 2 / 3
    models = report["task_models"]
    assert [(row["task"], row["model"], row["run_count"], row["passed"]) for row in models] == [
        ("alpha", "m", 4, 2), ("split", "m", 4, 2), ("alpha", "n", 3, 1), ("beta", "n", 3, 0),
    ]
    assert models[0]["flaky_score"] == 1.0 and models[2]["flaky_score"] == 8 / 9


def _dst_filters(db: Path) -> None:
    report = analyze_flaky(db, model_filter="m")
    assert report["run_count"] == 8 and report["passed"] == 4
    assert all(row["model"] == "m" for row in report["task_models"])
    team = analyze_flaky(db, task_filter="alpha", mode_filter="team", model_filter="m")
    assert team["run_count"] == 3 and team["passed"] == 1
    assert team["task_modes"][0]["flaky_score"] == 8 / 9
    assert team["task_models"][0]["run_count"] == 3
    limited = analyze_flaky(db, min_runs=4)
    assert limited["run_count"] == 14 and len(limited["task_modes"]) == 1
    assert [row["task"] for row in limited["tasks"]] == ["split", "alpha"]
    assert len(limited["task_models"]) == 2
    unknown = analyze_flaky(db, model_filter="unknown", min_runs=1)
    assert unknown["run_count"] == 1 and unknown["passed"] == 1
    assert unknown["task_models"][0]["model"] == "unknown"
    for empty in (
        analyze_flaky(db, task_filter="' OR 1=1"),
        analyze_flaky(db, mode_filter="absent"),
        analyze_flaky(db, model_filter="absent"),
    ):
        assert empty["run_count"] == 0 and empty["tasks"] == empty["task_modes"] == empty["task_models"] == []


def _raised(error: type[BaseException], call: Callable[[], object]) -> BaseException:
    try:
        call()
    except error as exc:
        return exc
    raise AssertionError("invalid input accepted")


def _dst_faults(db: Path, root: Path) -> None:
    empty_path = root / "empty.db"
    with closing(sqlite3.connect(empty_path)) as conn, conn:
        store._init_db(conn)
    empty = analyze_flaky(empty_path)
    assert empty["run_count"] == empty["passed"] == empty["failed"] == empty["flaky_score"] == 0
    assert empty["tasks"] == empty["task_modes"] == empty["task_models"] == []
    missing = root / "missing.db"
    assert not missing.exists()
    _raised(sqlite3.Error, partial(analyze_flaky, missing))
    assert not missing.exists()
    for value in (0, -1, True, MAX_FLAKY_RUNS + 1):
        _raised(ValueError, partial(analyze_flaky, db, min_runs=value))
    prefix = ["--db", str(db)]
    invalid = (
        [], ["--db", str(missing)], prefix + ["--min-runs", "0"],
        prefix + ["--min-runs", "1.5"], prefix + ["--task", ""],
        prefix + ["--mode", " "], prefix + ["--model", ""], prefix + ["--out", str(db)],
    )
    original = db.read_bytes()
    for argv in invalid:
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            assert _raised(SystemExit, partial(main, argv)).args == (2,)
        assert out.getvalue() == "" and "error:" in err.getvalue()
    assert db.read_bytes() == original and not missing.exists()


def _dst_cli(db: Path) -> None:
    prefix = ["--db", str(db)]
    report = analyze_flaky(db)
    original = db.read_bytes()
    rendered = format_flaky_md(report)
    assert "| alpha | team | 4 | 2 | 2 | 50.00% | 0.2500 | 1.0000 | yes |" in rendered
    with redirect_stdout(StringIO()) as out:
        assert main(prefix) == 0
    assert out.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(prefix + ["--json"]) == 0
    assert out.getvalue() == canon(report) + "\n"
    target = db.parent / "nested" / "flaky.json"
    markdown = db.parent / "flaky.md"
    with redirect_stdout(StringIO()) as out:
        assert main(prefix + ["--out", str(markdown)]) == 0
        assert main(prefix + ["--json", "--out", str(target), "--task", "alpha", "--mode", "team",
                              "--model", "m", "--min-runs", "3"]) == 0
    assert out.getvalue() == "" and markdown.read_text(encoding="utf-8") == rendered + "\n"
    assert target.read_text(encoding="utf-8") == canon(analyze_flaky(db, "alpha", "team", "m", 3)) + "\n"
    assert db.read_bytes() == original


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    baseline = None
    for seed in range(20261206, 20261210):
        db = root / f"flaky-{seed}.db"
        _seed_dst(db, seed)
        report = analyze_flaky(db)
        _dst_metrics(report)
        if baseline is None:
            baseline = canon(report)
        assert canon(report) == baseline
        _dst_filters(db)
    _dst_faults(db, root)
    _dst_cli(db)


if __name__ == "__main__":
    raise SystemExit(main())

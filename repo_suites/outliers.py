from __future__ import annotations

import argparse
import math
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

MAX_OUTLIER_RUNS = 100_000
_METRICS = {
    "wall_seconds": "wall_seconds",
    "tokens_total": "COALESCE(tokens_in,0)+COALESCE(tokens_out,0)",
    "tool_calls": "tool_calls",
}
_MAD_SCALE = 0.6745
Number = int | float
Run = tuple[str, str, str, Number]


def _load_runs(
    db_path: Path, metric: str, task_filter: str | None, mode_filter: str | None,
) -> dict[str, list[Run]]:
    assert metric in _METRICS
    grouped: dict[str, list[Run]] = {}
    sql = (
        "SELECT run_key,COALESCE(label,run_key),COALESCE(task,'unknown'),COALESCE(mode,'unknown'), "
        f"{_METRICS[metric]} FROM runs "
        "WHERE (:task IS NULL OR COALESCE(task,'unknown')=:task) "
        "AND (:mode IS NULL OR COALESCE(mode,'unknown')=:mode) "
        "ORDER BY task,run_key LIMIT :limit"
    )
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(sql, {"task": task_filter, "mode": mode_filter, "limit": MAX_OUTLIER_RUNS + 1})
        for index, (key, label, task, mode, value) in enumerate(rows):
            if index >= MAX_OUTLIER_RUNS:
                raise ValueError(f"outliers exceed {MAX_OUTLIER_RUNS} runs; restrict --task or --mode")
            assert all(isinstance(name, str) and name for name in (key, label, task, mode))
            if value is None:
                continue
            assert type(value) in (int, float) and math.isfinite(value) and value >= 0
            assert metric == "wall_seconds" or type(value) is int
            grouped.setdefault(task, []).append((key, label, mode, value))
    return grouped


def _median_sorted(values: Sequence[Number]) -> Number:
    count = len(values)
    assert 0 < count <= MAX_OUTLIER_RUNS
    middle = count // 2
    upper = values[middle]
    if count % 2:
        return upper
    lower = values[middle - 1]
    assert 0 <= lower <= upper
    return lower + (upper - lower) / 2


def _task_outliers(
    task: str, runs: Sequence[Run], threshold: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    count = len(runs)
    assert task and 0 < count <= MAX_OUTLIER_RUNS
    assert math.isfinite(threshold) and 0.5 <= threshold <= 20.0
    values = sorted(run[3] for run in runs)
    median = _median_sorted(values)
    mad = _median_sorted(sorted(abs(value - median) for value in values))
    p95 = values[(95 * count + 99) // 100 - 1]
    assert math.isfinite(median) and math.isfinite(mad) and mad >= 0
    assert 0 <= values[0] <= median <= p95 <= values[-1]
    outliers: list[dict[str, Any]] = []
    if mad > 0:
        for key, label, mode, value in runs:
            score = _MAD_SCALE * (value - median) / mad
            assert math.isfinite(score)
            if abs(score) > threshold:
                outliers.append({
                    "run_key": key, "label": label, "task": task, "mode": mode,
                    "value": value, "modified_z": score,
                })
    assert len(outliers) <= count
    return {
        "run_count": count, "median": median, "mad": mad, "p95": p95,
        "max": values[-1], "outlier_count": len(outliers),
    }, outliers


def detect_outliers(
    db_path: Path, metric: str = "wall_seconds", z_threshold: float = 3.5,
    task_filter: str | None = None, mode_filter: str | None = None, limit: int = 20,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if not isinstance(metric, str) or metric not in _METRICS:
        raise ValueError(f"metric must be one of {', '.join(_METRICS)}")
    if (type(z_threshold) not in (int, float) or not 0.5 <= z_threshold <= 20.0
            or not math.isfinite(z_threshold)):
        raise ValueError("z_threshold must be finite and between 0.5 and 20")
    if type(limit) is not int or not 0 < limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    for name, value in (("task_filter", task_filter), ("mode_filter", mode_filter)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} must be a non-empty string")
    threshold = float(z_threshold)
    grouped = _load_runs(db_path, metric, task_filter, mode_filter)
    tasks: dict[str, dict[str, Any]] = {}
    outliers: list[dict[str, Any]] = []
    for task, runs in sorted(grouped.items()):
        baseline, candidates = _task_outliers(task, runs, threshold)
        tasks[task] = baseline
        outliers.extend(candidates)
    count = sum(row["run_count"] for row in tasks.values())
    assert 0 <= len(outliers) <= count <= MAX_OUTLIER_RUNS
    assert len(outliers) == sum(row["outlier_count"] for row in tasks.values())
    outliers.sort(key=lambda row: (-row["modified_z"], row["task"], row["run_key"]))
    return {
        "metric": metric, "z_threshold": threshold, "limit": limit,
        "task_filter": task_filter, "mode_filter": mode_filter,
        "run_count": count, "outlier_count": len(outliers),
        "tasks": tasks, "outliers": outliers[:limit],
    }


def _cell(value: Any) -> str:
    return escape(str(value)).replace("\\", "&#92;").replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def format_outliers_md(report: Mapping[str, Any]) -> str:
    lines = [
        "## Run outliers", "",
        f"Metric: {_cell(report['metric'])}; modified Z threshold: {report['z_threshold']:.2f}.",
        f"Task filter: {_cell(report['task_filter'] or 'all')}; mode filter: {_cell(report['mode_filter'] or 'all')}.",
        f"Runs: {report['run_count']}; outliers: {report['outlier_count']}; showing {len(report['outliers'])}.", "",
        "### Task baselines", "",
        "| Task | Runs | Median | MAD | P95 | Max | Outliers |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for task, row in sorted(report["tasks"].items()):
        lines.append(
            f"| {_cell(task)} | {row['run_count']} | {row['median']:.6g} | {row['mad']:.6g} | "
            f"{row['p95']:.6g} | {row['max']:.6g} | {row['outlier_count']} |"
        )
    lines.extend([
        "", "### Outliers", "", "| Task | Run | Label | Mode | Value | Modified Z |",
        "| --- | --- | --- | --- | ---: | ---: |",
    ])
    for row in report["outliers"]:
        lines.append(
            f"| {_cell(row['task'])} | {_cell(row['run_key'])} | {_cell(row['label'])} | {_cell(row['mode'])} | "
            f"{row['value']:.6g} | {row['modified_z']:.4f} |"
        )
    if not report["outliers"]:
        lines.append("| none | — | — | — | — | — |")
    lines.extend([
        "", "Outliers have an absolute modified Z-score above the threshold and rank by signed score.",
        "P95 uses nearest rank. Zero MAD gives no defined Z-score and flags no runs.",
        "Missing wall times or tool counts are excluded; missing token components count as zero.",
    ])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify outliers")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--metric", choices=tuple(_METRICS), default="wall_seconds")
    parser.add_argument("--z", type=float, default=3.5)
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = detect_outliers(args.db, args.metric, args.z, args.task, args.mode, args.limit)
        text = canon(report) if args.json else format_outliers_md(report)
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
        ("alpha", (10, 11, 12, 13, 100), (100, 101, 102, 1000, 103), (10, 11, 80, 12, 13)),
        ("beta", (0, 100, 101, 102, 103), (200, 201, 202, 203, 2000), (100, 101, 102, 103, 0)),
        ("flat", (10, 10, 10), (10, 10, 10), (10, 10, 10)),
        ("tied", (2, 2, 2, 10), (2, 2, 2, 10), (2, 2, 2, 10)),
    )
    rows = []
    rng = random.Random(seed)
    for task, walls, tokens, calls in cases:
        for index, (wall, total, tool_calls) in enumerate(zip(walls, tokens, calls, strict=True)):
            key = f"{task}-{index}"
            mode = "solo" if index == 3 else "team"
            tokens_in = rng.randint(0, total)
            rows.append((key, key, task, mode, wall, tokens_in, total - tokens_in, tool_calls))
    rng.shuffle(rows)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany(
            "INSERT OR REPLACE INTO runs(run_key,label,task,mode,wall_seconds,tokens_in,tokens_out,tool_calls) "
            "VALUES (?,?,?,?,?,?,?,?)", rows,
        )


def _dst_metrics(db: Path) -> None:
    plans = (
        ("wall_seconds", ("alpha-4", "beta-0"), (12, 1, 100, 100), (59.356, -68.1245)),
        ("tokens_total", ("beta-4", "alpha-3"), (102, 1, 1000, 1000), (1212.751, 605.701)),
        ("tool_calls", ("alpha-2", "beta-4"), (12, 1, 80, 80), (45.866, -68.1245)),
    )
    for metric, keys, baseline, scores in plans:
        report = detect_outliers(db, metric)
        assert report["run_count"] == 17 and report["outlier_count"] == 2
        assert tuple(row["run_key"] for row in report["outliers"]) == keys
        for row, expected in zip(report["outliers"], scores, strict=True):
            assert math.isclose(row["modified_z"], expected, abs_tol=1e-9)
        alpha = report["tasks"]["alpha"]
        assert tuple(alpha[key] for key in ("median", "mad", "p95", "max")) == baseline
        assert alpha["outlier_count"] == report["tasks"]["beta"]["outlier_count"] == 1
        assert report["tasks"]["flat"] == {"run_count": 3, "median": 10, "mad": 0, "p95": 10, "max": 10, "outlier_count": 0}
        assert report["tasks"]["tied"]["mad"] == report["tasks"]["tied"]["outlier_count"] == 0
        limited = detect_outliers(db, metric, limit=1)
        assert limited["outliers"] == report["outliers"][:1] and limited["outlier_count"] == 2
        assert limited["tasks"] == report["tasks"]


def _dst_filters(db: Path) -> None:
    alpha = detect_outliers(db, task_filter="alpha")
    assert list(alpha["tasks"]) == ["alpha"] and alpha["outlier_count"] == 1
    team = detect_outliers(db, "tokens_total", task_filter="alpha", mode_filter="team")
    assert team["run_count"] == 4 and team["outliers"] == []
    assert team["tasks"]["alpha"]["median"] == 101.5
    solo = detect_outliers(db, mode_filter="solo")
    assert solo["run_count"] == 3 and solo["outlier_count"] == 0
    empty = detect_outliers(db, task_filter="' OR 1=1")
    assert empty["tasks"] == {} and empty["outliers"] == [] and empty["run_count"] == 0
    assert detect_outliers(db, z_threshold=0.5)["outlier_count"] > alpha["outlier_count"]


def _raised(error: type[BaseException], call: Callable[[], object]) -> BaseException:
    try:
        call()
    except error as exc:
        return exc
    raise AssertionError("invalid input accepted")


def _dst_invalid(db: Path) -> None:
    for threshold in (math.nan, math.inf, -math.inf, 0.49, 20.01, True):
        _raised(ValueError, partial(detect_outliers, db, z_threshold=threshold))
    for limit in (0, -1, 201, True):
        _raised(ValueError, partial(detect_outliers, db, limit=limit))
    _raised(ValueError, partial(detect_outliers, db, metric="cost"))
    _raised(ValueError, partial(detect_outliers, db, task_filter=""))
    _raised(ValueError, partial(detect_outliers, db, mode_filter=" "))
    prefix = ["--db", str(db)]
    invalid = (
        [], ["--db", str(db.parent / "absent.db")], prefix + ["--metric", "cost"],
        prefix + ["--z", "nan"], prefix + ["--z", "inf"], prefix + ["--z", "0"],
        prefix + ["--limit", "201"], prefix + ["--limit", "1.5"],
        prefix + ["--task", ""], prefix + ["--mode", ""], prefix + ["--out", str(db)],
    )
    for argv in invalid:
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()) as out:
            assert _raised(SystemExit, partial(main, argv)).args == (2,) and out.getvalue() == ""


def _dst_cli(db: Path) -> None:
    prefix = ["--db", str(db)]
    report = detect_outliers(db)
    rendered = format_outliers_md(report)
    assert "| alpha | 5 | 12 | 1 | 100 | 100 | 1 |" in rendered
    assert "| beta | beta-0 | beta-0 | team | 0 | -68.1245 |" in rendered
    with redirect_stdout(StringIO()) as out:
        assert main(prefix) == 0
    assert out.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(prefix + ["--json"]) == 0
    assert out.getvalue() == canon(report) + "\n"
    target = db.parent / "nested" / "outliers.json"
    markdown = db.parent / "outliers.md"
    with redirect_stdout(StringIO()) as out:
        assert main(prefix + ["--out", str(markdown)]) == 0
        assert main(prefix + ["--json", "--out", str(target), "--metric", "tool_calls", "--task", "alpha",
                              "--mode", "team", "--z", "2", "--limit", "1"]) == 0
    assert out.getvalue() == "" and markdown.read_text(encoding="utf-8") == rendered + "\n"
    assert target.read_text(encoding="utf-8") == canon(detect_outliers(db, "tool_calls", 2, "alpha", "team", 1)) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = root / "outliers.db"
    for seed in range(20261206, 20261210):
        _seed_dst(db, seed)
        _dst_metrics(db)
    _dst_filters(db)
    _dst_invalid(db)
    _dst_cli(db)


if __name__ == "__main__":
    raise SystemExit(main())

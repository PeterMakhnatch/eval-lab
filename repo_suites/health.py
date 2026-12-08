from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_HEALTH_RUNS = 100_000
_STATUS_ORDER = ("saturated", "impossible", "high_variance", "high_friction", "low_n", "healthy")
_ALERT_STATUSES = ("saturated", "impossible", "high_variance", "high_friction")
Run = tuple[float | None, float, frozenset[str]]


def _load_runs(db_path: Path) -> dict[str, list[Run]]:
    grouped: dict[str, list[Run]] = {}
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT task,reward,wall_seconds,flags_json FROM runs ORDER BY task,run_key LIMIT ?",
            (MAX_HEALTH_RUNS + 1,),
        )
        for index, (task, reward, wall_seconds, flags_json) in enumerate(rows):
            if index >= MAX_HEALTH_RUNS:
                raise ValueError(f"suite health exceeds {MAX_HEALTH_RUNS} runs")
            assert isinstance(task, str) and task
            assert wall_seconds is not None and math.isfinite(wall_seconds) and wall_seconds >= 0
            assert reward is None or math.isfinite(reward)
            flags = json.loads(flags_json or "[]")
            if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
                raise ValueError(f"invalid flags_json for task {task}")
            grouped.setdefault(task, []).append((reward, float(wall_seconds), frozenset(flags)))
    return grouped


def _task_health(runs: Sequence[Run], sat_threshold: float, min_runs: int) -> dict[str, Any]:
    run_count = len(runs)
    assert 0 < run_count <= MAX_HEALTH_RUNS
    passed = sum(reward == 1.0 for reward, _, _ in runs)
    pass_rate = passed / run_count
    ownership_rate = sum("ownership_violation" in flags for _, _, flags in runs) / run_count
    friction_rate = sum("startup_claim_friction" in flags for _, _, flags in runs) / run_count
    enough = run_count >= min_runs
    candidates = {
        "saturated": enough and pass_rate >= sat_threshold,
        "impossible": enough and passed == 0,
        "high_variance": enough and 0.35 <= pass_rate <= 0.65,
        "high_friction": ownership_rate + friction_rate >= 0.25,
        "low_n": not enough,
    }
    statuses = [status for status in _STATUS_ORDER if candidates.get(status, False)]
    if not statuses:
        statuses = ["healthy"]
    median_sec = float(statistics.median(wall_seconds for _, wall_seconds, _ in runs))
    assert math.isfinite(median_sec) and median_sec >= 0
    return {
        "run_count": run_count,
        "passed": passed,
        "pass_rate": pass_rate,
        "variance_score": round(pass_rate * (1.0 - pass_rate), 4),
        "median_sec": median_sec,
        "ownership_rate": ownership_rate,
        "friction_rate": friction_rate,
        "statuses": statuses,
        "primary_status": statuses[0],
    }


def suite_health(db_path: Path, sat_threshold: float = 0.95, min_runs: int = 5) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if isinstance(sat_threshold, bool) or not isinstance(sat_threshold, (int, float)):
        raise ValueError("sat_threshold must be a number between 0 and 1")
    threshold = float(sat_threshold)
    if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
        raise ValueError("sat_threshold must be between 0 and 1")
    if type(min_runs) is not int or min_runs < 1:
        raise ValueError("min_runs must be a positive integer")
    grouped = _load_runs(db_path)
    tasks = {task: _task_health(runs, threshold, min_runs) for task, runs in sorted(grouped.items())}
    status_counts = {status: 0 for status in _STATUS_ORDER}
    for row in tasks.values():
        for status in row["statuses"]:
            assert status in status_counts
            status_counts[status] += 1
    assert sum(status_counts.values()) >= len(tasks)
    summary = {
        "task_count": len(tasks),
        "run_count": sum(row["run_count"] for row in tasks.values()),
        "status_counts": status_counts,
        "alert_counts": {status: status_counts[status] for status in _ALERT_STATUSES},
    }
    assert summary["run_count"] <= MAX_HEALTH_RUNS
    return {
        "db": str(db_path),
        "sat_threshold": threshold,
        "min_runs": min_runs,
        "tasks": tasks,
        "summary": summary,
    }


def _md_cell(value: Any) -> str:
    return (
        escape(str(value))
        .replace("\\", "&#92;")
        .replace("|", "&#124;")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def format_health_md(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "## Suite health",
        "",
        f"Tasks: {summary['task_count']}; runs: {summary['run_count']}.",
        "",
        "| Task | Runs | Passed | Pass rate | Variance | Median s | Ownership | Claim friction | Statuses | Primary |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for task, row in sorted(report["tasks"].items()):
        lines.append(
            f"| `{_md_cell(task)}` | {row['run_count']} | {row['passed']} | {row['pass_rate']:.1%} | "
            f"{row['variance_score']:.4f} | {row['median_sec']:.2f} | {row['ownership_rate']:.1%} | "
            f"{row['friction_rate']:.1%} | {_md_cell(', '.join(row['statuses']))} | "
            f"{_md_cell(row['primary_status'])} |"
        )
    lines.extend(["", "### Alert counts", ""])
    for status in _ALERT_STATUSES:
        lines.append(f"- {status.replace('_', ' ').title()}: {summary['alert_counts'][status]}")
    lines.extend([
        "",
        "### Other statuses",
        "",
        f"- Low N: {summary['status_counts']['low_n']}",
        f"- Healthy: {summary['status_counts']['healthy']}",
    ])
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify health")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--sat-threshold", type=float, default=0.95)
    parser.add_argument("--min-runs", type=int, default=5)
    parser.add_argument("--markdown", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        report = suite_health(args.db, args.sat_threshold, args.min_runs)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(format_health_md(report) if args.markdown else canon(report))
    return 0


def _insert_dst_run(
    conn: sqlite3.Connection, task: str, index: int, reward: int, flags: Sequence[str]
) -> None:
    assert 0 <= index < MAX_HEALTH_RUNS and reward in (0, 1)
    key = f"{task}-{index}"
    conn.execute(
        "INSERT INTO runs(run_key,label,task,mode,reward,wall_seconds,flags_json) VALUES (?,?,?,?,?,?,?)",
        (key, key, task, "team", float(reward), float(10 + 5 * index), canon(list(flags))),
    )


def _seed_dst(db_path: Path) -> None:
    cases = (
        ("saturated", (1, 1, 1, 1, 1), (), ()),
        ("impossible", (0, 0, 0, 0, 0), (), ()),
        ("high_variance", (1, 0, 1, 0, 1, 0), (), ()),
        ("high_friction", (1, 1, 1, 1, 0), (0,), (1,)),
        ("healthy", (1, 1, 1, 1, 0), (), ()),
        ("low_n", (1, 0), (), ()),
    )
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        for task, rewards, ownership, friction in cases:
            assert len(rewards) <= MAX_HEALTH_RUNS
            for index, reward in enumerate(rewards):
                flags = []
                if index in ownership:
                    flags.append("ownership_violation")
                if index in friction:
                    flags.append("startup_claim_friction")
                _insert_dst_run(conn, task, index, reward, flags)


def _expect_invalid(db_path: Path, sat_threshold: float, min_runs: int) -> None:
    try:
        suite_health(db_path, sat_threshold, min_runs)
    except ValueError:
        return
    raise AssertionError((sat_threshold, min_runs))


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "health.db"
    _seed_dst(db_path)
    report = suite_health(db_path)
    tasks = report["tasks"]
    assert report["summary"]["task_count"] == 6
    assert report["summary"]["run_count"] == 28
    assert tasks["saturated"]["statuses"] == ["saturated"]
    assert tasks["saturated"]["pass_rate"] == 1.0
    assert tasks["saturated"]["variance_score"] == 0.0
    assert tasks["saturated"]["median_sec"] == 20.0
    assert tasks["impossible"]["passed"] == 0
    assert tasks["impossible"]["primary_status"] == "impossible"
    assert tasks["high_variance"]["pass_rate"] == 0.5
    assert tasks["high_variance"]["variance_score"] == 0.25
    assert tasks["high_friction"]["ownership_rate"] == 0.2
    assert tasks["high_friction"]["friction_rate"] == 0.2
    assert tasks["high_friction"]["statuses"] == ["high_friction"]
    assert tasks["healthy"]["statuses"] == ["healthy"]
    assert tasks["low_n"]["statuses"] == ["low_n"]
    assert report["summary"]["status_counts"] == {
        "saturated": 1, "impossible": 1, "high_variance": 1,
        "high_friction": 1, "low_n": 1, "healthy": 1,
    }
    assert report["summary"]["alert_counts"] == {
        "saturated": 1, "impossible": 1, "high_variance": 1, "high_friction": 1,
    }
    assert suite_health(db_path, sat_threshold=0.8)["tasks"]["healthy"]["primary_status"] == "saturated"
    for threshold, min_runs in ((-0.01, 5), (1.01, 5), (math.nan, 5), (math.inf, 5), (0.95, 0)):
        _expect_invalid(db_path, threshold, min_runs)
    rendered = format_health_md(report)
    assert rendered.startswith("## Suite health\n")
    assert "### Alert counts" in rendered and "| `high_friction` |" in rendered
    assert "- High Friction: 1" in rendered and chr(92) + "$" not in rendered
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path)]) == 0
    assert output.getvalue() == canon(report) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--markdown"]) == 0
    assert output.getvalue() == rendered + "\n"


if __name__ == "__main__":
    raise SystemExit(main())

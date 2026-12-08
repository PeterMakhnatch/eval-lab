from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_BUDGET_RUNS = 100_000
Run = tuple[float | None, float | None, int]
_RUNS_SQL = (
    "SELECT reward, wall_seconds, COALESCE(tokens_in,0)+COALESCE(tokens_out,0) FROM runs "
    "WHERE (? IS NULL OR task=?) AND (? IS NULL OR COALESCE(mode,'unknown')=?) ORDER BY run_key LIMIT ?"
)
_MODEL_SQL = (
    "SELECT runs.reward, runs.wall_seconds, COALESCE(SUM(seats.tokens_in),0)+COALESCE(SUM(seats.tokens_out),0) "
    "FROM runs JOIN seats USING(run_key) WHERE COALESCE(seats.model,'unknown')=? "
    "AND (? IS NULL OR runs.task=?) AND (? IS NULL OR COALESCE(runs.mode,'unknown')=?) "
    "GROUP BY run_key ORDER BY run_key LIMIT ?"
)
_CHECKS = (
    ("min_runs", "measured", "d"),
    ("min_pass_rate", "pass_rate", ".1%"),
    ("max_median_sec", "median_wall_s", ".2f"),
    ("max_tokens_per_pass", "tokens_per_pass", ".1f"),
)


def _threshold(name: str, value: float | None, upper: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    if upper is not None and number > upper:
        raise ValueError(f"{name} must be at most {upper}")
    return number


def _filter(name: str, value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not value):
        raise ValueError(f"{name} filter must be a non-empty string")
    return value


def _load(conn: sqlite3.Connection, mode: str | None, model: str | None, task: str | None) -> list[Run]:
    if model is None:
        rows = conn.execute(_RUNS_SQL, (task, task, mode, mode, MAX_BUDGET_RUNS + 1))
    else:
        rows = conn.execute(_MODEL_SQL, (model, task, task, mode, mode, MAX_BUDGET_RUNS + 1))
    runs: list[Run] = []
    for index, (reward, wall, tokens) in enumerate(rows):
        if index >= MAX_BUDGET_RUNS:
            raise ValueError(f"budget exceeds {MAX_BUDGET_RUNS} runs; add a filter")
        assert reward is None or (isinstance(reward, (int, float)) and math.isfinite(reward))
        assert wall is None or (isinstance(wall, (int, float)) and math.isfinite(wall) and wall >= 0)
        assert type(tokens) is int and tokens >= 0
        runs.append((reward, None if wall is None else float(wall), tokens))
    assert len(runs) <= MAX_BUDGET_RUNS
    return runs


def _metrics(runs: Sequence[Run]) -> dict[str, Any]:
    measured = [run for run in runs if run[0] is not None]
    count = len(measured)
    passed = sum(reward == 1 for reward, _, _ in measured)
    walls = [wall for _, wall, _ in measured if wall is not None]
    tokens = sum(tokens for _, _, tokens in measured)
    assert 0 <= passed <= count <= len(runs) <= MAX_BUDGET_RUNS and tokens >= 0
    median = float(statistics.median(walls)) if walls else None
    assert median is None or (math.isfinite(median) and median >= 0)
    return {
        "runs": len(runs),
        "measured": count,
        "unmeasured": len(runs) - count,
        "passed": passed,
        "pass_rate": passed / count if count else None,
        "median_wall_s": median,
        "tokens_total": tokens,
        "tokens_per_pass": tokens / passed if passed else None,
    }


def _violates(metric: str, actual: float | None, threshold: float) -> bool:
    if actual is None:
        return True
    if metric.startswith("min_"):
        return actual < threshold
    return actual > threshold


def _violations(metrics: Mapping[str, Any], thresholds: Mapping[str, Any]) -> list[dict[str, Any]]:
    found = []
    for metric, field, _ in _CHECKS:
        threshold = thresholds[metric]
        if threshold is not None and _violates(metric, metrics[field], threshold):
            found.append({"metric": metric, "actual": metrics[field], "threshold": threshold})
    assert len(found) <= len(_CHECKS)
    return found


def check_budget(
    db_path: Path,
    min_pass_rate: float | None = None,
    max_median_sec: float | None = None,
    max_tokens_per_pass: float | None = None,
    mode_filter: str | None = None,
    model_filter: str | None = None,
    task_filter: str | None = None,
    min_runs: int = 1,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(min_runs) is not int or min_runs < 0:
        raise ValueError("min_runs must be a non-negative integer")
    thresholds = {
        "min_runs": min_runs,
        "min_pass_rate": _threshold("min_pass_rate", min_pass_rate, 1.0),
        "max_median_sec": _threshold("max_median_sec", max_median_sec, None),
        "max_tokens_per_pass": _threshold("max_tokens_per_pass", max_tokens_per_pass, None),
    }
    filters = {
        "mode": _filter("mode", mode_filter),
        "model": _filter("model", model_filter),
        "task": _filter("task", task_filter),
    }
    with closing(store._readonly(db_path)) as conn:
        runs = _load(conn, filters["mode"], filters["model"], filters["task"])
    report: dict[str, Any] = {"db": str(db_path), "filters": filters, "thresholds": thresholds}
    report.update(_metrics(runs))
    report["violations"] = _violations(report, thresholds)
    report["passed_gate"] = not report["violations"]
    assert report["passed_gate"] or report["violations"]
    assert report["measured"] >= min_runs or report["violations"][0]["metric"] == "min_runs"
    return report


def _cell(value: Any) -> str:
    return str(value).replace("|", "/").replace("\n", " ")


def _number(value: Any, spec: str) -> str:
    return "—" if value is None else format(value, spec)


def format_budget_md(report: Mapping[str, Any]) -> str:
    filters = report["filters"]
    scope = ", ".join(f"{key}={_cell(filters[key]) if filters[key] else 'all'}" for key in ("task", "mode", "model"))
    lines = [
        "Budget gate", "===========", "",
        f"Verdict: {'PASS' if report['passed_gate'] else 'FAIL'}", "", f"Scope: {scope}", "",
        "| Metric | Value |", "| --- | ---: |",
        f"| Runs | {report['runs']} |",
        f"| Measured | {report['measured']} |",
        f"| Passed | {report['passed']} |",
        f"| Pass rate | {_number(report['pass_rate'], '.1%')} |",
        f"| Median wall s | {_number(report['median_wall_s'], '.2f')} |",
        f"| Tokens | {report['tokens_total']} |",
        f"| Tokens/pass | {_number(report['tokens_per_pass'], '.1f')} |",
        "", "| Check | Threshold | Actual | Status |", "| --- | ---: | ---: | --- |",
    ]
    failed = {row["metric"] for row in report["violations"]}
    for metric, field, spec in _CHECKS:
        threshold = report["thresholds"][metric]
        if threshold is None:
            continue
        status = "violation" if metric in failed else "ok"
        lines.append(f"| {metric} | {_number(threshold, spec)} | {_number(report[field], spec)} | {status} |")
    lines.extend(["", "Unmeasured runs are excluded. An undefined metric (—) violates any threshold set on it."])
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify budget")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--min-pass-rate", type=float)
    parser.add_argument("--max-median-sec", type=float)
    parser.add_argument("--max-tokens-per-pass", type=float)
    parser.add_argument("--mode")
    parser.add_argument("--model")
    parser.add_argument("--task")
    parser.add_argument("--min-runs", type=int, default=1)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error(f"database not found: {args.db}")
    try:
        report = check_budget(
            args.db, args.min_pass_rate, args.max_median_sec, args.max_tokens_per_pass,
            args.mode, args.model, args.task, args.min_runs,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    text = canon(report) if args.json else format_budget_md(report)
    if args.out is None:
        print(text)
    else:
        try:
            args.out.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(str(exc))
    return 1 if args.strict and not report["passed_gate"] else 0


Plan = tuple[tuple[str, str, tuple[int | None, ...], float, tuple[tuple[str | None, int], ...]], ...]
_DST_PLAN: Plan = (
    ("solo", "x", (1, 1, 0, 1), 10.0, (("m-a", 100),)),
    ("team", "x", (1, 0, 0, 1), 20.0, (("m-b", 100), ("m-b", 100))),
    ("solo", "y", (0, None), 30.0, (("m-c", 50),)),
)
_DST_PENDING: Plan = (("pending", "p", (None, None), 5.0, (("m-a", 3),)),)


def _seed_db(db: Path, seed: int, plan_spec: Plan) -> None:
    rng = random.Random(seed)
    plan = [(mode, task, reward, wall, seats) for mode, task, rewards, wall, seats in plan_spec for reward in rewards]
    rng.shuffle(plan)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (mode, task, reward, wall, seats) in enumerate(plan):
            key = f"run-{rng.randrange(16**12):012x}-{index}"
            splits = [(model, rng.randint(0, tokens), tokens) for model, tokens in seats]
            for seat, (model, tokens_in, tokens) in enumerate(splits):
                conn.execute(
                    "INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)",
                    (key, f"seat{seat}", model, tokens_in, tokens - tokens_in),
                )
            tokens_in = sum(split[1] for split in splits)
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,wall_seconds,tokens_in,tokens_out) VALUES (?,?,?,?,?,?,?,?)",
                (key, key, task, mode, reward, wall, tokens_in, sum(split[2] for split in splits) - tokens_in),
            )


def _expect_invalid(db: Path, **kwargs: Any) -> None:
    try:
        check_budget(db, **kwargs)
    except ValueError:
        return
    raise AssertionError(kwargs)


def _expect_cli(argv: Sequence[str], code: int) -> str:
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
        try:
            result = main(argv)
        except SystemExit as exc:
            result = exc.code
    assert result == code, (argv, result)
    return out.getvalue()


def _dst_gates(db: Path) -> None:
    full = check_budget(db)
    assert (full["runs"], full["measured"], full["unmeasured"], full["passed"]) == (10, 9, 1, 5)
    assert math.isclose(full["pass_rate"], 5 / 9) and full["median_wall_s"] == 20.0
    assert full["tokens_total"] == 1250 and full["tokens_per_pass"] == 250.0 and full["passed_gate"]
    edge = check_budget(db, 5 / 9, 20.0, 250.0, min_runs=9)
    assert edge["passed_gate"] and edge["violations"] == []
    bad = check_budget(db, 0.6, 19.5, 249.0, min_runs=10)
    assert not bad["passed_gate"]
    assert [row["metric"] for row in bad["violations"]] == [metric for metric, _, _ in _CHECKS]
    assert bad["violations"][0] == {"metric": "min_runs", "actual": 9, "threshold": 10}
    assert bad["violations"][3] == {"metric": "max_tokens_per_pass", "actual": 250.0, "threshold": 249.0}
    rendered = format_budget_md(bad)
    assert "Verdict: FAIL" in rendered and "| min_pass_rate | 60.0% | 55.6% | violation |" in rendered
    assert "| max_median_sec | 19.50 | 20.00 | violation |" in rendered and "Scope: task=all" in rendered
    assert "Verdict: PASS" in format_budget_md(edge)


def _dst_filters(db: Path) -> None:
    solo = check_budget(db, mode_filter="solo")
    assert (solo["runs"], solo["measured"], solo["passed"], solo["pass_rate"]) == (6, 5, 3, 0.6)
    assert solo["median_wall_s"] == 10.0 and solo["tokens_total"] == 450 and solo["tokens_per_pass"] == 150.0
    team = check_budget(db, mode_filter="team", task_filter="x")
    model_b = check_budget(db, model_filter="m-b")
    assert team["tokens_total"] == model_b["tokens_total"] == 800 and model_b["runs"] == team["runs"] == 4
    assert model_b["pass_rate"] == 0.5 and model_b["tokens_per_pass"] == 400.0
    model_c = check_budget(db, model_filter="m-c", task_filter="y")
    assert (model_c["runs"], model_c["measured"], model_c["tokens_total"]) == (2, 1, 50)
    only_y = check_budget(db, max_tokens_per_pass=1000.0, task_filter="y")
    assert only_y["pass_rate"] == 0.0 and only_y["tokens_per_pass"] is None
    assert only_y["violations"] == [{"metric": "max_tokens_per_pass", "actual": None, "threshold": 1000.0}]
    none = check_budget(db, model_filter="m-a", task_filter="y", min_runs=0)
    assert none["runs"] == 0 and none["passed_gate"] and none["pass_rate"] is None


def _dst_empty(root: Path) -> None:
    empty = root / "budget-empty.db"
    empty.unlink(missing_ok=True)
    with closing(sqlite3.connect(empty)) as conn, conn:
        store._init_db(conn)
    report = check_budget(empty, 0.0, 1.0)
    assert report["runs"] == 0 and not report["passed_gate"]
    assert [row["metric"] for row in report["violations"]] == ["min_runs", "min_pass_rate", "max_median_sec"]
    assert "| min_pass_rate | 0.0% | — | violation |" in format_budget_md(report)
    pending = root / "budget-pending.db"
    _seed_db(pending, 7, _DST_PENDING)
    unmeasured = check_budget(pending, max_tokens_per_pass=0.0)
    assert (unmeasured["runs"], unmeasured["measured"], unmeasured["unmeasured"]) == (2, 0, 2)
    assert unmeasured["median_wall_s"] is None and unmeasured["tokens_total"] == 0
    assert [row["actual"] for row in unmeasured["violations"]] == [0, None]
    _expect_cli(["--db", str(pending), "--strict"], 1)


def _dst_invalid(db: Path) -> None:
    for value in (math.nan, math.inf, -math.inf, -0.5, True, 1.5, "0.5"):
        _expect_invalid(db, min_pass_rate=value)
    for value in (math.nan, math.inf, -1.0, False):
        _expect_invalid(db, max_median_sec=value)
        _expect_invalid(db, max_tokens_per_pass=value)
    for value in (-1, True, 1.0):
        _expect_invalid(db, min_runs=value)
    for name in ("mode_filter", "model_filter", "task_filter"):
        _expect_invalid(db, **{name: ""})
    path = str(db)
    for extra in (
        ["--min-pass-rate", "nan"], ["--min-pass-rate", "1.5"], ["--max-median-sec", "-1"],
        ["--max-tokens-per-pass", "inf"], ["--min-runs", "-1"], ["--min-runs", "x"], ["--task", ""],
    ):
        _expect_cli(["--db", path, *extra], 2)
    _expect_cli(["--db", str(db.parent / "absent.db")], 2)
    _expect_cli([], 2)


def _dst_cli(db: Path, root: Path) -> None:
    path = str(db)
    assert _expect_cli(["--db", path, "--json"], 0) == canon(check_budget(db)) + "\n"
    assert _expect_cli(["--db", path, "--min-pass-rate", "0.6", "--json"], 0).startswith("{")
    _expect_cli(["--db", path, "--min-pass-rate", "0.6", "--strict"], 1)
    _expect_cli(["--db", path, "--min-pass-rate", "0.5", "--max-median-sec", "20", "--strict"], 0)
    filtered = _expect_cli(["--db", path, "--model", "m-b", "--mode", "team", "--task", "x", "--json"], 0)
    assert filtered == canon(check_budget(db, mode_filter="team", model_filter="m-b", task_filter="x")) + "\n"
    out = root / "budget.md"
    assert _expect_cli(["--db", path, "--max-tokens-per-pass", "100", "--out", str(out)], 0) == ""
    assert out.read_text(encoding="utf-8") == format_budget_md(check_budget(db, max_tokens_per_pass=100.0)) + "\n"
    out_json = root / "budget.json"
    assert _expect_cli(["--db", path, "--json", "--strict", "--out", str(out_json), "--min-runs", "11"], 1) == ""
    assert out_json.read_text(encoding="utf-8") == canon(check_budget(db, min_runs=11)) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert _violates("min_runs", 1, 2) and not _violates("max_median_sec", 2.0, 2.0) and _violates("x", None, 0.0)
    db = root / "budget.db"
    _seed_db(db, 20261206, _DST_PLAN)
    baseline = canon({key: value for key, value in check_budget(db, 0.5).items() if key != "db"})
    for seed in range(20261207, 20261210):
        shuffled = root / f"budget-{seed}.db"
        _seed_db(shuffled, seed, _DST_PLAN)
        report = check_budget(shuffled, 0.5)
        assert canon({key: value for key, value in report.items() if key != "db"}) == baseline
    _dst_gates(db)
    _dst_filters(db)
    _dst_empty(root)
    _dst_invalid(db)
    _dst_cli(db, root)


if __name__ == "__main__":
    raise SystemExit(main())

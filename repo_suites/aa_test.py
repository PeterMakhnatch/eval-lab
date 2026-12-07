from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import compare, store
from .rt_common import canon

SCHEMA = 1
DEFAULT_SEED = 42
DEFAULT_SPLITS = 100
DEFAULT_ALPHA = 0.05
MAX_SPLITS = 10_000
MAX_SUITES = 128
MAX_SUITE_SPLITS = 100_000
MAX_INPUT_RUNS = compare.MAX_COMPARE_RUNS
MeasuredRun = tuple[str, compare.Run]


def _split_count(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_SPLITS}]") from exc
    if not 1 <= value <= MAX_SPLITS:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_SPLITS}]")
    return value


def _alpha(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 1)") from exc
    if not math.isfinite(value) or not 0 < value < 1:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 1)")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.aa_test",
        description="Estimate the empirical false-positive rate of random within-suite A/A splits.",
    )
    parser.add_argument("--db", required=True, type=Path, help="read this repo_suites warehouse")
    parser.add_argument("--mode", required=True, help="audit runs in this mode")
    parser.add_argument("--task", help="audit only this task; default is every task in the mode")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="seed for repeatable shuffles")
    parser.add_argument(
        "--splits", type=_split_count, default=DEFAULT_SPLITS,
        help=f"random splits per eligible suite, from 1 to {MAX_SPLITS}",
    )
    parser.add_argument("--alpha", type=_alpha, default=DEFAULT_ALPHA, help="nominal significance level in (0, 1)")
    parser.add_argument("--strict", action="store_true", help="exit 1 on insufficient data or empirical FPR above alpha")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, help="write the report to this path instead of stdout")
    return parser


def _validate(db_path: Path, mode: str, task: str | None, seed: int, splits: int, alpha: float) -> None:
    assert isinstance(db_path, Path)
    if not mode:
        raise ValueError("mode must not be empty")
    if task is not None and not task:
        raise ValueError("task must not be empty")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if type(splits) is not int or not 1 <= splits <= MAX_SPLITS:
        raise ValueError(f"splits must be an integer in [1, {MAX_SPLITS}]")
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)):
        raise ValueError("alpha must be a finite number in (0, 1)")
    if not math.isfinite(alpha) or not 0 < alpha < 1:
        raise ValueError("alpha must be a finite number in (0, 1)")


def _load_runs(
    db_path: Path, mode: str, task: str | None,
) -> tuple[dict[str, list[MeasuredRun]], dict[str, int]]:
    measured: dict[str, list[MeasuredRun]] = {task: []} if task is not None else {}
    unmeasured: dict[str, int] = {task: 0} if task is not None else {}
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT run_key,task,reward,wall_seconds,COALESCE(tokens_in,0)+COALESCE(tokens_out,0) "
            "FROM runs WHERE mode=? AND (? IS NULL OR task=?) ORDER BY task,run_key LIMIT ?",
            (mode, task, task, MAX_INPUT_RUNS + 1),
        )
        for index, (run_key, row_task, reward, wall, tokens) in enumerate(rows):
            if index >= MAX_INPUT_RUNS:
                raise ValueError(f"A/A audit exceeds {MAX_INPUT_RUNS} input rows; restrict --task")
            assert isinstance(run_key, str) and isinstance(row_task, str) and row_task
            measured.setdefault(row_task, [])
            unmeasured.setdefault(row_task, 0)
            if reward is None:
                unmeasured[row_task] += 1
                continue
            if not math.isfinite(reward) or not math.isfinite(wall) or wall < 0 or tokens < 0:
                raise ValueError(f"invalid measured run in warehouse: {run_key}")
            measured[row_task].append((run_key, (reward, wall, tokens)))
    assert measured.keys() == unmeasured.keys()
    return measured, unmeasured


def _suite_report(
    task: str,
    mode: str,
    runs: Sequence[MeasuredRun],
    unmeasured: int,
    seed: int,
    splits: int,
    alpha: float,
) -> dict[str, Any]:
    ordered = sorted(runs, key=lambda run: run[0])
    row: dict[str, Any] = {
        "task": task,
        "mode": mode,
        "measured_runs": len(ordered),
        "unmeasured_runs": unmeasured,
        "eligible": len(ordered) >= 2,
        "splits": 0,
        "false_positives": 0,
        "empirical_fpr": None,
        "nominal_alpha": alpha,
        "above_alpha": False,
    }
    if len(ordered) < 2:
        return row
    rng = random.Random(f"{seed}:{mode}:{task}")
    midpoint = len(ordered) // 2
    false_positives = 0
    for split_index in range(splits):
        assert split_index < MAX_SPLITS
        shuffled = ordered.copy()
        rng.shuffle(shuffled)
        left = [run for _, run in shuffled[:midpoint]]
        right = [run for _, run in shuffled[midpoint:]]
        result = compare._comparison(left, right)
        p_value = result["fisher_p_two_sided"]
        assert isinstance(p_value, float) and math.isfinite(p_value) and 0 <= p_value <= 1
        false_positives += int(p_value < alpha)
    rate = false_positives / splits
    row.update({
        "splits": splits,
        "false_positives": false_positives,
        "empirical_fpr": rate,
        "above_alpha": rate > alpha,
    })
    return row


def build_report(
    db_path: Path,
    mode: str,
    task: str | None = None,
    seed: int = DEFAULT_SEED,
    splits: int = DEFAULT_SPLITS,
    alpha: float = DEFAULT_ALPHA,
) -> dict[str, Any]:
    _validate(db_path, mode, task, seed, splits, alpha)
    measured, unmeasured = _load_runs(db_path, mode, task)
    tasks = sorted(measured)
    if len(tasks) > MAX_SUITES:
        raise ValueError(f"A/A audit exceeds {MAX_SUITES} suites; restrict --task")
    eligible = sum(len(measured[name]) >= 2 for name in tasks)
    if eligible * splits > MAX_SUITE_SPLITS:
        raise ValueError(f"suite/split work exceeds {MAX_SUITE_SPLITS}; reduce --splits or restrict --task")
    suites = [
        _suite_report(name, mode, measured[name], unmeasured[name], seed, splits, alpha)
        for name in tasks
    ]
    insufficient = sum(not row["eligible"] for row in suites)
    above = sum(row["above_alpha"] for row in suites)
    return {
        "schema": SCHEMA,
        "parameters": {"mode": mode, "task": task, "seed": seed, "splits": splits, "alpha": alpha},
        "suites_total": len(suites),
        "eligible_suites": eligible,
        "insufficient_suites": insufficient,
        "suites_above_alpha": above,
        "comparisons_total": sum(row["splits"] for row in suites),
        "false_positives_total": sum(row["false_positives"] for row in suites),
        "ok": bool(suites) and insufficient == 0 and above == 0,
        "suites": suites,
    }


def _rate(value: float | None) -> str:
    return "unmeasured" if value is None else f"{value:.6f}"


def format_text(report: Mapping[str, Any]) -> str:
    parameters = report["parameters"]
    task = parameters["task"] or "all"
    lines = [
        "Repo suites A/A false-positive audit",
        f"mode={parameters['mode']} task={task} seed={parameters['seed']} "
        f"splits={parameters['splits']} nominal_alpha={parameters['alpha']:.6f}",
    ]
    for row in report["suites"]:
        status = "INSUFFICIENT" if not row["eligible"] else ("FAIL" if row["above_alpha"] else "PASS")
        lines.append(
            f"{status} task={row['task']} mode={row['mode']} measured={row['measured_runs']} "
            f"unmeasured={row['unmeasured_runs']} splits={row['splits']} "
            f"false_positives={row['false_positives']} empirical_fpr={_rate(row['empirical_fpr'])} "
            f"nominal_alpha={row['nominal_alpha']:.6f}"
        )
    lines.append(
        f"ok={report['ok']} suites_total={report['suites_total']} eligible_suites={report['eligible_suites']} "
        f"insufficient_suites={report['insufficient_suites']} suites_above_alpha={report['suites_above_alpha']} "
        f"comparisons_total={report['comparisons_total']} false_positives_total={report['false_positives_total']}"
    )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, args.mode, args.task, args.seed, args.splits, args.alpha)
        return _emit(args, report)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_database(root: Path) -> Path:
    cases = [
        ("odd", 1), ("odd", 0), ("odd", 1), ("odd", 0), ("odd", 1), ("odd", None),
        ("even", 1), ("even", 1), ("even", 0), ("even", 0),
        ("short", 1), ("short", None),
    ]
    rng = random.Random(20261207)
    for index, (task, reward) in enumerate(cases):
        compare._synth_run(root / "runs" / f"run-{index:02d}", task, "solo", reward, rng)
    db = root / "aa.db"
    assert store.ingest_path(db, root / "runs")["runs_ingested"] == len(cases)
    return db


def _dst_happy(db: Path) -> None:
    observed: list[tuple[int, int]] = []
    original = compare._comparison

    def record(left: Sequence[compare.Run], right: Sequence[compare.Run]) -> dict[str, Any]:
        observed.append((len(left), len(right)))
        return original(left, right)

    with patch.object(compare, "_comparison", side_effect=record):
        first = build_report(db, "solo", seed=7, splits=7)
    second = build_report(db, "solo", seed=7, splits=7)
    assert canon(first) == canon(second)
    assert observed.count((2, 3)) == 7 and observed.count((2, 2)) == 7
    assert len(observed) == 14 and first["comparisons_total"] == 14
    rows = {row["task"]: row for row in first["suites"]}
    assert rows["odd"]["measured_runs"] == 5 and rows["odd"]["unmeasured_runs"] == 1
    assert rows["even"]["measured_runs"] == 4 and rows["even"]["splits"] == 7
    assert not rows["short"]["eligible"] and rows["short"]["empirical_fpr"] is None
    assert rows["short"]["unmeasured_runs"] == 1 and rows["short"]["splits"] == 0
    assert first["eligible_suites"] == 2 and first["insufficient_suites"] == 1
    assert first["false_positives_total"] == 0 and not first["ok"]
    text = format_text(first)
    assert "empirical_fpr=0.000000 nominal_alpha=0.050000" in text
    assert "INSUFFICIENT task=short" in text


def _dst_forced_significance(db: Path) -> None:
    base = ("--db", str(db), "--mode", "solo", "--task", "even", "--splits", "4", "--json")
    with patch.object(compare, "_comparison", return_value={"fisher_p_two_sided": 0.0}) as forced:
        strict = _capture(lambda: main((*base, "--strict")))
        nonstrict = _capture(lambda: main(base))
    assert forced.call_count == 8
    assert strict[0] == 1 and strict[2] == "" and nonstrict[0] == 0 and nonstrict[2] == ""
    strict_report = json.loads(strict[1])
    row = strict_report["suites"][0]
    assert row["false_positives"] == 4 and row["empirical_fpr"] == 1.0 and row["above_alpha"]
    assert strict_report["suites_above_alpha"] == 1 and not strict_report["ok"]
    assert canon(json.loads(nonstrict[1])) == canon(strict_report)


def _dst_cli_valid(db: Path, root: Path) -> None:
    help_result = _capture(lambda: main(("--help",)))
    assert help_result[0] == 0 and "--splits" in help_result[1] and help_result[2] == ""
    base = ("--db", str(db), "--mode", "solo", "--task", "even", "--splits", "3", "--json")
    direct = _capture(lambda: main(base))
    assert direct[0] == 0 and direct[2] == "" and direct[1] == canon(json.loads(direct[1])) + "\n"
    target = root / "nested" / "aa.json"
    written = _capture(lambda: main((*base, "--out", str(target))))
    assert written == (0, "", "")
    assert target.read_text(encoding="utf-8") == direct[1]
    short_args = (*base[:5], "short", *base[6:], "--strict")
    insufficient = _capture(lambda: main(short_args))
    assert insufficient[0] == 1 and json.loads(insufficient[1])["insufficient_suites"] == 1
    defaults = build_parser().parse_args(("--db", str(db), "--mode", "solo"))
    assert defaults.seed == DEFAULT_SEED and defaults.splits == DEFAULT_SPLITS and defaults.alpha == DEFAULT_ALPHA


def _dst_cli_invalid(db: Path) -> None:
    base = ("--db", str(db), "--mode", "solo")
    cases = [
        ("--splits", "0"), ("--splits", str(MAX_SPLITS + 1)), ("--splits", "1.5"),
        ("--alpha", "0"), ("--alpha", "1"), ("--alpha", "nan"), ("--alpha", "inf"),
        ("--seed", "not-an-integer"), ("--task",),
    ]
    for extra in cases:
        code, output, errors = _capture(lambda extra=extra: main((*base, *extra)))
        assert code == 2 and output == "" and "error:" in errors
    for argv in ((), ("--db", str(db)), ("--db", str(db), "--mode", "")):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    missing = _capture(lambda: main(("--db", str(db) + ".missing", "--mode", "solo")))
    assert missing[0] == 2 and missing[1] == "" and "error:" in missing[2]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = _dst_database(root)
    _dst_happy(db)
    _dst_forced_significance(db)
    _dst_cli_valid(db, root)
    _dst_cli_invalid(db)


if __name__ == "__main__":
    raise SystemExit(main())

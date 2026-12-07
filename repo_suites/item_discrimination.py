from __future__ import annotations

import argparse
import math
import random
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 100_000
MAX_PAIRS = 1_000_000
MAX_ITEMS = 10_000
MAX_MODELS = 10_000
DEFAULT_MIN_MODELS = 3
DEFAULT_MIN_RUNS = 1

Tally = tuple[int, int]
Run = tuple[str, str, bool]
Cells = dict[str, dict[str, Tally]]
Execute = Callable[[str, Mapping[str, Any]], Iterable[Sequence[Any]]]

_RUNS_SQL = """
    SELECT run_key, COALESCE(task,'unknown'), reward=1
    FROM runs
    WHERE reward IS NOT NULL
      AND (:task IS NULL OR COALESCE(task,'unknown')=:task)
      AND (:mode IS NULL OR COALESCE(mode,'unknown')=:mode)
      AND (:model IS NULL OR EXISTS (
          SELECT 1 FROM seats WHERE seats.run_key=runs.run_key
          AND COALESCE(seats.model,'unknown')=:model
      ))
    ORDER BY run_key LIMIT :limit
"""
_PAIRS_SQL = """
    SELECT DISTINCT runs.run_key, COALESCE(seats.model,'unknown')
    FROM runs JOIN seats USING(run_key)
    WHERE runs.reward IS NOT NULL
      AND (:task IS NULL OR COALESCE(runs.task,'unknown')=:task)
      AND (:mode IS NULL OR COALESCE(runs.mode,'unknown')=:mode)
      AND (:model IS NULL OR COALESCE(seats.model,'unknown')=:model)
    ORDER BY runs.run_key, COALESCE(seats.model,'unknown') LIMIT :limit
"""


@dataclass(frozen=True)
class Options:
    task: str | None = None
    mode: str | None = None
    model: str | None = None
    min_models: int = DEFAULT_MIN_MODELS
    min_runs: int = DEFAULT_MIN_RUNS


DEFAULT_OPTIONS = Options()


def _validate(options: Options) -> None:
    for name, value in (("task", options.task), ("mode", options.mode), ("model", options.model)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be a non-empty string")
    if type(options.min_models) is not int or not 2 <= options.min_models <= MAX_MODELS:
        raise ValueError(f"min_models must be an integer between 2 and {MAX_MODELS}")
    if type(options.min_runs) is not int or not 1 <= options.min_runs <= MAX_RUNS:
        raise ValueError(f"min_runs must be an integer between 1 and {MAX_RUNS}")


def _params(options: Options) -> dict[str, Any]:
    return {
        "task": options.task, "mode": options.mode, "model": options.model,
        "limit": MAX_RUNS + 1,
    }


def _load_runs(execute: Execute, options: Options) -> dict[str, Run]:
    runs: dict[str, Run] = {}
    for index, row in enumerate(execute(_RUNS_SQL, _params(options))):
        if index >= MAX_RUNS:
            raise ValueError(f"item discrimination exceeds {MAX_RUNS} runs; restrict the filters")
        key, task, passed = row
        assert isinstance(key, str) and isinstance(task, str) and passed in (0, 1)
        assert key not in runs
        runs[key] = (key, task, bool(passed))
    return runs


def _load_pairs(execute: Execute, options: Options, runs: Mapping[str, Run]) -> list[tuple[str, str]]:
    params = {**_params(options), "limit": MAX_PAIRS + 1}
    pairs: list[tuple[str, str]] = []
    for index, row in enumerate(execute(_PAIRS_SQL, params)):
        if index >= MAX_PAIRS:
            raise ValueError(f"item discrimination exceeds {MAX_PAIRS} run-model pairs")
        key, model = row
        assert key in runs and isinstance(model, str)
        pairs.append((key, model))
    return pairs


def _add(tallies: dict[Any, Tally], key: Any, passed: bool) -> None:
    total, passes = tallies.get(key, (0, 0))
    assert 0 <= passes <= total < MAX_PAIRS
    tallies[key] = (total + 1, passes + int(passed))


def _tally(
    runs: Mapping[str, Run], pairs: Sequence[tuple[str, str]],
) -> tuple[dict[str, Tally], Cells, dict[str, Tally]]:
    items: dict[str, Tally] = {}
    cells: Cells = {}
    models: dict[str, Tally] = {}
    for _, task, passed in runs.values():
        _add(items, task, passed)
    for key, model in pairs:
        _, task, passed = runs[key]
        _add(cells.setdefault(task, {}), model, passed)
        _add(models, model, passed)
    if len(items) > MAX_ITEMS:
        raise ValueError(f"item discrimination exceeds {MAX_ITEMS} tasks")
    if len(models) > MAX_MODELS:
        raise ValueError(f"item discrimination exceeds {MAX_MODELS} models")
    assert sum(total for total, _ in items.values()) == len(runs)
    assert sum(total for total, _ in models.values()) == len(pairs)
    return items, cells, models


def _undefined(reason: str, model_count: int, examinees: int) -> dict[str, Any]:
    return {
        "model_count": model_count, "examinees": examinees,
        "discrimination": None, "undefined_reason": reason,
    }


def _discrimination(
    cells: Mapping[str, Tally], models: Mapping[str, Tally], min_models: int,
) -> dict[str, Any]:
    observations: list[tuple[float, float]] = []
    for model in sorted(cells):
        total, passed = cells[model]
        model_total, model_passed = models[model]
        rest_total = model_total - total
        rest_passed = model_passed - passed
        assert total > 0 and 0 <= rest_passed <= rest_total
        if rest_total:
            observations.append((passed / total, rest_passed / rest_total))
    if not cells:
        return _undefined("no_model_runs", 0, 0)
    if len(observations) < min_models:
        return _undefined("insufficient_models", len(cells), len(observations))
    count = len(observations)
    mean_x = math.fsum(pair[0] for pair in observations) / count
    mean_y = math.fsum(pair[1] for pair in observations) / count
    var_x = math.fsum((pair[0] - mean_x) ** 2 for pair in observations) / count
    var_y = math.fsum((pair[1] - mean_y) ** 2 for pair in observations) / count
    if var_x == 0.0:
        return _undefined("zero_item_variance", len(cells), count)
    if var_y == 0.0:
        return _undefined("zero_rest_variance", len(cells), count)
    covariance = math.fsum((x - mean_x) * (y - mean_y) for x, y in observations) / count
    value = covariance / math.sqrt(var_x * var_y)
    value = 0.0 if math.isclose(value, 0.0, abs_tol=1e-12) else max(-1.0, min(1.0, value))
    assert -1.0 <= value <= 1.0
    return {
        "model_count": len(cells), "examinees": count,
        "discrimination": round(value, 12), "undefined_reason": None,
    }


def _flags(value: float | None) -> list[str]:
    if value is None:
        return ["undefined_discrimination"]
    if value < 0.0:
        return ["negative_discrimination"]
    if value == 0.0:
        return ["zero_discrimination"]
    return []


def _item_row(
    task: str, tally: Tally, cells: Mapping[str, Tally],
    models: Mapping[str, Tally], options: Options,
) -> dict[str, Any]:
    total, passed = tally
    measures = _discrimination(cells, models, options.min_models)
    if total < options.min_runs:
        measures = _undefined("too_few_runs", len(cells), measures["examinees"])
    value = measures["discrimination"]
    flags = _flags(value)
    return {
        "task": task, "run_count": total, "passed": passed,
        "pass_rate": passed / total, **measures,
        "status": "measured" if value is not None else "unmeasured",
        "flagged": bool(flags), "flags": flags, "reliability_without": None,
    }


def _score_rows(item_names: Sequence[str], cells: Cells) -> list[list[float]]:
    if not item_names:
        return []
    complete = set(cells.get(item_names[0], {}))
    for task in item_names[1:]:
        complete.intersection_update(cells.get(task, {}))
    rows = []
    for model in sorted(complete):
        rows.append([cells[task][model][1] / cells[task][model][0] for task in item_names])
    assert all(len(row) == len(item_names) for row in rows)
    return rows


def _alpha_rows(rows: Sequence[Sequence[float]], item_count: int) -> dict[str, Any]:
    assert all(len(row) == item_count for row in rows)
    result: dict[str, Any] = {
        "item_count": item_count, "model_count": len(rows),
        "alpha": None, "undefined_reason": None,
    }
    if item_count < 2:
        result["undefined_reason"] = "insufficient_items"
        return result
    if len(rows) < 2:
        result["undefined_reason"] = "insufficient_complete_models"
        return result
    count = len(rows)
    variances = []
    for index in range(item_count):
        mean = math.fsum(row[index] for row in rows) / count
        variances.append(math.fsum((row[index] - mean) ** 2 for row in rows) / count)
    totals = [math.fsum(row) for row in rows]
    mean_total = math.fsum(totals) / count
    total_variance = math.fsum((total - mean_total) ** 2 for total in totals) / count
    if total_variance == 0.0:
        result["undefined_reason"] = "zero_total_variance"
        return result
    alpha = item_count / (item_count - 1) * (1.0 - math.fsum(variances) / total_variance)
    assert math.isfinite(alpha)
    result["alpha"] = round(alpha, 12)
    return result


def _collect(execute: Execute, options: Options) -> dict[str, Any]:
    _validate(options)
    runs = _load_runs(execute, options)
    pairs = _load_pairs(execute, options, runs) if runs else []
    tallies, cells, models = _tally(runs, pairs)
    rows = [
        _item_row(task, tallies[task], cells.get(task, {}), models, options)
        for task in sorted(tallies)
    ]
    item_names = [row["task"] for row in rows]
    scores = _score_rows(item_names, cells)
    reliability = _alpha_rows(scores, len(item_names))
    without = {}
    for row in rows:
        if not row["flagged"]:
            continue
        reduced = [[value for index, value in enumerate(scores_row) if item_names[index] != row["task"]]
                   for scores_row in scores]
        without[row["task"]] = _alpha_rows(reduced, len(item_names) - 1)
        row["reliability_without"] = without[row["task"]]
    flagged = [row["task"] for row in rows if row["flagged"]]
    return {
        "schema": SCHEMA, "task_filter": options.task, "mode_filter": options.mode,
        "model_filter": options.model, "min_models": options.min_models, "min_runs": options.min_runs,
        "run_count": len(runs), "run_model_pairs": len(pairs), "model_count": len(models),
        "item_count": len(rows), "flagged_count": len(flagged), "flagged_tasks": flagged,
        "ok": bool(rows) and not flagged, "items": rows,
        "reliability": reliability, "reliability_without_flagged": without,
    }


def analyze_discrimination(db_path: Path, options: Options = DEFAULT_OPTIONS) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(options, Options)
    _validate(options)
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        return _collect(conn.execute, options)


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"


def format_text(report: Mapping[str, Any]) -> str:
    reliability = report["reliability"]
    lines = [
        f"schema={report['schema']} runs={report['run_count']} models={report['model_count']} "
        f"items={report['item_count']} flagged={report['flagged_count']} "
        f"reliability={_number(reliability['alpha'])} ok={str(report['ok']).lower()}"
    ]
    for row in report["items"]:
        without = row["reliability_without"]
        lines.append(
            f"task={row['task']} discrimination={_number(row['discrimination'])} "
            f"examinees={row['examinees']} runs={row['run_count']} status={row['status']} "
            f"reason={row['undefined_reason'] or 'none'} flags={','.join(row['flags']) or 'none'} "
            f"reliability_without={_number(without['alpha'] if without else None)}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.item_discrimination",
        description="Compute model-level point-biserial task/rest-score correlations and Cronbach alpha.",
    )
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--task", help="only count runs for this task")
    parser.add_argument("--mode", help="only count runs in this mode")
    parser.add_argument("--model", help="only count this participating model")
    parser.add_argument("--min-models", type=int, default=DEFAULT_MIN_MODELS)
    parser.add_argument("--min-runs", type=int, default=DEFAULT_MIN_RUNS)
    parser.add_argument("--strict", action="store_true", help="exit 1 when a task is flagged or no tasks match")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    options = Options(args.task, args.mode, args.model, args.min_models, args.min_runs)
    try:
        report = analyze_discrimination(args.db, options)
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


_TASK_VECTORS = {
    "good": (1, 1, 0, 0), "inverse": (0, 0, 1, 1), "zero": (1, 0, 0, 1),
    "anchor_b": (1, 1, 0, 0), "anchor_good": (1, 1, 0, 0),
    "easy": (1, 1, 1, 1), "hard": (0, 0, 0, 0),
}


def _seed_db(db: Path, seed: int, vectors: Mapping[str, Sequence[int]] = _TASK_VECTORS) -> None:
    rows = []
    seats = []
    for task, outcomes in vectors.items():
        assert len(outcomes) == 4
        for index, passed in enumerate(outcomes):
            key = f"{task}-{index}"
            rows.append((key, task, "team", passed))
            seats.append((key, "0", "ABCD"[index]))
    rng = random.Random(seed)
    rng.shuffle(rows)
    rng.shuffle(seats)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", rows)
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", seats)


def _by_task(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["task"]: row for row in report["items"]}


def _dst_report(report: Mapping[str, Any]) -> None:
    assert report["run_count"] == report["run_model_pairs"] == 28
    assert report["model_count"] == 4 and report["item_count"] == 7
    assert report["flagged_tasks"] == ["easy", "hard", "inverse", "zero"]
    assert not report["ok"] and report["reliability"]["alpha"] == 0.0
    rows = _by_task(report)
    assert rows["good"]["discrimination"] == 0.707106781187
    assert rows["inverse"]["discrimination"] == -0.948683298051
    assert rows["zero"]["discrimination"] == 0.0
    assert rows["easy"]["undefined_reason"] == rows["hard"]["undefined_reason"] == "zero_item_variance"
    assert rows["good"]["flags"] == [] and not rows["good"]["flagged"]
    assert rows["inverse"]["flags"] == ["negative_discrimination"]
    assert rows["zero"]["flags"] == ["zero_discrimination"]
    assert rows["easy"]["flags"] == ["undefined_discrimination"]
    assert set(report["reliability_without_flagged"]) == set(report["flagged_tasks"])
    for task, reliability in report["reliability_without_flagged"].items():
        assert reliability["item_count"] == 6 and reliability["model_count"] == 4
        assert rows[task]["reliability_without"] is reliability


def _dst_variants(db: Path) -> None:
    strict_runs = analyze_discrimination(db, Options(min_runs=29))
    assert strict_runs["flagged_count"] == 7
    assert all(row["undefined_reason"] == "too_few_runs" for row in strict_runs["items"])
    strict_models = analyze_discrimination(db, Options(min_models=5))
    assert all(row["undefined_reason"] == "insufficient_models" for row in strict_models["items"])
    one = analyze_discrimination(db, Options(task="good"))
    assert one["run_count"] == 4 and one["items"][0]["undefined_reason"] == "insufficient_models"
    assert one["reliability"]["undefined_reason"] == "insufficient_items"
    absent = analyze_discrimination(db, Options(mode="absent"))
    assert absent["item_count"] == absent["run_count"] == 0 and not absent["ok"]
    filtered = analyze_discrimination(db, Options(model="A"))
    assert filtered["run_count"] == 7 and filtered["model_count"] == 1
    assert filtered["items"][0]["undefined_reason"] == "insufficient_models"


def _raised(error: type[BaseException], call: Callable[[], object]) -> BaseException:
    try:
        call()
    except error as exc:
        return exc
    raise AssertionError("fault was not raised")


def _fail_after(rows: Iterable[Sequence[Any]], limit: int) -> Iterable[Sequence[Any]]:
    for index, row in enumerate(rows):
        if index >= limit:
            break
        yield row
    raise sqlite3.OperationalError("injected disk I/O error")


def _faulty(conn: sqlite3.Connection, fail_query: int, fail_row: int) -> Execute:
    calls = [0]

    def execute(sql: str, params: Mapping[str, Any]) -> Iterable[Sequence[Any]]:
        calls[0] += 1
        rows = conn.execute(sql, params)
        return _fail_after(rows, fail_row) if calls[0] == fail_query else rows

    return execute


def _dst_faults(root: Path, db: Path) -> None:
    with closing(store._readonly(db)) as conn:
        baseline = canon(_collect(conn.execute, Options()))
        for fail_query, fail_row in ((1, 0), (1, 12), (2, 0), (2, 20)):
            call = partial(_collect, _faulty(conn, fail_query, fail_row), Options())
            assert "injected" in str(_raised(sqlite3.OperationalError, call))
        assert canon(_collect(conn.execute, Options())) == baseline
    for name, limit, message in (
        ("MAX_RUNS", 3, "exceeds 3 runs"), ("MAX_PAIRS", 10, "run-model pairs"),
        ("MAX_ITEMS", 3, "exceeds 3 tasks"), ("MAX_MODELS", 3, "exceeds 3 models"),
    ):
        with patch.dict(globals(), {name: limit}):
            assert message in str(_raised(ValueError, partial(analyze_discrimination, db)))
    missing = root / "missing.db"
    _raised(sqlite3.Error, partial(analyze_discrimination, missing))
    assert not missing.exists()
    garbage = root / "garbage.db"
    garbage.write_bytes(b"not a sqlite database" * 8)
    _raised(sqlite3.DatabaseError, partial(analyze_discrimination, garbage))
    empty = root / "empty.db"
    with closing(sqlite3.connect(empty)) as conn, conn:
        store._init_db(conn)
    assert analyze_discrimination(empty)["item_count"] == 0


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, db: Path) -> None:
    prefix = ["--db", str(db)]
    report = analyze_discrimination(db)
    code, output, errors = _capture([*prefix, "--json", "--strict"])
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    clean = root / "clean.db"
    _seed_db(clean, 20261211, {"good": (1, 1, 0, 0), "anchor": (1, 1, 0, 0)})
    code, output, errors = _capture(["--db", str(clean), "--strict"])
    assert code == 0 and errors == "" and "task=good" in output and "flagged=0" in output
    target = root / "nested" / "discrimination.json"
    code, output, errors = _capture([*prefix, "--json", "--out", str(target)])
    assert code == 0 and output == errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--min-models", "--min-runs"))
    original = db.read_bytes()
    invalid = (
        [], ["--db", str(root / "absent.db")], [*prefix, "--min-models", "1"],
        [*prefix, "--min-runs", "0"], [*prefix, "--task", ""], [*prefix, "--out", str(db)],
    )
    for argv in invalid:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors
    assert db.read_bytes() == original and not (root / "absent.db").exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    baseline = None
    db = root / "discrimination.db"
    for seed in range(20261207, 20261210):
        db = root / f"discrimination-{seed}.db"
        _seed_db(db, seed)
        report = analyze_discrimination(db)
        _dst_report(report)
        baseline = baseline or canon(report)
        assert canon(report) == baseline
    _dst_variants(db)
    flat_db = root / "flat.db"
    _seed_db(flat_db, 20261210, {"variable": (1, 1, 0, 0), "flat": (1, 1, 1, 1)})
    flat = _by_task(analyze_discrimination(flat_db, Options(min_models=2)))
    assert flat["variable"]["undefined_reason"] == "zero_rest_variance"
    assert _alpha_rows([[1.0, 0.5], [1.0, 0.5]], 2)["undefined_reason"] == "zero_total_variance"
    _dst_faults(root, db)
    _dst_cli(root, db)


if __name__ == "__main__":
    raise SystemExit(main())

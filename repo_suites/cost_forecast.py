from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from html import escape
from io import StringIO
from itertools import product
from pathlib import Path
from typing import Any, NamedTuple

from . import builder, spec, store
from .rt_common import canon

MAX_FORECAST_RUNS = 100_000
MAX_RUN_MODELS = 1_000_000
MAX_FORECAST_CELLS = 100_000
DEFAULT_MODES = "team,silent,solo"
DEFAULT_MODEL = "unspecified"
MIN_SAMPLES = 3
METRICS = ("wall_seconds", "tokens_in", "tokens_out", "tokens_total")
SOURCES = ("db_cell", "db_task", "db_model", "catalog_prior")
Estimate = dict[str, int | float]
GroupKey = tuple[str, ...]


class Sample(NamedTuple):
    wall: float
    tokens_in: int
    tokens_out: int

    @property
    def total(self) -> int:
        return self.tokens_in + self.tokens_out


class History(NamedTuple):
    models: tuple[str, ...]
    groups: dict[GroupKey, list[Sample]]
    run_count: int
    mixed_runs: int


def _load_models(conn: sqlite3.Connection) -> dict[str, set[str]]:
    models: dict[str, set[str]] = {}
    sql = """
        SELECT DISTINCT seats.run_key, seats.model FROM seats JOIN runs USING(run_key)
        WHERE seats.model IS NOT NULL AND seats.model != ''
        ORDER BY seats.run_key, seats.model LIMIT ?
    """
    for index, (key, model) in enumerate(conn.execute(sql, (MAX_RUN_MODELS + 1,))):
        if index >= MAX_RUN_MODELS:
            raise ValueError(f"forecast exceeds {MAX_RUN_MODELS} run-model pairs")
        assert isinstance(key, str) and isinstance(model, str)
        models.setdefault(key, set()).add(model)
    return models


def _sample(reward: Any, wall: Any, tokens_in: Any, tokens_out: Any) -> Sample | None:
    if None in (reward, wall, tokens_in, tokens_out):
        return None
    if not (type(wall) in (int, float) and math.isfinite(wall) and wall >= 0
            and type(tokens_in) is int and tokens_in >= 0
            and type(tokens_out) is int and tokens_out >= 0):
        raise ValueError("invalid resource metrics in runs")
    return Sample(float(wall), tokens_in, tokens_out)


def _load_history(db_path: Path | None) -> History:
    if db_path is None:
        return History((), {}, 0, 0)
    if not db_path.is_file():
        raise ValueError(f"database does not exist or is not a file: {db_path}")
    groups: dict[GroupKey, list[Sample]] = {}
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        rows = conn.execute("SELECT run_key,task,mode,reward,wall_seconds,tokens_in,tokens_out "
                            "FROM runs ORDER BY run_key LIMIT ?", (MAX_FORECAST_RUNS + 1,)).fetchall()
        if len(rows) > MAX_FORECAST_RUNS:
            raise ValueError(f"forecast exceeds {MAX_FORECAST_RUNS} runs")
        run_models = _load_models(conn)
    models: set[str] = set()
    mixed_runs = 0
    for key, task, mode, reward, wall, tokens_in, tokens_out in rows:
        names = run_models.get(key, set())
        models.update(names)
        sample = _sample(reward, wall, tokens_in, tokens_out)
        if sample is None:
            continue
        mixed_runs += int(len(names) > 1)
        if task:
            groups.setdefault(("task", task), []).append(sample)
        for model in names:
            groups.setdefault(("model", model), []).append(sample)
            if task and mode:
                groups.setdefault(("cell", task, mode, model), []).append(sample)
    assert mixed_runs <= len(rows)
    return History(tuple(sorted(models)), groups, len(rows), mixed_runs)


def _csv(text: str | None, default: Sequence[str], name: str) -> tuple[str, ...]:
    if text is None:
        return tuple(default)
    values = tuple(value.strip() for value in text.split(","))
    if not all(values) or len(set(values)) != len(values):
        raise ValueError(f"--{name} requires distinct, nonempty comma-separated values")
    return tuple(sorted(values))


def _validate_selection(values: Sequence[str], allowed: Sequence[str], name: str) -> None:
    unknown = sorted(set(values) - set(allowed))
    if unknown:
        raise ValueError(f"unknown --{name}: {', '.join(unknown)}")


def _p95(values: list[int] | list[float]) -> int | float:
    assert 0 < len(values) <= MAX_FORECAST_RUNS
    values.sort()
    return values[(95 * len(values) + 99) // 100 - 1]


def _empirical(samples: Sequence[Sample]) -> Estimate:
    assert 0 < len(samples) <= MAX_FORECAST_RUNS
    columns = ([s.wall for s in samples], [s.tokens_in for s in samples],
               [s.tokens_out for s in samples], [s.total for s in samples])
    estimate: Estimate = {}
    for metric, values in zip(METRICS, columns, strict=True):
        estimate[f"{metric}_expected"] = statistics.mean(values)
        estimate[f"{metric}_p95"] = _p95(values)
    return estimate


def _prior(content: spec.TaskContent, mode: str) -> Estimate:
    seats = len(spec.seats_for(content, mode))
    repo_bytes = sum(len(text.encode("utf-8")) for text in content.seed_files.values())
    instruction_bytes = sum(len(text.encode("utf-8")) for text in content.instructions.values())
    assert seats > 0 and repo_bytes > 0
    tokens_in = math.ceil((4 * seats * repo_bytes + instruction_bytes) / 4) + 1000 * seats
    tokens_out = math.ceil((repo_bytes + instruction_bytes) / 4) + 500 * seats
    wall = 30 + tokens_out / (20 * seats)
    return {f"{metric}_{stat}": value * factor
            for metric, value in zip(METRICS, (wall, tokens_in, tokens_out, tokens_in + tokens_out), strict=True)
            for stat, factor in (("expected", 1), ("p95", 2))}


def _parallel(totals: Estimate, run_count: int, concurrency: int, tail: float) -> Estimate:
    assert 1 <= concurrency <= 64 and run_count > 0 and tail >= 0
    workers = min(concurrency, run_count)
    return {f"parallel_wall_seconds_{stat}": max(totals[f"wall_seconds_{stat}"] / workers, tail)
            for stat in ("expected", "p95")}


def _cell(content: spec.TaskContent, mode: str, model: str, history: History,
          cache: dict[GroupKey, Estimate], repeats: int, concurrency: int) -> dict[str, Any]:
    keys = (("cell", content.name, mode, model), ("task", content.name), ("model", model))
    cell_samples = len(history.groups.get(keys[0], ()))
    source = "catalog_prior"
    count = 0
    per_run: Estimate
    for key, candidate in zip(keys, SOURCES[:3], strict=True):
        samples = history.groups.get(key)
        if samples:
            if key not in cache:
                cache[key] = _empirical(samples)
            per_run, source, count = cache[key], candidate, len(samples)
            break
    else:
        prior_key = ("prior", content.name, mode)
        if prior_key not in cache:
            cache[prior_key] = _prior(content, mode)
        per_run = cache[prior_key]
    totals = {key: value * repeats for key, value in per_run.items()}
    warnings = []
    if cell_samples < MIN_SAMPLES:
        warnings.append(f"{content.name}/{mode}/{model}: {cell_samples} measured cell runs; estimates are sparse")
    if source != "db_cell" and 0 < count < MIN_SAMPLES:
        warnings.append(f"{content.name}/{mode}/{model}: {source} fallback has only {count} measured runs")
    return {"task": content.name, "mode": mode, "model": model, "scheduled_runs": repeats,
            "source": source, "sample_count": count, "cell_sample_count": cell_samples,
            "per_run": per_run, **totals, **_parallel(totals, repeats, concurrency, per_run["wall_seconds_p95"]),
            "warnings": warnings}


def _overall(cells: Sequence[dict[str, Any]], concurrency: int) -> dict[str, Any]:
    assert 0 < len(cells) <= MAX_FORECAST_CELLS
    run_count = sum(cell["scheduled_runs"] for cell in cells)
    totals = {key: sum(cell[key] for cell in cells)
              for metric in METRICS for stat in ("expected", "p95")
              for key in (f"{metric}_{stat}",)}
    tail = max(cell["per_run"]["wall_seconds_p95"] for cell in cells)
    source_runs = {source: sum(cell["scheduled_runs"] for cell in cells if cell["source"] == source)
                   for source in SOURCES}
    assert sum(source_runs.values()) == run_count
    return {"scheduled_runs": run_count, **totals, **_parallel(totals, run_count, concurrency, tail),
            "straggler_floor_seconds": tail, "source_runs": source_runs}


def compute_forecast(db_path: Path | None = None, tasks: str | None = None,
                     modes: str = DEFAULT_MODES, models: str | None = None,
                     repeats: int = 1, concurrency: int = 3) -> dict[str, Any]:
    if type(repeats) is not int or not 1 <= repeats <= 1000:
        raise ValueError("--repeats must be between 1 and 1000")
    if type(concurrency) is not int or not 1 <= concurrency <= 64:
        raise ValueError("--concurrency must be between 1 and 64")
    catalog = {content.name: content for content in builder.all_contents()}
    task_names = _csv(tasks, sorted(catalog), "tasks")
    mode_names = _csv(modes, spec.MODES, "modes")
    _validate_selection(task_names, tuple(catalog), "tasks")
    _validate_selection(mode_names, spec.MODES, "modes")
    history = _load_history(db_path)
    model_names = _csv(models, history.models or (DEFAULT_MODEL,), "models")
    pairs = [(catalog[task], mode) for task, mode in product(task_names, mode_names)
             if mode in catalog[task].modes]
    if not pairs:
        raise ValueError("no catalog tasks support the selected modes")
    if len(pairs) * len(model_names) > MAX_FORECAST_CELLS:
        raise ValueError(f"forecast exceeds {MAX_FORECAST_CELLS} cells; restrict --tasks or --models")
    cache: dict[GroupKey, Estimate] = {}
    cells = [_cell(content, mode, model, history, cache, repeats, concurrency)
             for (content, mode), model in product(pairs, model_names)]
    warnings = [warning for cell in cells for warning in cell["warnings"]]
    if len(pairs) < len(task_names) * len(mode_names):
        warnings.append("Unsupported catalog task/mode combinations are omitted.")
    if history.mixed_runs:
        warnings.append("Mixed-model samples attribute the entire run cost to each participating model.")
    return {"tasks": list(task_names), "modes": list(mode_names), "models": list(model_names),
            "repeats": repeats, "concurrency": concurrency, "history_runs": history.run_count,
            "cells": cells, "overall": _overall(cells, concurrency), "warnings": warnings,
            "assumptions": ["Cell estimates use complete runs, then task-wide, then model-wide samples.",
                            "Catalog priors assume 4 bytes/token, 4 repository reads per seat, 20 output tokens/s per seat, "
                            "a 30 s setup, and a 2x p95 multiplier; these are not measured rates.",
                            "Sweep p95 is the sum of per-run nearest-rank p95 estimates, not a calibrated sweep percentile.",
                            "Parallel estimates divide serial totals by available workers, floored at the slowest run p95."]}


def _number(value: int | float) -> str:
    return f"{value:,.2f}" if isinstance(value, float) else f"{value:,}"


def _md(value: str) -> str:
    return escape(value).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def format_forecast_md(report: Mapping[str, Any]) -> str:
    overall = report["overall"]
    fields = [(metric, f"{metric}_{stat}") for metric in (*METRICS, "parallel_wall_seconds")
              for stat in ("expected", "p95")]
    lines = ["Cost forecast", "", f"Scheduled runs: {overall['scheduled_runs']}",
             f"Concurrency: {report['concurrency']}", "", "| Metric | Expected | P95 |", "|---|---:|---:|"]
    for metric in (*METRICS, "parallel_wall_seconds"):
        lines.append(f"| {metric} | {_number(overall[f'{metric}_expected'])} | {_number(overall[f'{metric}_p95'])} |")
    headers = ["Task", "Mode", "Model", "Source", "Samples", "Runs", *(key for _, key in fields)]
    lines.extend(("", "| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"))
    for cell in report["cells"]:
        labels = [_md(cell[key]) for key in ("task", "mode", "model", "source")]
        numbers = [_number(cell[key]) for key in ("sample_count", "scheduled_runs", *(key for _, key in fields))]
        lines.append("| " + " | ".join((*labels, *numbers)) + " |")
    lines.extend(("", "Assumptions:", *(f"- {text}" for text in report["assumptions"])))
    if report["warnings"]:
        lines.extend(("", "Warnings:", *(f"- {_md(text)}" for text in report["warnings"])))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify cost-forecast", description="Forecast sweep time and tokens.")
    parser.add_argument("--db", type=Path, help="optional empirical run warehouse")
    parser.add_argument("--tasks", help="comma-separated catalog task names (default: all)")
    parser.add_argument("--modes", default=DEFAULT_MODES, help="comma-separated modes (default: %(default)s)")
    parser.add_argument("--models", help="comma-separated models (default: warehouse models or unspecified)")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = compute_forecast(args.db, args.tasks, args.modes, args.models, args.repeats, args.concurrency)
        text = canon(report) if args.json else format_forecast_md(report)
        if args.out is not None:
            if args.db is not None and (args.out.resolve() == args.db.resolve()
                                        or (args.out.exists() and args.out.samefile(args.db))):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return 0


def _seed_dst(db: Path, task: str, other: str, seed: int) -> None:
    rng = random.Random(seed)
    rows: list[tuple[str, str, str, int | None, int | None, int, int]] = [
        (f"exact-{i}", task, "team", i % 2, 10 + i, 100 + 10 * i, 50 - 5 * i) for i in range(5)
    ]
    rows.extend((("sparse", other, "team", 0, 80, 300, 200),
                 ("pending", task, "solo", None, 99999, 99999, 99999),
                 ("partial", task, "solo", 1, None, 99999, 99999)))
    seats = [(row[0], seat, "m-a") for row in rows for seat in ("a", "b")]
    seats.append(("exact-0", "c", "m-b"))
    rng.shuffle(rows)
    rng.shuffle(seats)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT OR REPLACE INTO runs(run_key,task,mode,reward,wall_seconds,tokens_in,tokens_out) "
                         "VALUES (?,?,?,?,?,?,?)", rows)
        conn.executemany("INSERT OR REPLACE INTO seats(run_key,seat,model) VALUES (?,?,?)", seats)


def _dst_estimates(db: Path, task: str, other: str, absent: str) -> None:
    exact = compute_forecast(db, task, "team", "m-a")["cells"][0]
    assert exact["source"] == "db_cell" and exact["sample_count"] == 5 and not exact["warnings"]
    assert exact["per_run"] == {"wall_seconds_expected": 12.0, "wall_seconds_p95": 14.0,
                                "tokens_in_expected": 120, "tokens_in_p95": 140,
                                "tokens_out_expected": 40, "tokens_out_p95": 50,
                                "tokens_total_expected": 160, "tokens_total_p95": 170}
    fallback = compute_forecast(db, task, "solo", "m-a")["cells"][0]
    assert fallback["source"] == "db_task" and fallback["sample_count"] == 5
    assert fallback["per_run"] == exact["per_run"] and fallback["warnings"]
    sparse = compute_forecast(db, other, "team", "m-a")["cells"][0]
    assert sparse["source"] == "db_cell" and sparse["sample_count"] == 1 and sparse["warnings"]
    model = compute_forecast(db, absent, "team", "m-a")["cells"][0]
    assert model["source"] == "db_model" and model["sample_count"] == 6
    assert model["per_run"]["wall_seconds_p95"] == 80
    mixed = compute_forecast(db, task, "team", "m-b")["cells"][0]
    assert mixed["sample_count"] == 1 and mixed["tokens_total_expected"] == 150
    prior = compute_forecast(db, absent, "team", "new")["cells"][0]
    catalog = compute_forecast(None, absent, "team", "new")["cells"][0]
    assert prior == catalog and prior["source"] == "catalog_prior" and prior["sample_count"] == 0
    solo = compute_forecast(None, absent, "solo", "new")["cells"][0]
    assert prior["tokens_in_expected"] > solo["tokens_in_expected"]


def _dst_scaling(db: Path, task: str) -> None:
    one = compute_forecast(db, task, "team,solo", "m-a", 1, 1)["overall"]
    twice = compute_forecast(db, task, "team,solo", "m-a", 2, 1)["overall"]
    parallel = compute_forecast(db, task, "team,solo", "m-a", 2, 2)["overall"]
    wide = compute_forecast(db, task, "team,solo", "m-a", 2, 64)["overall"]
    assert one["scheduled_runs"] == 2 and twice["scheduled_runs"] == parallel["scheduled_runs"] == 4
    for metric in METRICS:
        for stat in ("expected", "p95"):
            key = f"{metric}_{stat}"
            assert twice[key] == 2 * one[key] == parallel[key] == wide[key]
    for stat in ("expected", "p95"):
        key = f"parallel_wall_seconds_{stat}"
        assert twice[key] >= one[key] and twice[key] >= parallel[key] >= wide[key]
        assert wide[key] == wide["straggler_floor_seconds"] == 14


def _dst_exit(argv: list[str], code: int) -> None:
    try:
        main(argv)
    except SystemExit as exc:
        assert exc.code == code
    else:
        raise AssertionError(f"expected CLI exit {code}")


def _dst_cli(db: Path, root: Path, task: str) -> None:
    flags = ["--db", str(db), "--tasks", task, "--models", "m-a", "--json"]
    before = db.read_bytes()
    expected = canon(compute_forecast(db, task, models="m-a")) + "\n"
    with redirect_stdout(StringIO()) as out:
        _dst_exit(["--help"], 0)
    assert "--concurrency" in out.getvalue() and "--models" in out.getvalue()
    with redirect_stdout(StringIO()) as out:
        assert main(flags) == 0
    assert out.getvalue() == expected
    target = root / "nested" / "forecast.json"
    with redirect_stdout(StringIO()) as out:
        assert main(flags + ["--out", str(target)]) == 0
    assert not out.getvalue() and target.read_text(encoding="utf-8") == expected
    missing = root / "missing.db"
    for argv in (["--db", str(missing)], flags + ["--out", str(db)], flags + ["--repeats", "0"],
                 flags + ["--concurrency", "65"], flags + ["--modes", "bad"], flags + ["--models", "a,,b"],
                 flags + ["--repeats", "1001"], flags + ["--concurrency", "0"], flags + ["--tasks", "bad"]):
        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            _dst_exit(argv, 2)
        assert "error:" in err.getvalue() and not out.getvalue()
    assert db.read_bytes() == before and not missing.exists()
    with redirect_stdout(StringIO()) as out:
        assert main(["--tasks", task, "--json"]) == 0
    assert out.getvalue() == canon(compute_forecast(tasks=task)) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    names = sorted(content.name for content in builder.all_contents() if "solo" in content.modes)
    task, other, absent = names[:3]
    baseline = None
    for seed in range(20261206, 20261210):
        db = root / f"forecast-{seed}.db"
        _seed_dst(db, task, other, seed)
        _dst_estimates(db, task, other, absent)
        _dst_scaling(db, task)
        rendered = canon(compute_forecast(db))
        if baseline is None:
            baseline = rendered
        assert rendered == baseline
    _dst_cli(db, root, task)
    empty = root / "empty.db"
    with closing(sqlite3.connect(empty)) as conn, conn:
        store._init_db(conn)
    assert compute_forecast(empty) == compute_forecast()


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
import random
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder, store
from .rt_common import canon

MAX_COV_RUNS = 100_000
MAX_COV_CELLS = 100_000
CellKey = tuple[str, str, str]
Counts = dict[CellKey, int]
Cell = dict[str, Any]


_SQL = """
SELECT runs.task, runs.mode, seats.model, COUNT(DISTINCT runs.run_key)
FROM runs JOIN seats USING(run_key)
WHERE seats.model IS NOT NULL AND seats.model NOT IN ('', 'unknown')
GROUP BY runs.task, runs.mode, seats.model
ORDER BY runs.task, runs.mode, seats.model LIMIT ?
"""


def _load(db_path: Path) -> tuple[Counts, tuple[str, ...]]:
    assert isinstance(db_path, Path)
    counts: Counts = {}
    models: set[str] = set()
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        total, = conn.execute("SELECT COUNT(*) FROM (SELECT 1 FROM runs LIMIT ?)", (MAX_COV_RUNS + 1,)).fetchone()
        if total > MAX_COV_RUNS:
            raise ValueError(f"coverage exceeds {MAX_COV_RUNS} runs")
        for index, (task, mode, model, count) in enumerate(conn.execute(_SQL, (MAX_COV_CELLS + 1,))):
            if index >= MAX_COV_CELLS:
                raise ValueError(f"coverage exceeds {MAX_COV_CELLS} observed cells")
            assert isinstance(model, str) and model and 0 < count <= total
            models.add(model)
            if task is not None and mode is not None:
                counts[task, mode, model] = count
    return counts, tuple(sorted(models))


def _selection(names: Sequence[str] | None) -> tuple[str, ...] | None:
    if names is None:
        return None
    values = tuple(sorted(set(name.strip() for name in names)))
    if not values or "" in values:
        raise ValueError("model and mode lists must not contain empty names")
    return values


def _task_modes(task: str | None, modes: tuple[str, ...] | None) -> list[tuple[str, str]]:
    contents = builder.all_contents()
    declared = {mode for content in contents for mode in content.modes}
    if modes is not None and (unknown := set(modes) - declared):
        raise ValueError(f"unknown modes: {', '.join(sorted(unknown))}")
    if task is not None and not any(content.name == task for content in contents):
        raise ValueError(f"unknown task: {task}")
    pairs = sorted((content.name, mode) for content in contents for mode in content.modes
                   if (task is None or task == content.name) and (modes is None or mode in modes))
    if not pairs:
        raise ValueError("no declared task/mode pairs match the selection")
    assert len(pairs) == len(set(pairs))
    return pairs


def _cells(pairs: Sequence[tuple[str, str]], models: Sequence[str], counts: Counts, target_runs: int) -> list[Cell]:
    if len(pairs) * len(models) > MAX_COV_CELLS:
        raise ValueError(f"coverage exceeds {MAX_COV_CELLS} requested cells")
    cells: list[Cell] = []
    for task, mode in pairs:
        for model in models:
            actual = counts.get((task, mode, model), 0)
            missing = max(0, target_runs - actual)
            cells.append({"task": task, "mode": mode, "model": model, "actual_runs": actual,
                          "target_runs": target_runs, "missing_runs_needed": missing})
    assert len(cells) == len(pairs) * len(models)
    return cells


def _summary(cells: Sequence[Cell]) -> dict[str, Any]:
    target = sum(cell["target_runs"] for cell in cells)
    missing = sum(cell["missing_runs_needed"] for cell in cells)
    actual = sum(cell["actual_runs"] for cell in cells)
    covered = sum(cell["missing_runs_needed"] == 0 for cell in cells)
    assert 0 <= missing <= target and actual >= target - missing
    return {"cells": len(cells), "covered_cells": covered, "target_runs": target,
            "actual_runs": actual, "missing_runs_needed": missing,
            "coverage_pct": ((target - missing) / target) * 100.0 if target else 0.0}


def _rollup(cells: Sequence[Cell], axis: str, names: Sequence[str]) -> dict[str, dict[str, Any]]:
    assert axis in ("task", "mode", "model")
    groups: dict[str, list[Cell]] = {name: [] for name in names}
    for cell in cells:
        groups[cell[axis]].append(cell)
    return {name: _summary(groups[name]) for name in sorted(groups)}


def build_coverage_matrix(
    db_path: Path, models: Sequence[str] | None = None, modes: Sequence[str] | None = None,
    target_runs: int = 2, task: str | None = None, missing_only: bool = False,
) -> dict[str, Any]:
    assert isinstance(db_path, Path) and type(target_runs) is int
    if target_runs <= 0:
        raise ValueError("--target-runs must be positive")
    selected_models, selected_modes = _selection(models), _selection(modes)
    if selected_models is not None and "unknown" in selected_models:
        raise ValueError("unknown is not a runnable model")
    pairs = _task_modes(task, selected_modes)
    counts, observed_models = _load(db_path)
    selected = observed_models if selected_models is None else selected_models
    tasks = sorted({name for name, _ in pairs})
    mode_names = sorted({mode for _, mode in pairs})
    cells = _cells(pairs, selected, counts, target_runs)
    overall = _summary(cells)
    backlog = [cell for cell in cells if cell["missing_runs_needed"] > 0]
    assert sum(cell["missing_runs_needed"] for cell in backlog) == overall["missing_runs_needed"]
    return {"target_runs": target_runs, "overall": overall, "by_task": _rollup(cells, "task", tasks),
            "by_mode": _rollup(cells, "mode", mode_names), "by_model": _rollup(cells, "model", selected),
            "cells": backlog if missing_only else cells, "backlog": backlog}


def _format_text(report: Mapping[str, Any]) -> str:
    overall = report["overall"]
    lines = [f"Coverage: {overall['coverage_pct']:.2f}% ({overall['covered_cells']}/{overall['cells']} complete cells)",
             f"Runs needed: {overall['missing_runs_needed']} (target {report['target_runs']} per cell)",
             "Coverage counts filled run slots; excess runs do not offset deficits."]
    for axis in ("task", "mode", "model"):
        lines.append(f"\nBy {axis}:")
        for name, summary in report[f"by_{axis}"].items():
            lines.append(f"  {name}: {summary['coverage_pct']:.2f}% ({summary['missing_runs_needed']} needed)")
    lines.extend(("", "Task\tMode\tModel\tActual\tTarget\tNeeded"))
    for cell in report["cells"]:
        lines.append("\t".join(str(cell[key]) for key in
                               ("task", "mode", "model", "actual_runs", "target_runs", "missing_runs_needed")))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites verify coverage-matrix",
        description="Count recorded runs per declared task, mode and model. Each distinct run counts once per model, "
                    "regardless of its reward. Unknown models are not runnable. Coverage counts filled run slots.",
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--models", help="Comma-separated models; default: known models observed in the DB")
    parser.add_argument("--modes", help="Comma-separated modes; default: each task's declared modes")
    parser.add_argument("--target-runs", type=int, default=2)
    parser.add_argument("--task", help="Exact suite name")
    parser.add_argument("--missing-only", action="store_true", help="Show only incomplete cells; keep all rollups")
    parser.add_argument("--strict", action="store_true", help="Exit 1 unless coverage is 100%%")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        assert isinstance(exc.code, int)
        return int(exc.code)
    try:
        report = build_coverage_matrix(
            args.db, args.models.split(",") if args.models is not None else None,
            args.modes.split(",") if args.modes is not None else None,
            args.target_runs, args.task, args.missing_only,
        )
        text = canon(report) if args.json else _format_text(report)
        if args.out is None:
            print(text)
        else:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite --db")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.print_usage(sys.stderr)
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 2
    return int(args.strict and report["overall"]["coverage_pct"] < 100.0)


def _seed_db(db: Path, seed: int, complete: bool) -> tuple[tuple[str, str], tuple[str, str]]:
    rng = random.Random(seed)
    pairs = _task_modes(None, None)
    first, second = pairs[:2]
    plan: list[tuple[str, str, tuple[str | None, ...]]] = [
        (task, mode, (model, model)) for task, mode in pairs for model in ("m-a", "m-b") for _ in range(2)
    ]
    if not complete:
        plan.remove((*first, ("m-a", "m-a")))
        plan.remove((*second, ("m-b", "m-b")))
        plan.remove((*second, ("m-b", "m-b")))
    plan.append((*first, ("m-b", "m-b")))
    plan.remove((*first, ("m-a", "m-a")))
    plan.remove((*first, ("m-b", "m-b")))
    plan.append((*first, ("m-a", "m-b")))
    plan.append(("not-a-suite", "team", ("m-a", "m-b")))
    plan.extend([(*first, ()), (*first, ("unknown", None))])
    rng.shuffle(plan)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, models) in enumerate(plan):
            key = f"{rng.randrange(16**12):012x}-{index}"
            conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)",
                         (key, task, mode, rng.choice((0, 1, None))))
            conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)",
                             [(key, str(seat), model) for seat, model in enumerate(models)])
        conn.execute("INSERT INTO seats(run_key,seat,model) VALUES ('orphan','0','m-orphan')")
    return first, second


def _dst_report(db: Path, first: tuple[str, str], second: tuple[str, str]) -> dict[str, Any]:
    report = build_coverage_matrix(db)
    total = len(_task_modes(None, None)) * 2
    assert report["overall"] == {"cells": total, "covered_cells": total - 2, "target_runs": total * 2,
                                 "actual_runs": total * 2 - 2, "missing_runs_needed": 3,
                                 "coverage_pct": ((total * 2 - 3) / (total * 2)) * 100.0}
    assert report["backlog"] == [
        {"task": first[0], "mode": first[1], "model": "m-a", "actual_runs": 1,
         "target_runs": 2, "missing_runs_needed": 1},
        {"task": second[0], "mode": second[1], "model": "m-b", "actual_runs": 0,
         "target_runs": 2, "missing_runs_needed": 2},
    ]
    assert set(report["by_model"]) == {"m-a", "m-b"}
    for axis in ("task", "mode", "model"):
        summaries = report[f"by_{axis}"].values()
        assert sum(summary["missing_runs_needed"] for summary in summaries) == 3
        assert sum(summary["target_runs"] for summary in summaries) == total * 2
    assert report["by_model"]["m-a"]["missing_runs_needed"] == 1
    assert report["by_model"]["m-b"]["missing_runs_needed"] == 2
    filtered = build_coverage_matrix(db, ["m-c", " m-a", "m-a"], [first[1]], task=first[0])
    assert filtered["overall"]["coverage_pct"] == 25.0
    assert [cell["actual_runs"] for cell in filtered["cells"]] == [1, 0]
    return report


def _dst_cli(db: Path, full: Path, report: Mapping[str, Any]) -> None:
    base = ["--db", str(db), "--json"]
    with redirect_stdout(StringIO()) as out:
        assert main([*base, "--strict"]) == 1
    assert out.getvalue() == canon(report) + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main([*base, "--missing-only"]) == 0
    assert out.getvalue() == canon({**report, "cells": report["backlog"]}) + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(full), "--strict", "--json"]) == 0
    assert out.getvalue() == canon(build_coverage_matrix(full)) + "\n"
    target = db.parent / "nested" / "coverage.json"
    with redirect_stdout(StringIO()) as out:
        assert main([*base, "--out", str(target)]) == 0
    assert not out.getvalue() and target.read_text(encoding="utf-8") == canon(report) + "\n"
    with redirect_stdout(StringIO()) as out:
        cell = report["backlog"][0]
        assert main([*base, "--task", cell["task"], "--models", cell["model"],
                     "--modes", cell["mode"], "--target-runs", "1", "--strict"]) == 0
    assert '"coverage_pct":100.0' in out.getvalue()
    with redirect_stdout(StringIO()) as out:
        assert main(["--help"]) == 0
    assert all(flag in out.getvalue() for flag in ("--db", "--models", "--missing-only", "--target-runs"))
    absent = db.parent / "absent.db"
    for args in (["--db", str(absent)], [], [*base, "--target-runs", "0"],
                 [*base, "--target-runs", "-1"], [*base, "--out", str(db)]):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            assert main(args) == 2
        assert not out.getvalue() and "error:" in err.getvalue()
    assert not absent.exists()
    assert canon(build_coverage_matrix(db)) == canon(report)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    partial_db, full_db = root / "partial.db", root / "full.db"
    first, second = _seed_db(partial_db, 20261206, False)
    _seed_db(full_db, 20261206, True)
    report = _dst_report(partial_db, first, second)
    assert build_coverage_matrix(full_db)["overall"]["coverage_pct"] == 100.0
    assert not build_coverage_matrix(full_db)["backlog"]
    for seed in range(20261207, 20261210):
        shuffled = root / f"shuffled-{seed}.db"
        _seed_db(shuffled, seed, False)
        assert canon(build_coverage_matrix(shuffled)) == canon(report)
    empty_db = root / "empty.db"
    empty_db.unlink(missing_ok=True)
    with closing(sqlite3.connect(empty_db)) as conn, conn:
        store._init_db(conn)
    assert build_coverage_matrix(empty_db)["overall"]["coverage_pct"] == 0.0
    empty_report = build_coverage_matrix(empty_db, ["m-new"])
    assert len(empty_report["backlog"]) == len(_task_modes(None, None))
    assert empty_report["overall"]["missing_runs_needed"] == 2 * len(empty_report["cells"])
    _dst_cli(partial_db, full_db, report)


if __name__ == "__main__":
    raise SystemExit(main())

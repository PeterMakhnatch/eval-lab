from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_MATRIX_ROWS = 200_000
MAX_RANKED_MD = 10
Sample = tuple[float | None, float | None, int]
Cells = dict[tuple[str, str], list[Sample]]
_RUN_TOKENS = "COALESCE(runs.tokens_in,0)+COALESCE(runs.tokens_out,0)"
_SQL = (
    "SELECT runs.run_key, COALESCE(runs.task,'unknown'), COALESCE(runs.mode,'unknown'), "
    f"COALESCE(seats.model,'unknown'), runs.reward, runs.wall_seconds, {_RUN_TOKENS}, "
    f"CASE WHEN COUNT(seats.run_key)=0 THEN {_RUN_TOKENS} "
    "ELSE COALESCE(SUM(seats.tokens_in),0)+COALESCE(SUM(seats.tokens_out),0) END "
    "FROM runs LEFT JOIN seats ON seats.run_key=runs.run_key "
    "WHERE (:mode IS NULL OR COALESCE(runs.mode,'unknown')=:mode) "
    "AND (:model IS NULL OR COALESCE(seats.model,'unknown')=:model) "
    "GROUP BY runs.run_key, COALESCE(seats.model,'unknown') ORDER BY 1, 4 LIMIT :limit"
)
_AXES = (("modes", "Mode"), ("models", "Model"))
_COUNTS = ("runs", "passed", "unmeasured")


def _load(db_path: Path, mode_filter: str | None, model_filter: str | None, max_rows: int) -> tuple[Cells, Cells]:
    assert 0 < max_rows <= MAX_MATRIX_ROWS
    by_mode: Cells = {}
    by_model: Cells = {}
    previous: str | None = None
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(_SQL, {"mode": mode_filter, "model": model_filter, "limit": max_rows + 1})
        for index, (key, task, mode, model, reward, wall, run_tokens, model_tokens) in enumerate(rows):
            if index >= max_rows:
                raise ValueError(f"matrix exceeds {max_rows} rows; restrict --mode or --model")
            assert isinstance(key, str) and (previous is None or key >= previous)
            assert all(isinstance(name, str) and name for name in (task, mode, model))
            assert type(run_tokens) is int and type(model_tokens) is int and min(run_tokens, model_tokens) >= 0
            assert (reward is None or math.isfinite(reward)) and (wall is None or (math.isfinite(wall) and wall >= 0))
            if key != previous:
                by_mode.setdefault((task, mode), []).append((reward, wall, run_tokens))
            by_model.setdefault((task, model), []).append((reward, wall, model_tokens))
            previous = key
    return by_mode, by_model


def _metrics(samples: Sequence[Sample]) -> dict[str, Any]:
    measured = [sample for sample in samples if sample[0] is not None]
    runs = len(measured)
    passed = sum(reward == 1 for reward, _, _ in measured)
    walls = [wall for _, wall, _ in measured if wall is not None]
    tokens = sum(tokens for _, _, tokens in measured)
    assert 0 <= passed <= runs <= len(samples) <= MAX_MATRIX_ROWS and tokens >= 0
    return {
        "runs": runs, "passed": passed, "pass_rate": passed / runs if runs else None,
        "median_wall_s": float(statistics.median(walls)) if walls else None,
        "mean_tokens": tokens / runs if runs else None, "unmeasured": len(samples) - runs,
    }


def _rollup(cells: Cells, part: int) -> dict[str, dict[str, Any]]:
    assert part in (0, 1)
    grouped: dict[str, list[Sample]] = {}
    for pair, samples in cells.items():
        grouped.setdefault(pair[part], []).extend(samples)
    return {name: _metrics(grouped[name]) for name in sorted(grouped)}


def _axis(cells: Cells) -> dict[str, Any]:
    grid: dict[str, dict[str, Any]] = {}
    for (task, column), samples in sorted(cells.items()):
        grid.setdefault(task, {})[column] = _metrics(samples)
    return {"columns": _rollup(cells, 1), "cells": grid}


def _rank(rollup: Mapping[str, Mapping[str, Any]], sign: float) -> list[str]:
    assert sign in (1.0, -1.0)
    measured = [name for name, row in rollup.items() if row["runs"] > 0]
    return sorted(measured, key=lambda name: (sign * rollup[name]["pass_rate"], -rollup[name]["runs"], name))


def _check(report: Mapping[str, Any]) -> None:
    tasks, overall = report["tasks"], report["overall"]
    assert overall["runs"] + overall["unmeasured"] <= MAX_MATRIX_ROWS
    for key, field in ((key, field) for key, _ in _AXES for field in _COUNTS):
        columns, grid = report[key]["columns"], report[key]["cells"]
        assert list(columns) == sorted(columns) and list(grid) == sorted(tasks)
        totals = dict.fromkeys(columns, 0)
        for task, row in grid.items():
            assert row and set(row) <= set(columns)
            for column, cell in row.items():
                totals[column] += cell[field]
            across = sum(cell[field] for cell in row.values())
            assert across == tasks[task][field] if key == "modes" else across >= tasks[task][field]
        assert all(totals[column] == columns[column][field] for column in columns)
        assert sum(row[field] for row in tasks.values()) == overall[field]
    ranked = ((report["hardest_tasks"], tasks, 1.0), (report["strongest_models"], report["models"]["columns"], -1.0))
    for names, rollup, sign in ranked:
        rates = [sign * rollup[name]["pass_rate"] for name in names]
        assert rates == sorted(rates) and all(0.0 <= abs(rate) <= 1.0 for rate in rates)
        assert sorted(names) == sorted(name for name, row in rollup.items() if row["runs"] > 0)


def build_matrix(db_path: Path, mode_filter: str | None = None, model_filter: str | None = None) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    for name, value in (("mode_filter", mode_filter), ("model_filter", model_filter)):
        assert value is None or isinstance(value, str)
        if value == "":
            raise ValueError(f"{name} must not be empty")
    by_mode, by_model = _load(db_path, mode_filter, model_filter, MAX_MATRIX_ROWS)
    tasks, models = _rollup(by_mode, 0), _axis(by_model)
    report = {
        "mode_filter": mode_filter, "model_filter": model_filter, "tasks": tasks,
        "overall": _metrics([sample for samples in by_mode.values() for sample in samples]),
        "modes": _axis(by_mode), "models": models,
        "hardest_tasks": _rank(tasks, 1.0), "strongest_models": _rank(models["columns"], -1.0),
    }
    _check(report)
    return report


def _cell(text: str) -> str:
    return escape(text).replace("\\", "&#92;").replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _cell_md(row: Mapping[str, Any] | None) -> str:
    if row is None or row["runs"] + row["unmeasured"] == 0:
        return "—"
    wall = "—" if row["median_wall_s"] is None else f'{row["median_wall_s"]:.2f}'
    measured = f'{row["passed"]}/{row["runs"]} {row["pass_rate"]:.1%} · {wall} s · {row["mean_tokens"]:.1f} tok' if row["runs"] else ""
    pending = f'unmeasured {row["unmeasured"]}' if row["unmeasured"] else ""
    return " · ".join(part for part in (measured, pending) if part)


def _axis_md(title: str, axis: Mapping[str, Any], report: Mapping[str, Any]) -> list[str]:
    names = sorted(axis["columns"])
    header = "| Task | " + "".join(f"{_cell(name)} | " for name in names) + "All |"
    lines = ["", f"## Task x {title.lower()}", "", header, "| --- |" + " ---: |" * (len(names) + 1)]
    for task in sorted(axis["cells"]):
        row = axis["cells"][task]
        cells = [_cell_md(row.get(name)) for name in names] + [_cell_md(report["tasks"][task])]
        lines.append(f"| `{_cell(task)}` | " + " | ".join(cells) + " |")
    totals = [_cell_md(axis["columns"][name]) for name in names] + [_cell_md(report["overall"])]
    lines.append("| **All** | " + " | ".join(totals) + " |" if axis["cells"] else "| none | — |")
    return lines


def _rank_md(heading: str, label: str, names: Sequence[str], rollup: Mapping[str, Mapping[str, Any]]) -> list[str]:
    lines = ["", f"## {heading}", "", f"| Rank | {label} | Result |", "| ---: | --- | ---: |"]
    for rank, name in enumerate(names[:MAX_RANKED_MD], 1):
        lines.append(f"| {rank} | `{_cell(name)}` | {_cell_md(rollup[name])} |")
    if not names:
        lines.append("| — | none | — |")
    return lines


def format_matrix_md(report: Mapping[str, Any]) -> str:
    overall, mode, model = report["overall"], report["mode_filter"], report["model_filter"]
    lines = [
        "# Task x mode and model matrix", "",
        f"Mode filter: {_cell(mode) if mode else 'all modes'}; model filter: {_cell(model) if model else 'all models'}.",
        f'Tasks: {len(report["tasks"])}; measured runs: {overall["runs"]}; unmeasured runs: {overall["unmeasured"]}.',
    ]
    for key, title in _AXES:
        lines.extend(_axis_md(title, report[key], report))
    lines.extend(_rank_md("Hardest tasks", "Task", report["hardest_tasks"], report["tasks"]))
    lines.extend(_rank_md("Strongest models", "Model", report["strongest_models"], report["models"]["columns"]))
    lines.extend([
        "", "A cell shows passed/measured runs, pass rate, median wall seconds and mean tokens for each measured run.",
        "A run without a reward is unmeasured and no metric includes it. Undefined values show as —.",
        "A model cell counts each run in which the model has at least 1 seat, with the tokens of its own seats. "
        "A run with no seat row counts under the model unknown with the tokens of the run.",
        "With a model filter, the mode cells count the complete runs that include the model.",
        f"Rankings order by pass rate, then by more measured runs, then by name, and show at most {MAX_RANKED_MD} rows.",
    ])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify matrix")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--mode")
    parser.add_argument("--model")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = build_matrix(args.db, args.mode, args.model)
        text = canon(report) if args.json else format_matrix_md(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return 0


_DST_PLAN: tuple[tuple[str, str | None, tuple[int | None, ...], float, tuple[tuple[str | None, int], ...]], ...] = (
    ("alpha", "solo", (1, 1, 0, 1), 10.0, (("m-a", 100),)),
    ("alpha", "team", (1, 0), 20.0, (("m-a", 30), ("m-a", 30), ("m-b", 40))),
    ("beta", "solo", (0, 0), 30.0, (("m-b", 50),)),
    ("beta", "team", (1, None), 40.0, (("m-a", 30), (None, 10))),
    ("gamma", "team", (0,), 5.0, ()),
    ("delta", None, (None,), 1.0, (("m-c", 7),)),
)


def _seed_db(db: Path, seed: int, populate: bool = True) -> None:
    rng = random.Random(seed)
    plan = [(task, mode, reward, wall, seats) for task, mode, rewards, wall, seats in _DST_PLAN for reward in rewards]
    rng.shuffle(plan)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, reward, wall, seats) in enumerate(plan if populate else ()):
            key = f"run-{rng.randrange(16**12):012x}-{index}"
            total = sum(tokens for _, tokens in seats) if seats else 8
            splits = [(model, rng.randint(0, tokens), tokens) for model, tokens in seats]
            conn.executemany(
                "INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)",
                [(key, f"seat{seat}", model, part, tokens - part) for seat, (model, part, tokens) in enumerate(splits)],
            )
            tokens_in = rng.randint(0, total)
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,wall_seconds,tokens_in,tokens_out) VALUES (?,?,?,?,?,?,?,?)",
                (key, key, task, mode, reward, wall, tokens_in, total - tokens_in),
            )


def _row(runs: int, passed: int, wall: float | None, tokens: float | None, unmeasured: int = 0) -> dict[str, Any]:
    rate = passed / runs if runs else None
    return {"runs": runs, "passed": passed, "pass_rate": rate, "median_wall_s": wall, "mean_tokens": tokens, "unmeasured": unmeasured}


def _raised(error: type[BaseException], call: Callable[[], object]) -> BaseException:
    try:
        call()
    except error as exc:
        return exc
    raise AssertionError("invalid input accepted")


def _dst_full(report: Mapping[str, Any]) -> None:
    modes, models, pending = report["modes"], report["models"], _row(0, 0, None, None, 1)
    assert report["overall"] == _row(10, 5, 15.0, 74.8, 2)
    alpha, beta, gamma = _row(6, 4, 10.0, 100.0), _row(3, 1, 30.0, 140 / 3, 1), _row(1, 0, 5.0, 8.0)
    assert report["tasks"] == {"alpha": alpha, "beta": beta, "delta": pending, "gamma": gamma}
    assert modes["columns"] == {"solo": _row(6, 3, 10.0, 500 / 6), "team": _row(4, 2, 20.0, 62.0, 1), "unknown": pending}
    assert modes["cells"]["alpha"] == {"solo": _row(4, 3, 10.0, 100.0), "team": _row(2, 1, 20.0, 100.0)}
    assert modes["cells"]["beta"] == {"solo": _row(2, 0, 30.0, 50.0), "team": _row(1, 1, 40.0, 40.0, 1)}
    assert modes["cells"]["delta"] == {"unknown": pending} and models["cells"]["gamma"] == {"unknown": gamma}
    m_a, m_b, unknown = _row(7, 5, 10.0, 550 / 7, 1), _row(4, 1, 25.0, 45.0), _row(2, 1, 22.5, 9.0, 1)
    assert models["columns"] == {"m-a": m_a, "m-b": m_b, "m-c": pending, "unknown": unknown}
    assert models["cells"]["alpha"] == {"m-a": _row(6, 4, 10.0, 520 / 6), "m-b": _row(2, 1, 20.0, 40.0)}
    assert models["cells"]["beta"]["unknown"] == _row(1, 1, 40.0, 10.0, 1)
    assert report["hardest_tasks"] == ["gamma", "beta", "alpha"]
    assert report["strongest_models"] == ["m-a", "unknown", "m-b"]


def _dst_filters(db: Path, empty_db: Path) -> None:
    team = build_matrix(db, mode_filter="team")
    assert list(team["tasks"]) == ["alpha", "beta", "gamma"] and list(team["modes"]["columns"]) == ["team"]
    assert team["overall"] == _row(4, 2, 20.0, 62.0, 1) and team["models"]["columns"]["m-a"] == _row(3, 2, 20.0, 50.0, 1)
    only_b = build_matrix(db, model_filter="m-b")
    assert only_b["tasks"] == {"alpha": _row(2, 1, 20.0, 100.0), "beta": _row(2, 0, 30.0, 50.0)}
    assert only_b["models"]["cells"]["alpha"] == {"m-b": _row(2, 1, 20.0, 40.0)}
    assert only_b["hardest_tasks"] == ["beta", "alpha"] and only_b["strongest_models"] == ["m-b"]
    seatless = build_matrix(db, model_filter="unknown")
    assert seatless["tasks"] == {"beta": _row(1, 1, 40.0, 40.0, 1), "gamma": _row(1, 0, 5.0, 8.0)}
    both = build_matrix(db, "solo", "m-b")
    assert both["modes"]["cells"]["beta"]["solo"] == both["models"]["cells"]["beta"]["m-b"] == _row(2, 0, 30.0, 50.0)
    assert list(both["tasks"]) == ["beta"] and list(both["models"]["columns"]) == ["m-b"]
    pending = build_matrix(db, mode_filter="unknown")
    assert list(pending["tasks"]) == ["delta"] and pending["hardest_tasks"] == [] == pending["strongest_models"]
    assert "| `delta` | unmeasured 1 | unmeasured 1 |" in format_matrix_md(pending)
    for path, mode in ((db, "missing"), (empty_db, None)):
        empty = build_matrix(path, mode)
        assert empty["tasks"] == {} and empty["overall"] == _row(0, 0, None, None)
        assert empty["modes"] == empty["models"] == {"columns": {}, "cells": {}}
        rendered = format_matrix_md(empty)
        assert rendered.count("\n| none | — |\n") == 2 and rendered.count("| — | none | — |") == 2
    for mode_filter, model_filter in (("", None), (None, ""), ("", "m-a")):
        _raised(ValueError, partial(build_matrix, db, mode_filter, model_filter))
    assert sum(map(len, _load(db, None, None, 16)[1].values())) == 16
    assert "exceeds 15 rows" in str(_raised(ValueError, partial(_load, db, None, None, 15)))


def _dst_cli(db: Path, report: Mapping[str, Any], rendered: str) -> None:
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db)]) == 0
    assert out.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--json"]) == 0
    assert out.getvalue() == canon(report) + "\n"
    target = db.parent / "nested" / "matrix.json"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--json", "--mode", "team", "--model", "m-a", "--out", str(target)]) == 0
        assert main(["--db", str(db), "--out", str(db.parent / "matrix.md")]) == 0
    assert out.getvalue() == "" and (db.parent / "matrix.md").read_text(encoding="utf-8") == rendered + "\n"
    assert target.read_text(encoding="utf-8") == canon(build_matrix(db, "team", "m-a")) + "\n"
    invalid = (
        ["--db", str(db.parent / "absent.db")], ["--db", str(db), "--mode", ""], ["--db", str(db), "--model", ""],
        ["--db", str(db), "--out", str(db.parent)], ["--db", str(db), "--axis", "mode"], ["--json"],
    )
    for argv in invalid:
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()) as out:
            assert _raised(SystemExit, partial(main, argv)).args == (2,) and out.getvalue() == ""


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db, empty_db = root / "matrix.db", root / "matrix-empty.db"
    _seed_db(db, 20261206)
    _seed_db(empty_db, 20261206, populate=False)
    report = build_matrix(db)
    _dst_full(report)
    for seed in range(20261207, 20261210):
        shuffled = root / f"matrix-{seed}.db"
        _seed_db(shuffled, seed)
        assert canon(build_matrix(shuffled)) == canon(report)
    _dst_filters(db, empty_db)
    rendered = format_matrix_md(report)
    assert rendered.startswith("# Task x mode and model matrix\n") and chr(92) + "$" not in rendered
    assert "| Task | solo | team | unknown | All |" in rendered and "| Task | m-a | m-b | m-c | unknown | All |" in rendered
    assert "| `alpha` | 3/4 75.0% · 10.00 s · 100.0 tok | 1/2 50.0% · 20.00 s · 100.0 tok | — | 4/6 66.7% · " in rendered
    assert "| **All** | 3/6 50.0% · 10.00 s · 83.3 tok | 2/4 50.0% · 20.00 s · 62.0 tok · unmeasured 1 | unmeasured 1 |" in rendered
    assert "| 1 | `gamma` | 0/1 0.0% · 5.00 s · 8.0 tok |" in rendered
    assert "| 1 | `m-a` | 5/7 71.4% · 10.00 s · 78.6 tok · unmeasured 1 |" in rendered
    assert "| 3 | `m-b` | 1/4 25.0% · 25.00 s · 45.0 tok |" in rendered
    _dst_cli(db, report, rendered)


if __name__ == "__main__":
    raise SystemExit(main())

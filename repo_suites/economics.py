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
from .compare import _cell, _number
from .rt_common import canon

KINDS = ("both", "mode", "model")
MAX_RUNS = 100_000
MAX_CONFIGS = 1_000
Run = tuple[float | None, float | None, int]
Key = tuple[float, float, float]
_MODE_SQL = (
    "SELECT COALESCE(mode,'unknown'), reward, wall_seconds, COALESCE(tokens_in,0)+COALESCE(tokens_out,0) "
    "FROM runs WHERE (? IS NULL OR task=?) LIMIT ?"
)
_MODEL_SQL = (
    "SELECT COALESCE(seats.model,'unknown'), runs.reward, runs.wall_seconds, "
    "COALESCE(SUM(seats.tokens_in),0)+COALESCE(SUM(seats.tokens_out),0) "
    "FROM seats JOIN runs USING(run_key) WHERE (? IS NULL OR runs.task=?) "
    "GROUP BY run_key, COALESCE(seats.model,'unknown') LIMIT ?"
)
_SECTIONS = (("modes", "Mode"), ("models", "Model"))


def _load(conn: sqlite3.Connection, sql: str, task_filter: str | None) -> dict[str, list[Run]]:
    grouped: dict[str, list[Run]] = {}
    rows = conn.execute(sql, (task_filter, task_filter, MAX_RUNS + 1))
    for index, (name, reward, wall, tokens) in enumerate(rows):
        if index >= MAX_RUNS:
            raise ValueError(f"economics exceeds {MAX_RUNS} runs; restrict --task")
        assert isinstance(name, str) and name
        assert type(tokens) is int and tokens >= 0
        assert reward is None or math.isfinite(reward)
        assert wall is None or (math.isfinite(wall) and wall >= 0)
        grouped.setdefault(name, []).append((reward, wall, tokens))
        if len(grouped) > MAX_CONFIGS:
            raise ValueError(f"economics exceeds {MAX_CONFIGS} configs; restrict --task")
    return grouped


def _metrics(runs: Sequence[Run]) -> dict[str, Any]:
    measured = [run for run in runs if run[0] is not None]
    count = len(measured)
    passed = sum(reward == 1 for reward, _, _ in measured)
    walls = [wall for _, wall, _ in measured if wall is not None]
    tokens = sum(tokens for _, _, tokens in measured)
    assert 0 <= passed <= count <= len(runs) and tokens >= 0
    return {
        "run_count": count,
        "passed": passed,
        "pass_rate": passed / count if count else None,
        "median_sec": statistics.median(walls) if walls else None,
        "tokens_total": tokens,
        "tokens_per_pass": tokens / passed if passed else None,
        "unmeasured_runs": len(runs) - count,
    }


def _key(metrics: Mapping[str, Any]) -> Key:
    assert metrics["pass_rate"] is not None
    tokens = metrics["tokens_per_pass"]
    seconds = metrics["median_sec"]
    return (
        float(metrics["pass_rate"]),
        math.inf if tokens is None else float(tokens),
        math.inf if seconds is None else float(seconds),
    )


def _dominates(a: Key, b: Key) -> bool:
    no_worse = a[0] >= b[0] and a[1] <= b[1] and a[2] <= b[2]
    return no_worse and (a[0] > b[0] or a[1] < b[1] or a[2] < b[2])


def _mark_frontier(configs: dict[str, dict[str, Any]]) -> list[str]:
    names = sorted(configs)
    keys = {name: _key(configs[name]) for name in names}
    for name in names:
        beaten_by = [other for other in names if other != name and _dominates(keys[other], keys[name])]
        configs[name]["dominated"] = bool(beaten_by)
        configs[name]["dominated_by"] = beaten_by
    return [name for name in names if not configs[name]["dominated"]]


def _check_section(section: Mapping[str, Any]) -> None:
    configs = section["configs"]
    frontier = section["pareto_frontier"]
    assert bool(frontier) == bool(configs)
    assert frontier == sorted(frontier) and set(frontier) <= set(configs)
    for name, row in configs.items():
        assert row["run_count"] > 0 and 0.0 <= row["pass_rate"] <= 1.0
        assert name not in row["dominated_by"] and set(row["dominated_by"]) <= set(configs)
        assert row["dominated"] == bool(row["dominated_by"]) == (name not in frontier)
    assert not set(section["unmeasured_only"]) & set(configs)


def _section(grouped: Mapping[str, Sequence[Run]]) -> dict[str, Any]:
    names = sorted(grouped)
    metrics = {name: _metrics(grouped[name]) for name in names}
    configs = {name: row for name, row in metrics.items() if row["run_count"] > 0}
    frontier = _mark_frontier(configs)
    section = {
        "config_count": len(configs),
        "configs": configs,
        "pareto_frontier": frontier,
        "unmeasured_only": [name for name in names if metrics[name]["run_count"] == 0],
    }
    _check_section(section)
    return section


def compute_economics(db_path: Path, kind: str = "both", task_filter: str | None = None) -> dict[str, Any]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    assert task_filter is None or isinstance(task_filter, str)
    report: dict[str, Any] = {"kind": kind, "task_filter": task_filter}
    with closing(store._readonly(db_path)) as conn:
        if kind in ("both", "mode"):
            report["modes"] = _section(_load(conn, _MODE_SQL, task_filter))
        if kind in ("both", "model"):
            report["models"] = _section(_load(conn, _MODEL_SQL, task_filter))
    assert ("modes" in report) == (kind != "model") and ("models" in report) == (kind != "mode")
    return report


def _row_md(name: str, row: Mapping[str, Any]) -> str:
    cells = [
        _cell(name),
        f'{row["passed"]}/{row["run_count"]}',
        _number(row["pass_rate"], ".1%"),
        _number(row["median_sec"], ".2f"),
        str(row["tokens_total"]),
        _number(row["tokens_per_pass"], ".1f"),
        "dominated" if row["dominated"] else "frontier",
        ", ".join(map(_cell, row["dominated_by"])) or "—",
    ]
    return "| " + " | ".join(cells) + " |"


def _section_md(title: str, section: Mapping[str, Any]) -> list[str]:
    frontier = ", ".join(map(_cell, section["pareto_frontier"])) or "none"
    lines = [
        "", f"## {title} efficiency frontier", "",
        f"Pareto frontier: {frontier}", "",
        f"| {title} | Pass | Pass rate | Median s | Tokens | Tokens/pass | Pareto | Dominated by |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    lines.extend(_row_md(name, row) for name, row in section["configs"].items())
    if not section["configs"]:
        lines.append("| none | — | — | — | — | — | — | — |")
    lines.extend(["", f'Unmeasured-only configs: {", ".join(map(_cell, section["unmeasured_only"])) or "none"}'])
    return lines


def format_economics_md(report: Mapping[str, Any]) -> str:
    task = report["task_filter"]
    lines = ["# Efficiency frontiers", "", f"Task filter: {_cell(task) if task else 'all tasks'}"]
    for key, title in _SECTIONS:
        if key in report:
            lines.extend(_section_md(title, report[key]))
    lines.extend([
        "",
        "A config is dominated when another config has no lower pass rate, no higher tokens/pass and no higher "
        "median seconds, and is strictly better on at least one of them.",
        "Undefined tokens/pass or median seconds rank as worst. Unmeasured runs are excluded. Undefined metrics show as —.",
    ])
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify econ")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--kind", choices=KINDS, default="both")
    parser.add_argument("--task")
    parser.add_argument("--markdown", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.task == "":
        parser.error("--task must not be empty")
    try:
        report = compute_economics(args.db, args.kind, args.task)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(format_economics_md(report) if args.markdown else canon(report))
    return 0


_DST_PLAN: tuple[tuple[str, str, tuple[int | None, ...], float, tuple[tuple[str | None, int], ...]], ...] = (
    ("solo", "x", (1, 1, 0, 1), 10.0, (("m-a", 100),)),
    ("team", "x", (1, 0, 0, 1), 20.0, (("m-b", 100), ("m-b", 100))),
    ("fast", "x", (1, 0), 5.0, (("m-c", 50),)),
    ("zero", "y", (0, 0), 30.0, ((None, 10),)),
    ("pending", "y", (None,), 1.0, (("m-a", 7),)),
)


def _seed_db(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    plan = [(mode, task, reward, wall, seats) for mode, task, rewards, wall, seats in _DST_PLAN for reward in rewards]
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


def _dst_full(report: Mapping[str, Any]) -> None:
    modes, models = report["modes"], report["models"]
    assert modes["pareto_frontier"] == ["fast", "solo"] and modes["unmeasured_only"] == ["pending"]
    assert modes["configs"]["team"]["dominated_by"] == ["fast", "solo"]
    assert modes["configs"]["zero"]["dominated_by"] == ["fast", "solo", "team"]
    solo = modes["configs"]["solo"]
    assert solo["passed"] == 3 and solo["run_count"] == 4 and solo["pass_rate"] == 0.75
    assert math.isclose(solo["tokens_per_pass"], 400 / 3) and solo["median_sec"] == 10.0
    zero = modes["configs"]["zero"]
    assert zero["tokens_total"] == 20 and zero["tokens_per_pass"] is None and zero["pass_rate"] == 0.0
    assert models["pareto_frontier"] == ["m-a", "m-c"] and models["unmeasured_only"] == []
    assert models["configs"]["m-b"]["run_count"] == 4 and models["configs"]["m-b"]["tokens_total"] == 800
    assert models["configs"]["m-b"]["dominated_by"] == ["m-a", "m-c"]
    assert models["configs"]["m-a"]["unmeasured_runs"] == 1 and models["configs"]["m-a"]["tokens_total"] == 400
    assert models["configs"]["unknown"]["dominated_by"] == ["m-a", "m-b", "m-c"]


def _dst_filters(db: Path) -> None:
    only_y = compute_economics(db, "both", "y")
    assert only_y["modes"]["pareto_frontier"] == ["zero"] and only_y["modes"]["unmeasured_only"] == ["pending"]
    assert only_y["modes"]["configs"]["zero"]["tokens_per_pass"] is None
    assert only_y["models"]["pareto_frontier"] == ["unknown"] and only_y["models"]["unmeasured_only"] == ["m-a"]
    empty = compute_economics(db, "mode", "missing")
    assert "models" not in empty and empty["modes"]["configs"] == {} and empty["modes"]["pareto_frontier"] == []
    assert "modes" not in compute_economics(db, "model")
    assert "| none |" in format_economics_md(empty)
    try:
        compute_economics(db, "cost")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid kind accepted")


def _dst_cli(db: Path, rendered: str) -> None:
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--markdown"]) == 0
    assert out.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--kind", "mode", "--task", "x"]) == 0
    assert out.getvalue() == canon(compute_economics(db, "mode", "x")) + "\n"
    with redirect_stderr(StringIO()):
        try:
            main(["--db", str(db.parent / "absent.db")])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("missing database accepted")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert _dominates((1.0, 1.0, 1.0), (1.0, 1.0, 2.0)) and not _dominates((1.0, 1.0, 1.0), (1.0, 1.0, 1.0))
    assert not _dominates((0.5, 1.0, 1.0), (1.0, 2.0, 2.0)) and _dominates((0.0, 1.0, 1.0), (0.0, math.inf, 1.0))
    db = root / "economics.db"
    _seed_db(db, 20261206)
    report = compute_economics(db)
    _dst_full(report)
    for seed in range(20261207, 20261210):
        shuffled = root / f"economics-{seed}.db"
        _seed_db(shuffled, seed)
        assert canon(compute_economics(shuffled)) == canon(report)
    _dst_filters(db)
    rendered = format_economics_md(report)
    assert "| Mode | Pass |" in rendered and "| Model | Pass |" in rendered
    assert "| team | 2/4 | 50.0% | 20.00 | 800 | 400.0 | dominated | fast, solo |" in rendered
    assert "| fast | 1/2 | 50.0% | 5.00 | 100 | 100.0 | frontier | — |" in rendered
    assert "Pareto frontier: fast, solo" in rendered and chr(92) + "$" not in rendered
    _dst_cli(db, rendered)


if __name__ == "__main__":
    raise SystemExit(main())

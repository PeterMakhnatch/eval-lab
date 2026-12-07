from __future__ import annotations

import argparse
import math
import random
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 100_000
MAX_RUN_MODELS = 1_000_000
MAX_MODELS = 10_000
DEFAULT_BY = "task-mode"
DEFAULT_GROUP_FRACTION = 0.27
DEFAULT_MIN_DISCRIMINATION = 0.2
DEFAULT_MIN_EXAMINEES = 4
DEFAULT_MIN_RUNS = 1
GRANULARITIES = ("task-mode", "task")

Item = tuple[str, str]
Tally = tuple[int, int]
Run = tuple[Item, bool]
Execute = Callable[[str, Mapping[str, Any]], Iterable[Sequence[Any]]]

_RUNS_SQL = """
    SELECT run_key, COALESCE(task,'unknown'), COALESCE(mode,'unknown'), reward=1
    FROM runs
    WHERE reward IS NOT NULL AND (:mode IS NULL OR COALESCE(mode,'unknown')=:mode)
    ORDER BY run_key LIMIT :limit
"""
_RUN_MODELS_SQL = """
    SELECT DISTINCT runs.run_key, COALESCE(seats.model,'unknown')
    FROM runs JOIN seats USING(run_key)
    WHERE runs.reward IS NOT NULL AND (:mode IS NULL OR COALESCE(runs.mode,'unknown')=:mode)
    ORDER BY 1, 2 LIMIT :limit
"""


@dataclass(frozen=True)
class Options:
    by: str = DEFAULT_BY
    mode: str | None = None
    group_fraction: float = DEFAULT_GROUP_FRACTION
    min_discrimination: float = DEFAULT_MIN_DISCRIMINATION
    min_examinees: int = DEFAULT_MIN_EXAMINEES
    min_runs: int = DEFAULT_MIN_RUNS


def _validate(options: Options) -> None:
    if options.by not in GRANULARITIES:
        raise ValueError(f"by must be one of {', '.join(GRANULARITIES)}")
    if options.mode is not None and (not isinstance(options.mode, str) or not options.mode.strip()):
        raise ValueError("mode filter must be a non-empty string")
    fraction = options.group_fraction
    if not isinstance(fraction, float) or not math.isfinite(fraction) or not 0.0 < fraction <= 0.5:
        raise ValueError("group fraction must be a finite number in (0, 0.5]")
    threshold = options.min_discrimination
    if not isinstance(threshold, float) or not math.isfinite(threshold) or not -1.0 <= threshold <= 1.0:
        raise ValueError("min discrimination must be a finite number in [-1, 1]")
    if type(options.min_examinees) is not int or not 2 <= options.min_examinees <= MAX_MODELS:
        raise ValueError(f"min examinees must be an integer between 2 and {MAX_MODELS}")
    if type(options.min_runs) is not int or not 1 <= options.min_runs <= MAX_RUNS:
        raise ValueError(f"min runs must be an integer between 1 and {MAX_RUNS}")


def _load_runs(execute: Execute, options: Options) -> dict[str, Run]:
    runs: dict[str, Run] = {}
    params = {"mode": options.mode, "limit": MAX_RUNS + 1}
    for index, row in enumerate(execute(_RUNS_SQL, params)):
        if index >= MAX_RUNS:
            raise ValueError(f"task difficulty exceeds {MAX_RUNS} runs; restrict --mode")
        key, task, mode, passed = row
        assert isinstance(key, str) and isinstance(task, str) and isinstance(mode, str)
        assert key not in runs and passed in (0, 1)
        item = (task, mode if options.by == "task-mode" else "")
        runs[key] = (item, bool(passed))
    return runs


def _load_pairs(execute: Execute, options: Options, runs: Mapping[str, Run]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    params = {"mode": options.mode, "limit": MAX_RUN_MODELS + 1}
    for index, row in enumerate(execute(_RUN_MODELS_SQL, params)):
        if index >= MAX_RUN_MODELS:
            raise ValueError(f"task difficulty exceeds {MAX_RUN_MODELS} run-model pairs; restrict --mode")
        key, model = row
        assert key in runs and isinstance(model, str)
        pairs.append((key, model))
    return pairs


def _add(tallies: dict[Any, Tally], key: Any, passed: bool) -> None:
    total, passes = tallies.get(key, (0, 0))
    assert 0 <= passes <= total < MAX_RUN_MODELS
    tallies[key] = (total + 1, passes + int(passed))


def _group_size(count: int, fraction: float) -> int:
    assert count >= 2 and 0.0 < fraction <= 0.5
    size = min(count // 2, max(1, math.floor(fraction * count + 0.5)))
    assert size >= 1 and 2 * size <= count
    return size


def _pooled(cells: Mapping[str, Tally], models: Sequence[str]) -> float:
    total = sum(cells[model][0] for model in models)
    passes = sum(cells[model][1] for model in models)
    assert 0 <= passes <= total and total > 0
    return passes / total


def _abilities(cells: Mapping[str, Tally], models: Mapping[str, Tally]) -> list[tuple[float, str]]:
    ability: list[tuple[float, str]] = []
    for model, (total, passes) in cells.items():
        rest_total = models[model][0] - total
        rest_passes = models[model][1] - passes
        assert 0 <= rest_passes <= rest_total
        if rest_total > 0:
            ability.append((rest_passes / rest_total, model))
    ability.sort(key=lambda pair: (-pair[0], pair[1]))
    return ability


def _discrimination(
    cells: Mapping[str, Tally], models: Mapping[str, Tally], options: Options,
) -> dict[str, Any]:
    ability = _abilities(cells, models)
    count = len(ability)
    if count < options.min_examinees:
        return {"examinees": count, "group_size": 0, "upper_pass_rate": None,
                "lower_pass_rate": None, "discrimination": None, "boundary_tie": False}
    size = _group_size(count, options.group_fraction)
    upper = _pooled(cells, [model for _, model in ability[:size]])
    lower = _pooled(cells, [model for _, model in ability[count - size:]])
    tie = ability[size - 1][0] == ability[size][0] or ability[count - size - 1][0] == ability[count - size][0]
    assert -1.0 <= upper - lower <= 1.0
    return {"examinees": count, "group_size": size, "upper_pass_rate": upper,
            "lower_pass_rate": lower, "discrimination": upper - lower, "boundary_tie": tie}


def _flags(pass_rate: float, discrimination: float | None, threshold: float) -> list[str]:
    flags = []
    if pass_rate == 1.0:
        flags.append("all_pass")
    if pass_rate == 0.0:
        flags.append("all_fail")
    if discrimination is not None and discrimination < 0.0:
        flags.append("negative_discrimination")
    if discrimination is not None and 0.0 <= discrimination < threshold:
        flags.append("low_discrimination")
    return flags


def _item_row(
    item: Item, tally: Tally, cells: Mapping[str, Tally], models: Mapping[str, Tally], options: Options,
) -> dict[str, Any]:
    total, passes = tally
    assert 0 <= passes <= total and total > 0
    measures = _discrimination(cells, models, options)
    reason = None
    if total < options.min_runs:
        reason = "too_few_runs"
        measures = {**measures, "upper_pass_rate": None, "lower_pass_rate": None,
                    "discrimination": None, "boundary_tie": False}
    elif measures["discrimination"] is None:
        reason = "too_few_examinees"
    value = measures["discrimination"]
    task, mode = item
    return {
        "item": f"{task}/{mode}" if options.by == "task-mode" else task,
        "task": task, "mode": mode if options.by == "task-mode" else None,
        "run_count": total, "passed": passes, "pass_rate": passes / total,
        "difficulty": (total - passes) / total, **measures,
        "status": "unmeasured" if reason else "measured", "unmeasured_reason": reason,
        "non_discriminating": value is not None and value < options.min_discrimination,
        "flags": _flags(passes / total, value, options.min_discrimination),
    }


def _rank_key(row: Mapping[str, Any]) -> tuple[float, bool, float, str]:
    value = row["discrimination"]
    return (-row["difficulty"], value is None, -(value or 0.0), row["item"])


def _tally(runs: Mapping[str, Run], pairs: Sequence[tuple[str, str]]) -> tuple[
    dict[Item, Tally], dict[Item, dict[str, Tally]], dict[str, Tally],
]:
    items: dict[Item, Tally] = {}
    cells: dict[Item, dict[str, Tally]] = {}
    models: dict[str, Tally] = {}
    for item, passed in runs.values():
        _add(items, item, passed)
    for key, model in pairs:
        item, passed = runs[key]
        _add(cells.setdefault(item, {}), model, passed)
        _add(models, model, passed)
    if len(models) > MAX_MODELS:
        raise ValueError(f"task difficulty exceeds {MAX_MODELS} models")
    assert sum(total for total, _ in items.values()) == len(runs)
    assert sum(total for total, _ in models.values()) == len(pairs)
    return items, cells, models


def _collect(execute: Execute, options: Options) -> dict[str, Any]:
    _validate(options)
    runs = _load_runs(execute, options)
    pairs = _load_pairs(execute, options, runs) if runs else []
    items, cells, models = _tally(runs, pairs)
    rows = [_item_row(item, tally, cells.get(item, {}), models, options) for item, tally in items.items()]
    rows.sort(key=_rank_key)
    for rank, row in enumerate(rows, start=1):
        row["rank"] = rank
    flagged = [row["item"] for row in rows if row["non_discriminating"]]
    measured = sum(row["status"] == "measured" for row in rows)
    return {
        "schema": SCHEMA, "by": options.by, "mode_filter": options.mode,
        "group_fraction": options.group_fraction, "min_discrimination": options.min_discrimination,
        "min_examinees": options.min_examinees, "min_runs": options.min_runs,
        "run_count": len(runs), "passed": sum(passed for _, passed in runs.values()),
        "model_count": len(models), "item_count": len(rows), "measured_count": measured,
        "unmeasured_count": len(rows) - measured, "non_discriminating_count": len(flagged),
        "non_discriminating": flagged, "ok": measured > 0 and not flagged, "items": rows,
    }


def analyze_difficulty(db_path: Path, options: Options) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(options, Options)
    _validate(options)
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        return _collect(conn.execute, options)


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} by={report['by']} mode={report['mode_filter'] or 'all'} "
        f"runs={report['run_count']} models={report['model_count']} items={report['item_count']} "
        f"measured={report['measured_count']} unmeasured={report['unmeasured_count']} "
        f"non_discriminating={report['non_discriminating_count']} ok={str(report['ok']).lower()}"
    ]
    for row in report["items"]:
        lines.append(
            f"rank={row['rank']} item={row['item']} difficulty={_number(row['difficulty'])} "
            f"pass_rate={_number(row['pass_rate'])} discrimination={_number(row['discrimination'])} "
            f"examinees={row['examinees']} runs={row['run_count']} status={row['status']} "
            f"flags={','.join(row['flags']) or 'none'}"
        )
    return "\n".join(lines)


def _finite(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number") from exc
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be a finite number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.task_difficulty",
        description="Rank suite tasks by empirical difficulty and upper-lower discrimination index.",
    )
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--by", choices=GRANULARITIES, default=DEFAULT_BY)
    parser.add_argument("--mode", help="only count runs in this mode")
    parser.add_argument("--group-fraction", type=_finite, default=DEFAULT_GROUP_FRACTION)
    parser.add_argument("--min-discrimination", type=_finite, default=DEFAULT_MIN_DISCRIMINATION)
    parser.add_argument("--min-examinees", type=int, default=DEFAULT_MIN_EXAMINEES)
    parser.add_argument("--min-runs", type=int, default=DEFAULT_MIN_RUNS)
    parser.add_argument("--strict", action="store_true", help="exit 1 when an item is flagged or none is measured")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _options(args: argparse.Namespace) -> Options:
    return Options(
        by=args.by, mode=args.mode, group_fraction=args.group_fraction,
        min_discrimination=args.min_discrimination, min_examinees=args.min_examinees, min_runs=args.min_runs,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_difficulty(args.db, _options(args))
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


_LADDER = (("ladder1", "A"), ("ladder2", "AB"), ("ladder3", "ABC"))
_SINGLES = (("good", "AB"), ("inverse", "CD"), ("easy", "ABCD"), ("hard", ""))
_EXTRAS = (
    ("thin", "team", 1.0, ("A",)), ("good", "team", None, ("A",)),
    ("hard", "team", 0.5, ()), ("good", "solo", 1.0, ("A", "A")),
)


def _dst_cases() -> list[tuple[str, str, float | None, tuple[str, ...]]]:
    cases: list[tuple[str, str, float | None, tuple[str, ...]]] = []
    for task, winners in _LADDER:
        cases.extend((task, "team", float(model in winners), (model,)) for model in "ABCD" for _ in range(2))
    for task, winners in _SINGLES:
        cases.extend((task, "team", float(model in winners), (model,)) for model in "ABCD")
    cases.extend(_EXTRAS)
    assert len(cases) == 44
    return cases


def _seed_db(db: Path, seed: int) -> None:
    rows = []
    seats = []
    for index, (task, mode, reward, models) in enumerate(_dst_cases()):
        key = f"run-{index:03d}"
        rows.append((key, task, mode, reward))
        seats.extend((key, str(seat), model) for seat, model in enumerate(models))
    rng = random.Random(seed)
    rng.shuffle(rows)
    rng.shuffle(seats)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", rows)
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", seats)


def _by_item(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["item"]: row for row in report["items"]}


def _dst_task_mode(report: Mapping[str, Any]) -> None:
    assert report["run_count"] == 43 and report["passed"] == 22 and report["model_count"] == 4
    assert report["item_count"] == 9 and report["measured_count"] == 7 and report["unmeasured_count"] == 2
    assert report["non_discriminating"] == ["hard/team", "inverse/team", "easy/team"]
    assert not report["ok"]
    assert [row["item"] for row in report["items"]] == [
        "hard/team", "ladder1/team", "good/team", "ladder2/team", "inverse/team",
        "ladder3/team", "easy/team", "good/solo", "thin/team",
    ]
    rows = _by_item(report)
    assert rows["hard/team"]["run_count"] == 5 and rows["hard/team"]["difficulty"] == 1.0
    assert rows["hard/team"]["flags"] == ["all_fail", "low_discrimination"]
    assert rows["easy/team"]["flags"] == ["all_pass", "low_discrimination"]
    assert rows["inverse/team"]["discrimination"] == -1.0
    assert rows["inverse/team"]["flags"] == ["negative_discrimination"]
    assert rows["good/team"]["discrimination"] == 1.0 and rows["good/team"]["group_size"] == 1
    assert rows["ladder3/team"]["boundary_tie"] and not rows["ladder2/team"]["boundary_tie"]
    assert rows["thin/team"]["unmeasured_reason"] == "too_few_examinees"
    assert rows["good/solo"]["examinees"] == 1 and rows["good/solo"]["discrimination"] is None
    assert all(row["rank"] == index for index, row in enumerate(report["items"], start=1))


def _dst_variants(db: Path) -> None:
    halves = _by_item(analyze_difficulty(db, Options(group_fraction=0.5)))
    assert halves["ladder1/team"]["discrimination"] == 0.5 and halves["ladder1/team"]["group_size"] == 2
    assert halves["ladder2/team"]["discrimination"] == 1.0 and halves["ladder2/team"]["boundary_tie"]
    assert halves["good/team"]["upper_pass_rate"] == 1.0 and halves["good/team"]["lower_pass_rate"] == 0.0
    tasks = analyze_difficulty(db, Options(by="task"))
    rows = _by_item(tasks)
    assert tasks["item_count"] == 8 and tasks["unmeasured_count"] == 1
    assert rows["good"]["run_count"] == 5 and rows["good"]["difficulty"] == 0.4
    assert rows["good"]["discrimination"] == 1.0 and rows["good"]["mode"] is None
    strict_runs = analyze_difficulty(db, Options(min_runs=5))
    assert strict_runs["non_discriminating"] == ["hard/team"] and strict_runs["measured_count"] == 4
    assert _by_item(strict_runs)["easy/team"]["unmeasured_reason"] == "too_few_runs"
    solo = analyze_difficulty(db, Options(mode="solo"))
    assert solo["run_count"] == 1 and solo["measured_count"] == 0 and not solo["ok"]
    lenient = analyze_difficulty(db, Options(min_discrimination=-1.0))
    assert lenient["ok"] and lenient["non_discriminating_count"] == 0
    absent = analyze_difficulty(db, Options(mode="' OR 1=1"))
    assert absent["run_count"] == absent["item_count"] == 0 and not absent["ok"]


def _raised(error: type[BaseException], call: Callable[[], object]) -> BaseException:
    try:
        call()
    except error as exc:
        return exc
    raise AssertionError("fault was not raised")


def _fail_after(rows: Iterable[Sequence[Any]], limit: int) -> Iterator[Sequence[Any]]:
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


def _dst_source_faults(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    with closing(store._readonly(db)) as conn:
        baseline = canon(_collect(conn.execute, Options()))
        for _ in range(8):
            fail_query = rng.choice((1, 2))
            fail_row = rng.randrange(0, 48)
            error = _raised(sqlite3.OperationalError, partial(_collect, _faulty(conn, fail_query, fail_row), Options()))
            assert "injected" in str(error)
        assert canon(_collect(conn.execute, Options())) == baseline
    with patch.dict(globals(), {"MAX_RUNS": 10}):
        assert "exceeds 10 runs" in str(_raised(ValueError, partial(analyze_difficulty, db, Options())))
    with patch.dict(globals(), {"MAX_RUN_MODELS": 10}):
        assert "run-model pairs" in str(_raised(ValueError, partial(analyze_difficulty, db, Options())))
    with patch.dict(globals(), {"MAX_MODELS": 3}):
        call = partial(analyze_difficulty, db, Options(min_examinees=2))
        assert "exceeds 3 models" in str(_raised(ValueError, call))


def _dst_store_faults(root: Path, db: Path) -> None:
    missing = root / "missing.db"
    _raised(sqlite3.Error, partial(analyze_difficulty, missing, Options()))
    assert not missing.exists()
    garbage = root / "garbage.db"
    garbage.write_bytes(b"not a sqlite database" * 64)
    _raised(sqlite3.DatabaseError, partial(analyze_difficulty, garbage, Options()))
    bare = root / "bare.db"
    with closing(sqlite3.connect(bare)) as conn, conn:
        conn.execute("CREATE TABLE unrelated(x)")
    _raised(sqlite3.OperationalError, partial(analyze_difficulty, bare, Options()))
    empty = root / "empty.db"
    with closing(sqlite3.connect(empty)) as conn, conn:
        store._init_db(conn)
    report = analyze_difficulty(empty, Options())
    assert report["item_count"] == report["run_count"] == report["model_count"] == 0 and not report["ok"]
    invalid = (
        Options(by="suite"), Options(mode=""), Options(mode=" "), Options(group_fraction=0.0),
        Options(group_fraction=0.6), Options(group_fraction=math.nan), Options(min_discrimination=1.5),
        Options(min_discrimination=math.inf), Options(min_examinees=1), Options(min_runs=0),
        replace(Options(), min_runs=True), replace(Options(), group_fraction=1),
    )
    for options in invalid:
        _raised(ValueError, partial(analyze_difficulty, db, options))


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli_errors(root: Path, db: Path) -> None:
    prefix = ["--db", str(db)]
    invalid = (
        [], ["--db", str(root / "missing.db")], prefix + ["--group-fraction", "0"],
        prefix + ["--group-fraction", "0.6"], prefix + ["--group-fraction", "nan"],
        prefix + ["--min-discrimination", "inf"], prefix + ["--min-discrimination", "2"],
        prefix + ["--min-examinees", "1"], prefix + ["--min-runs", "0"], prefix + ["--min-runs", "1.5"],
        prefix + ["--by", "suite"], prefix + ["--mode", ""], prefix + ["--out", str(db)],
    )
    original = db.read_bytes()
    for argv in invalid:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    assert db.read_bytes() == original and not (root / "missing.db").exists()
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--group-fraction", "--min-discrimination"))


def _dst_cli(root: Path, db: Path) -> None:
    prefix = ["--db", str(db)]
    report = analyze_difficulty(db, Options())
    code, output, errors = _capture(prefix)
    assert code == 0 and errors == "" and output == format_text(report) + "\n"
    assert "rank=1 item=hard/team difficulty=1.0000" in output
    code, output, _ = _capture([*prefix, "--json"])
    assert code == 0 and output == canon(report) + "\n"
    code, output, _ = _capture([*prefix, "--json", "--strict"])
    assert code == 1 and output == canon(report) + "\n"
    target = root / "nested" / "difficulty.json"
    argv = [*prefix, "--json", "--strict", "--out", str(target), "--by", "task", "--min-discrimination", "-1"]
    code, output, errors = _capture(argv)
    assert code == 0 and output == "" and errors == ""
    expected = analyze_difficulty(db, Options(by="task", min_discrimination=-1.0))
    assert expected["ok"] and target.read_text(encoding="utf-8") == canon(expected) + "\n"
    code, _, _ = _capture([*prefix, "--strict", "--mode", "solo", "--out", str(root / "solo.txt")])
    assert code == 1 and (root / "solo.txt").read_text(encoding="utf-8").startswith("schema=1 by=task-mode mode=solo")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    baseline = None
    db = root / "difficulty-seed.db"
    for seed in range(20261207, 20261211):
        db = root / f"difficulty-{seed}.db"
        db.unlink(missing_ok=True)
        _seed_db(db, seed)
        report = analyze_difficulty(db, Options())
        _dst_task_mode(report)
        baseline = baseline or canon(report)
        assert canon(report) == baseline
        _dst_source_faults(db, seed)
    _dst_variants(db)
    _dst_store_faults(root, db)
    _dst_cli_errors(root, db)
    _dst_cli(root, db)


if __name__ == "__main__":
    raise SystemExit(main())

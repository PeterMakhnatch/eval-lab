from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import compare, store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 100_000
MAX_SUITES = 512
DEFAULT_CEILING = 0.9
DEFAULT_MAX_SPREAD = 0.1
DEFAULT_MIN_RUNS = 3
DEFAULT_MIN_MODELS = 2
STATUSES = ("saturated", "discriminating", "headroom", "unmeasured")

_RUNS_SQL = """
    SELECT COALESCE(runs.task,'unknown'), COALESCE(runs.mode,'unknown'), runs.reward,
           COUNT(DISTINCT NULLIF(TRIM(seats.model),'')), MIN(NULLIF(TRIM(seats.model),''))
    FROM runs LEFT JOIN seats USING(run_key)
    WHERE (:task IS NULL OR COALESCE(runs.task,'unknown')=:task)
      AND (:mode IS NULL OR COALESCE(runs.mode,'unknown')=:mode)
    GROUP BY runs.run_key LIMIT :limit
"""


@dataclass
class _Suite:
    unmeasured: int = 0
    mixed: int = 0
    unattributed: int = 0
    models: dict[str, list[int]] = field(default_factory=dict)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.saturation",
        description="Report per-suite pass ceilings and model discrimination; flag saturated suites.",
    )
    parser.add_argument("--db", required=True, type=Path, help="run warehouse written by store ingest")
    parser.add_argument("--task", help="report only this task")
    parser.add_argument("--mode", help="report only this mode")
    parser.add_argument("--ceiling", type=float, default=DEFAULT_CEILING,
                        help="best-model pass rate at or above which a suite is at its ceiling")
    parser.add_argument("--max-spread", type=float, default=DEFAULT_MAX_SPREAD,
                        help="best minus worst model pass rate at or below which models are not separated")
    parser.add_argument("--min-runs", type=int, default=DEFAULT_MIN_RUNS,
                        help="measured runs a model needs in a suite to qualify")
    parser.add_argument("--min-models", type=int, default=DEFAULT_MIN_MODELS,
                        help="qualified models a suite needs to be classified")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a suite is saturated")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _validate(
    task_filter: str | None, mode_filter: str | None, limits: Mapping[str, Any],
) -> None:
    for name, value in (("task", task_filter), ("mode", mode_filter)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be a non-empty string")
    for name in ("ceiling", "max_spread"):
        value = limits[name]
        if type(value) not in (int, float) or not 0.0 <= value <= 1.0:
            raise ValueError(f"{name} must be a number between 0 and 1")
    for name, low in (("min_runs", 1), ("min_models", 2)):
        value = limits[name]
        if type(value) is not int or not low <= value <= MAX_RUNS:
            raise ValueError(f"{name} must be an integer between {low} and {MAX_RUNS}")


def _tally(suite: _Suite, reward: Any, model_count: Any, model: Any) -> None:
    assert type(model_count) is int and model_count >= 0
    if reward is None:
        suite.unmeasured += 1
        return
    if not isinstance(reward, (int, float)) or not math.isfinite(reward):
        raise ValueError(f"run reward must be a finite number, not {reward!r}")
    if model_count == 0:
        suite.unattributed += 1
        return
    if model_count > 1:
        suite.mixed += 1
        return
    assert isinstance(model, str) and model
    counts = suite.models.setdefault(model, [0, 0])
    counts[0] += 1
    counts[1] += int(reward == 1)
    assert 0 <= counts[1] <= counts[0] <= MAX_RUNS


def _load(
    db_path: Path, task_filter: str | None, mode_filter: str | None,
) -> dict[tuple[str, str], _Suite]:
    suites: dict[tuple[str, str], _Suite] = {}
    params = {"task": task_filter, "mode": mode_filter, "limit": MAX_RUNS + 1}
    with closing(store._readonly(db_path)) as conn:
        for index, row in enumerate(conn.execute(_RUNS_SQL, params)):
            if index >= MAX_RUNS:
                raise ValueError(
                    f"saturation analysis exceeds {MAX_RUNS} runs; restrict --task or --mode"
                )
            task, mode, reward, model_count, model = row
            if not isinstance(task, str) or not isinstance(mode, str):
                raise ValueError("run task and mode must be text")
            _tally(suites.setdefault((task, mode), _Suite()), reward, model_count, model)
            if len(suites) > MAX_SUITES:
                raise ValueError(
                    f"saturation analysis exceeds {MAX_SUITES} suites; restrict --task or --mode"
                )
    return suites


def _model_rows(models: Mapping[str, Sequence[int]], min_runs: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for model, (runs, passed) in models.items():
        assert 0 <= passed <= runs and runs > 0
        interval = store._reliability_row(passed, runs)
        rows.append({
            "model": model, "runs": runs, "passed": passed, "pass_rate": round(passed / runs, 6),
            "ci_low": interval["ci_low"], "ci_high": interval["ci_high"],
            "qualified": runs >= min_runs,
        })
    rows.sort(key=lambda row: (-row["pass_rate"], -row["runs"], row["model"]))
    return rows


def _extremes(qualified: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = dict.fromkeys((
        "ceiling", "ceiling_model", "ceiling_ci_low", "floor", "floor_model", "spread", "fisher_p",
    ))
    if not qualified:
        return result
    best = qualified[0]
    result.update(
        ceiling=best["pass_rate"], ceiling_model=best["model"], ceiling_ci_low=best["ci_low"],
    )
    if len(qualified) < 2:
        return result
    worst = qualified[-1]
    assert worst["model"] != best["model"] and worst["pass_rate"] <= best["pass_rate"]
    result.update(
        floor=worst["pass_rate"], floor_model=worst["model"],
        spread=round(best["pass_rate"] - worst["pass_rate"], 6),
        fisher_p=compare.fisher_two_sided(
            best["passed"], best["runs"] - best["passed"],
            worst["passed"], worst["runs"] - worst["passed"],
        ),
    )
    return result


def _classify(extremes: Mapping[str, Any], qualified: int, limits: Mapping[str, Any]) -> str:
    if qualified < limits["min_models"]:
        return "unmeasured"
    assert extremes["spread"] is not None and extremes["ceiling"] is not None
    if extremes["spread"] > limits["max_spread"]:
        return "discriminating"
    return "saturated" if extremes["ceiling"] >= limits["ceiling"] else "headroom"


def _suite_row(key: tuple[str, str], suite: _Suite, limits: Mapping[str, Any]) -> dict[str, Any]:
    models = _model_rows(suite.models, limits["min_runs"])
    qualified = [row for row in models if row["qualified"]]
    extremes = _extremes(qualified)
    attributed = sum(row["runs"] for row in models)
    row = {
        "task": key[0], "mode": key[1],
        "status": _classify(extremes, len(qualified), limits),
        "runs": attributed + suite.unmeasured + suite.mixed + suite.unattributed,
        "attributed_runs": attributed, "unmeasured_runs": suite.unmeasured,
        "mixed_roster_runs": suite.mixed, "unattributed_runs": suite.unattributed,
        "qualified_models": len(qualified), **extremes, "models": models,
    }
    assert row["status"] in STATUSES and row["runs"] > 0
    return row


def analyze_saturation(
    db_path: Path, task_filter: str | None = None, mode_filter: str | None = None, *,
    ceiling: float = DEFAULT_CEILING, max_spread: float = DEFAULT_MAX_SPREAD,
    min_runs: int = DEFAULT_MIN_RUNS, min_models: int = DEFAULT_MIN_MODELS,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    limits = {
        "ceiling": ceiling, "max_spread": max_spread, "min_runs": min_runs, "min_models": min_models,
    }
    _validate(task_filter, mode_filter, limits)
    loaded = _load(db_path, task_filter, mode_filter)
    if not loaded:
        raise ValueError("no runs match the task and mode filters")
    suites = [_suite_row(key, suite, limits) for key, suite in loaded.items()]
    suites.sort(key=lambda row: (STATUSES.index(row["status"]), row["task"], row["mode"]))
    counts = {status: sum(row["status"] == status for row in suites) for status in STATUSES}
    assert sum(counts.values()) == len(suites) <= MAX_SUITES
    return {
        "schema": SCHEMA, "ok": counts["saturated"] == 0,
        "task_filter": task_filter, "mode_filter": mode_filter, "thresholds": limits,
        "run_count": sum(row["runs"] for row in suites), "suite_count": len(suites),
        "status_counts": counts, "suites": suites,
    }


def _num(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def format_text(report: Mapping[str, Any]) -> str:
    limits, counts = report["thresholds"], report["status_counts"]
    lines = [
        f"schema={report['schema']} ok={report['ok']} suite_count={report['suite_count']} "
        f"run_count={report['run_count']} "
        + " ".join(f"{status}={counts[status]}" for status in STATUSES),
        f"task={report['task_filter'] or 'all'} mode={report['mode_filter'] or 'all'} "
        f"ceiling={limits['ceiling']} max_spread={limits['max_spread']} "
        f"min_runs={limits['min_runs']} min_models={limits['min_models']}",
    ]
    for row in report["suites"]:
        lines.append(
            f"status={row['status']} task={row['task']} mode={row['mode']} "
            f"ceiling={_num(row['ceiling'])} ceiling_model={row['ceiling_model'] or 'n/a'} "
            f"ceiling_ci_low={_num(row['ceiling_ci_low'])} floor={_num(row['floor'])} "
            f"floor_model={row['floor_model'] or 'n/a'} spread={_num(row['spread'])} "
            f"fisher_p={_num(row['fisher_p'])} qualified_models={row['qualified_models']} "
            f"runs={row['runs']} attributed_runs={row['attributed_runs']} "
            f"unmeasured_runs={row['unmeasured_runs']} mixed_roster_runs={row['mixed_roster_runs']} "
            f"unattributed_runs={row['unattributed_runs']}"
        )
        lines.extend(
            f"  model={model['model']} runs={model['runs']} passed={model['passed']} "
            f"pass_rate={_num(model['pass_rate'])} ci_low={_num(model['ci_low'])} "
            f"ci_high={_num(model['ci_high'])} qualified={'yes' if model['qualified'] else 'no'}"
            for model in row["models"]
        )
    lines.extend([
        "A suite is a task and mode pair. Reward 1 is a pass; missing rewards are unmeasured, not failures.",
        "Only runs whose seats name exactly 1 model count: a mixed roster gives every model the same",
        "reward and would hide discrimination. Ceiling and floor are the best and worst pass rates of",
        "models with at least min_runs runs; spread is their difference; fisher_p compares those 2 models.",
        "saturated: ceiling reached and spread within max_spread. headroom: spread within max_spread",
        "below the ceiling. unmeasured: fewer than min_models qualified models; this is not a pass.",
    ])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_saturation(
            args.db, args.task, args.mode, ceiling=args.ceiling, max_spread=args.max_spread,
            min_runs=args.min_runs, min_models=args.min_models,
        )
        text = canon(report) if args.json else format_text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve():
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return int(args.strict and not report["ok"])


_DST_PLAN: tuple[tuple[str, str, tuple[str | None, ...], tuple[float | None, ...]], ...] = (
    ("sat", "team", ("m-a",), (1, 1, 1, 1, 1, None)),
    ("sat", "team", ("m-b", "m-b"), (1, 1, 1, 1, 1, 1, 1, 1, 1, 0)),
    ("sat", "team", ("m-a", "m-b"), (1, 0)),
    ("sat", "team", (), (1,)),
    ("sat", "team", (None, " "), (0,)),
    ("sat", "solo", ("m-a",), (0.5, 0, 0)),
    ("sat", "solo", ("m-b",), (0, 0, 0)),
    ("disc", "team", ("m-a", None), (1, 1, 1, 1)),
    ("disc", "team", ("m-b",), (1, 0, 0, 0)),
    ("room", "solo", ("m-a",), (1, 1, 0, 0)),
    ("room", "solo", ("m-b",), (1, 0, 1, 0)),
    ("thin", "solo", ("m-a",), (1, 1, 1)),
    ("thin", "solo", ("m-b",), (1, 1)),
)
_DST_ORDER = (
    ("saturated", "sat", "team"), ("discriminating", "disc", "team"), ("headroom", "room", "solo"),
    ("headroom", "sat", "solo"), ("unmeasured", "thin", "solo"),
)


def _seed_db(db: Path, seed: int, extra: Sequence[tuple[Any, ...]] = ()) -> None:
    rng = random.Random(seed)
    runs: list[tuple[Any, ...]] = [
        (task, mode, reward, models) for task, mode, models, rewards in _DST_PLAN for reward in rewards
    ]
    runs.extend(extra)
    rng.shuffle(runs)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, reward, models) in enumerate(runs):
            key = f"run-{rng.randrange(16**8):08x}-{index}"
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward) VALUES (?,?,?,?,?)",
                (key, key, task, mode, reward),
            )
            conn.executemany(
                "INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)",
                [(key, f"seat{seat}", model) for seat, model in enumerate(models)],
            )


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_full(report: Mapping[str, Any]) -> None:
    suites = report["suites"]
    assert tuple((row["status"], row["task"], row["mode"]) for row in suites) == _DST_ORDER
    assert report["schema"] == SCHEMA and not report["ok"]
    assert report["run_count"] == 47 and report["suite_count"] == 5
    assert report["status_counts"] == {
        "saturated": 1, "discriminating": 1, "headroom": 2, "unmeasured": 1,
    }
    sat, disc, room, floored, thin = suites
    assert (sat["ceiling"], sat["ceiling_model"], sat["floor"], sat["floor_model"]) == (1.0, "m-a", 0.9, "m-b")
    assert sat["spread"] == 0.1 and sat["fisher_p"] == compare.fisher_two_sided(5, 0, 9, 1)
    assert sat["ceiling_ci_low"] == store._reliability_row(5, 5)["ci_low"] < 1.0
    assert (sat["runs"], sat["attributed_runs"], sat["unmeasured_runs"]) == (20, 15, 1)
    assert (sat["mixed_roster_runs"], sat["unattributed_runs"]) == (2, 2)
    assert [(m["model"], m["runs"], m["passed"]) for m in sat["models"]] == [("m-a", 5, 5), ("m-b", 10, 9)]
    assert (disc["ceiling"], disc["floor"], disc["spread"]) == (1.0, 0.25, 0.75)
    assert disc["fisher_p"] == compare.fisher_two_sided(4, 0, 1, 3) < 1.0
    assert (room["ceiling"], room["spread"], room["fisher_p"]) == (0.5, 0.0, 1.0)
    assert (floored["ceiling"], floored["ceiling_model"], floored["floor_model"]) == (0.0, "m-a", "m-b")
    assert thin["qualified_models"] == 1 and (thin["ceiling"], thin["ceiling_model"]) == (1.0, "m-a")
    assert thin["floor"] is thin["floor_model"] is thin["spread"] is thin["fisher_p"] is None
    assert [m["qualified"] for m in thin["models"]] == [True, False]
    for row in suites:
        skipped = row["unmeasured_runs"] + row["mixed_roster_runs"] + row["unattributed_runs"]
        assert row["runs"] == row["attributed_runs"] + skipped
        assert row["attributed_runs"] == sum(m["runs"] for m in row["models"])
        assert all(0.0 <= m["ci_low"] <= m["pass_rate"] <= m["ci_high"] <= 1.0 for m in row["models"])


def _statuses(report: Mapping[str, Any]) -> dict[str, str]:
    return {f"{row['task']}/{row['mode']}": row["status"] for row in report["suites"]}


def _dst_thresholds(db: Path) -> None:
    tight = analyze_saturation(db, max_spread=0.05)
    assert tight["ok"] and _statuses(tight)["sat/team"] == "discriminating"
    low = analyze_saturation(db, ceiling=0.5)
    assert low["status_counts"]["saturated"] == 2 and _statuses(low)["room/solo"] == "saturated"
    assert _statuses(low)["sat/solo"] == "headroom"
    thin = analyze_saturation(db, min_runs=2)
    assert _statuses(thin)["thin/solo"] == "saturated" and thin["status_counts"]["unmeasured"] == 0
    assert thin["suites"][1]["floor_model"] == "m-b" and thin["suites"][1]["spread"] == 0.0
    wide = analyze_saturation(db, min_models=3)
    assert wide["ok"] and wide["status_counts"]["unmeasured"] == wide["suite_count"] == 5
    task = analyze_saturation(db, "sat")
    assert _statuses(task) == {"sat/team": "saturated", "sat/solo": "headroom"} and task["run_count"] == 26
    mode = analyze_saturation(db, None, "team")
    assert _statuses(mode) == {"sat/team": "saturated", "disc/team": "discriminating"}
    both = analyze_saturation(db, "disc", "team")
    assert both["ok"] and both["suite_count"] == 1 and both["run_count"] == 8
    invalid: tuple[dict[str, Any], ...] = (
        {"task_filter": "absent"}, {"task_filter": "disc", "mode_filter": "solo"}, {"mode_filter": " "},
        {"ceiling": math.nan}, {"ceiling": 1.01}, {"max_spread": -0.01}, {"max_spread": math.inf},
        {"min_runs": 0}, {"min_runs": 2.0}, {"min_models": 1}, {"min_models": MAX_RUNS + 1},
    )
    for kwargs in invalid:
        try:
            analyze_saturation(db, **kwargs)
        except ValueError:
            continue
        raise AssertionError(f"invalid analysis accepted: {kwargs}")


def _dst_cli(root: Path, db: Path, report: Mapping[str, Any]) -> None:
    args = ("--db", str(db))
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--ceiling", "--max-spread"))
    code, output, errors = _capture(lambda: main(args))
    assert code == 0 and errors == "" and output == format_text(report) + "\n"
    assert "status=saturated task=sat mode=team ceiling=1.0000 ceiling_model=m-a" in output
    assert "status=unmeasured task=thin mode=solo" in output and "floor=n/a" in output
    code, output, errors = _capture(lambda: main((*args, "--json", "--strict")))
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert json.loads(output)["status_counts"]["saturated"] == 1
    code, output, errors = _capture(lambda: main((*args, "--strict", "--max-spread", "0.05")))
    assert code == 0 and errors == "" and "saturated=0" in output
    code, output, errors = _capture(lambda: main((*args, "--strict", "--task", "disc", "--mode", "team")))
    assert code == 0 and errors == "" and "suite_count=1" in output
    target = root / "nested" / "saturation.json"
    code, output, errors = _capture(lambda: main((*args, "--json", "--strict", "--out", str(target))))
    assert code == 1 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    target = root / "nested" / "saturation.txt"
    code, output, errors = _capture(lambda: main((*args, "--min-runs", "2", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == format_text(analyze_saturation(db, min_runs=2)) + "\n"


def _dst_faults(root: Path, db: Path) -> None:
    args = ("--db", str(db))
    before = db.read_bytes()
    garbage, empty = root / "garbage.db", root / "empty.db"
    garbage.write_bytes(b"not a run warehouse\n" * 64)
    with closing(sqlite3.connect(empty)) as conn, conn:
        store._init_db(conn)
    corrupt = []
    for label, reward in (("inf", math.inf), ("text", "bad")):
        corrupt.append(root / f"reward-{label}.db")
        _seed_db(corrupt[-1], 7, extra=(("sat", "team", reward, ("m-a",)),))
    cases: tuple[tuple[str, ...], ...] = (
        (), ("--db", str(root / "absent.db")), ("--db", str(garbage)), ("--db", str(empty)),
        ("--db", str(corrupt[0])), ("--db", str(corrupt[1])), (*args, "--out", str(root)),
        (*args, "--out", str(db)), (*args, "--task", "absent"), (*args, "--mode", " "),
        (*args, "--ceiling", "nan"), (*args, "--ceiling", "1.5"), (*args, "--max-spread", "-0.1"),
        (*args, "--min-runs", "0"), (*args, "--min-runs", "x"), (*args, "--min-models", "1"),
        (*args, "--unknown"),
    )
    for argv in cases:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    locked = sqlite3.OperationalError("database is locked")
    with patch.object(store, "_readonly", side_effect=locked):
        code, output, errors = _capture(lambda: main((*args, "--strict")))
    assert code == 2 and output == "" and "database is locked" in errors
    with patch(f"{__name__}.MAX_RUNS", 3):
        code, output, errors = _capture(lambda: main(args))
    assert code == 2 and output == "" and "exceeds 3 runs" in errors
    with patch(f"{__name__}.MAX_SUITES", 2):
        code, output, errors = _capture(lambda: main(args))
    assert code == 2 and output == "" and "exceeds 2 suites" in errors
    assert db.read_bytes() == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = root / "saturation.db"
    _seed_db(db, 20261206)
    report = analyze_saturation(db)
    _dst_full(report)
    for seed in range(20261207, 20261210):
        shuffled = root / f"saturation-{seed}.db"
        _seed_db(shuffled, seed)
        assert canon(analyze_saturation(shuffled)) == canon(report)
    _dst_thresholds(db)
    _dst_cli(root, db, report)
    _dst_faults(root, db)
    args = build_parser().parse_args(("--db", str(db)))
    assert args.task is None and args.mode is None and args.out is None
    assert (args.ceiling, args.max_spread) == (DEFAULT_CEILING, DEFAULT_MAX_SPREAD)
    assert (args.min_runs, args.min_models) == (DEFAULT_MIN_RUNS, DEFAULT_MIN_MODELS)
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from decimal import Decimal
from itertools import permutations
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .rt_common import canon
from .spend_reconcile import MILLION, Price, _capture, _price, _price_map

SCHEMA = 1
MAX_RUNS, MAX_TASKS, MAX_MODELS, MAX_DEPTH, MAX_POLICIES = 100_000, 1_000, 8, 4, 2_080
PLACES = 6
DEFAULT_MIN_PASS_RATE, DEFAULT_MIN_RUNS, DEFAULT_MAX_DEPTH, DEFAULT_TOP = 0.8, 1, 2, 10
EXCLUSIONS = ("unattributed", "mixed_model", "other_model", "unmeasured", "uncosted")
ASSUMPTIONS = (
    "a workload is one task in one mode; a run counts only when every seat used the same named model",
    "a pass is reward 1; a run without a reward is unmeasured and never counts as a failure",
    "a cascade tries its models in order and escalates only when the verifier rejects an attempt",
    "attempts of different models on one workload are independent; rates and mean costs come from stored runs",
    "policies are scored only on workloads where every candidate model has at least min_runs measured runs",
    "regret is against the best single model: its pass rate minus the policy's, and the policy's cost minus its cost",
)
RUNS_SQL = (
    "SELECT runs.run_key, runs.task, runs.mode, runs.reward, "
    "COUNT(DISTINCT NULLIF(seats.model,'')), MIN(NULLIF(seats.model,'')), "
    "COUNT(*) - COUNT(NULLIF(seats.model,'')), COUNT(*) - COUNT(seats.tokens_in + seats.tokens_out), "
    "MIN(MIN(seats.tokens_in, seats.tokens_out)), COALESCE(SUM(seats.tokens_in),0), COALESCE(SUM(seats.tokens_out),0) "
    "FROM runs LEFT JOIN seats USING(run_key) WHERE (? IS NULL OR runs.task = ?) AND (? IS NULL OR runs.mode = ?) "
    "GROUP BY runs.run_key ORDER BY runs.run_key LIMIT ?"
)

Workload = tuple[str, str]
Outcome = tuple[float, float]
Sample = tuple[bool, int, int]
Samples = dict[Workload, dict[str, list[Sample]]]


class Run(NamedTuple):
    task: str | None
    mode: str | None
    reward: float | None
    model_count: int
    model: str | None
    unnamed_seats: int
    uncosted_seats: int
    tokens_in: int
    tokens_out: int


class Cell(NamedTuple):
    runs: int
    passed: int
    pass_rate: float
    cost: float


class Task(NamedTuple):
    workload: Workload
    cells: dict[str, Cell]
    missing: tuple[str, ...]
    oracle: str | None
    cheapest: str | None


def _bounded(cast: Callable[[str], Any], low: int, high: int) -> Callable[[str], Any]:
    assert low <= high
    message = f"must be {'an integer' if cast is int else 'a number'} from {low} to {high}"

    def parse(raw: str) -> Any:
        try:
            value = cast(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(message) from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(message)
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.route_advisor",
        description="Score bounded model cascades over stored runs against the oracle and the best single model.")
    parser.add_argument("--db", required=True, type=Path, help="run warehouse with seat models and tokens")
    parser.add_argument("--task", help="use only runs of this task")
    parser.add_argument("--mode", help="use only runs of this mode")
    parser.add_argument("--model", action="append", default=[], help="candidate model; repeat to add more")
    parser.add_argument("--price", type=_price, action="append", default=[], help="MODEL=IN:OUT USD per Mtok; else tokens")
    parser.add_argument("--min-pass-rate", type=_bounded(float, 0, 1), default=DEFAULT_MIN_PASS_RATE, help="sufficient pass rate")
    parser.add_argument("--min-runs", type=_bounded(int, 1, MAX_RUNS), default=DEFAULT_MIN_RUNS, help="measured runs per cell")
    parser.add_argument("--max-depth", type=_bounded(int, 1, MAX_DEPTH), default=DEFAULT_MAX_DEPTH, help="longest cascade")
    parser.add_argument("--top", type=_bounded(int, 1, MAX_POLICIES), default=DEFAULT_TOP, help="policies to list")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a task lacks coverage or a sufficient model")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _r(value: float) -> float:
    assert math.isfinite(value)
    return round(value, PLACES) + 0.0


def _run(row: Sequence[Any]) -> Run:
    key, task, mode, reward, model_count, model, unnamed, uncosted, lowest, tokens_in, tokens_out = row
    where = f"run {key}"
    if reward is not None and not (type(reward) in (int, float) and math.isfinite(reward)):
        raise ValueError(f"{where}: reward must be a finite number or null")
    if not all(type(value) is int and value >= 0 for value in (tokens_in, tokens_out, lowest or 0)):
        raise ValueError(f"{where}: seat tokens must be nonnegative integers")
    if model is not None and not isinstance(model, str):
        raise ValueError(f"{where}: seat model must be text")
    return Run(task if isinstance(task, str) and task else None, mode if isinstance(mode, str) and mode else None,
               None if reward is None else float(reward), model_count, model, unnamed, uncosted, tokens_in, tokens_out)


def load_runs(db_path: Path, task: str | None = None, mode: str | None = None) -> list[Run]:
    if not db_path.is_file():
        raise ValueError(f"database does not exist or is not a file: {db_path}")
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(RUNS_SQL, (task, task, mode, mode, MAX_RUNS + 1)).fetchall()
    if len(rows) > MAX_RUNS:
        raise ValueError(f"warehouse exceeds {MAX_RUNS} runs; restrict --task or --mode")
    return [_run(row) for row in rows]


def _exclusion(run: Run, selected: frozenset[str] | None) -> str | None:
    if run.task is None or run.mode is None or run.model is None or run.unnamed_seats:
        return "unattributed"
    checks = (("mixed_model", run.model_count > 1), ("other_model", selected is not None and run.model not in selected),
              ("unmeasured", run.reward is None), ("uncosted", run.uncosted_seats > 0))
    return next((name for name, hit in checks if hit), None)


def _collect(runs: Sequence[Run], selected: frozenset[str] | None) -> tuple[Samples, dict[str, int], set[str]]:
    samples: Samples = {}
    excluded = dict.fromkeys(EXCLUSIONS, 0)
    known: set[str] = set()
    for run in runs:
        reason = _exclusion(run, selected)
        if reason is not None:
            excluded[reason] += 1
        if run.model is None or reason in ("unattributed", "mixed_model"):
            continue
        known.add(run.model)
        if reason is None:
            assert run.task is not None and run.mode is not None
            sample = (run.reward == 1, run.tokens_in, run.tokens_out)
            samples.setdefault((run.task, run.mode), {}).setdefault(run.model, []).append(sample)
    if len(samples) > MAX_TASKS:
        raise ValueError(f"warehouse exceeds {MAX_TASKS} task and mode pairs; restrict --task or --mode")
    return samples, excluded, known


def _candidates(known: set[str], selected: frozenset[str] | None, prices: Mapping[str, Price]) -> list[str]:
    unknown = sorted((selected or frozenset()) - known)
    if unknown:
        raise ValueError(f"unknown --model: {', '.join(unknown)}")
    candidates = sorted(known if selected is None else selected)
    if len(candidates) > MAX_MODELS:
        raise ValueError(f"{len(candidates)} candidate models exceed {MAX_MODELS}; restrict with --model")
    unpriced = [model for model in candidates if prices and model not in prices]
    if unpriced:
        raise ValueError(f"missing --price for: {', '.join(unpriced)}")
    return candidates


def _cell(samples: Sequence[Sample], price: Price | None) -> Cell:
    assert 0 < len(samples) <= MAX_RUNS
    passed = sum(sample[0] for sample in samples)
    if price is None:
        costs = [float(tokens_in + tokens_out) for _, tokens_in, tokens_out in samples]
    else:
        costs = [float((tokens_in * price.input_per_mtok + tokens_out * price.output_per_mtok) / MILLION)
                 for _, tokens_in, tokens_out in samples]
    return Cell(len(samples), passed, _r(passed / len(samples)), _r(math.fsum(costs) / len(samples)))


def _task(workload: Workload, samples: Mapping[str, Sequence[Sample]], candidates: Sequence[str],
          prices: Mapping[str, Price], min_pass_rate: float, min_runs: int) -> Task:
    cells = {model: _cell(samples[model], prices.get(model)) for model in candidates if model in samples}
    eligible = [model for model in cells if cells[model].runs >= min_runs]
    sufficient = [model for model in eligible if cells[model].pass_rate >= min_pass_rate]
    oracle = min(eligible, key=lambda model: (-cells[model].pass_rate, cells[model].cost, model)) if eligible else None
    cheapest = min(sufficient, key=lambda model: (cells[model].cost, -cells[model].pass_rate, model)) if sufficient else None
    return Task(workload, cells, tuple(model for model in candidates if model not in eligible), oracle, cheapest)


def _cascade(order: Sequence[str], cells: Mapping[str, Cell]) -> Outcome:
    assert 0 < len(order) <= MAX_MODELS
    miss, cost = 1.0, 0.0
    for model in order:
        cell = cells[model]
        cost += miss * cell.cost
        miss *= 1.0 - cell.pass_rate
    return 1.0 - miss, cost


def _mean(outcomes: Sequence[Outcome]) -> Outcome:
    assert 0 < len(outcomes) <= MAX_TASKS
    return _r(math.fsum(o[0] for o in outcomes) / len(outcomes)), _r(math.fsum(o[1] for o in outcomes) / len(outcomes))


def _verdict(pass_regret: float, cost_regret: float) -> str:
    if pass_regret == 0 and cost_regret == 0:
        return "equal"
    if pass_regret <= 0 and cost_regret <= 0:
        return "dominates"
    if pass_regret >= 0 and cost_regret >= 0:
        return "dominated"
    return "stronger_but_costlier" if pass_regret < 0 else "cheaper_but_weaker"


def _score(name: str, outcome: Outcome, best: Outcome, oracle_pass: float) -> dict[str, Any]:
    pass_rate, cost = outcome
    pass_regret, cost_regret = _r(best[0] - pass_rate), _r(cost - best[1])
    return {"policy": name, "pass_rate": pass_rate, "cost": cost, "cost_per_pass": _r(cost / pass_rate) if pass_rate else None,
            "pass_regret": pass_regret, "cost_regret": cost_regret, "oracle_gap": _r(oracle_pass - pass_rate),
            "verdict": _verdict(pass_regret, cost_regret)}


def _static(tasks: Sequence[Task], sufficient: bool) -> tuple[Outcome, dict[str, int]]:
    outcomes: list[Outcome] = []
    routes: dict[str, int] = {}
    for task in tasks:
        model = (task.cheapest if sufficient else None) or task.oracle
        assert model is not None and not task.missing
        outcomes.append(_cascade((model,), task.cells))
        routes[model] = routes.get(model, 0) + 1
    return _mean(outcomes), dict(sorted(routes.items()))


def _policies(tasks: Sequence[Task], candidates: Sequence[str], max_depth: int, best: Outcome,
              oracle_pass: float) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for depth in range(1, min(max_depth, len(candidates)) + 1):
        for order in permutations(candidates, depth):
            outcome = _mean([_cascade(order, task.cells) for task in tasks])
            rows.append({**_score(">".join(order), outcome, best, oracle_pass), "models": list(order), "depth": depth})
    assert 0 < len(rows) <= MAX_POLICIES
    rows.sort(key=lambda row: (row["pass_regret"], row["cost_regret"], row["depth"], row["policy"]))
    return rows


def _routing(tasks: Sequence[Task], candidates: Sequence[str], max_depth: int) -> dict[str, Any]:
    if not tasks:
        return {"best_single": None, "oracle": None, "cheapest_sufficient": None, "recommended": None,
                "routing_helps": False, "policy_count": 0, "policies": []}
    singles = {model: _mean([_cascade((model,), task.cells) for task in tasks]) for model in candidates}
    name = min(candidates, key=lambda model: (-singles[model][0], singles[model][1], model))
    best = singles[name]
    oracle, oracle_routes = _static(tasks, sufficient=False)
    sufficient, sufficient_routes = _static(tasks, sufficient=True)
    policies = _policies(tasks, candidates, max_depth, best, oracle[0])
    allowed = [row for row in policies if row["pass_regret"] <= 0]
    recommended = min(allowed, key=lambda row: (row["cost"], row["depth"], row["policy"]))
    return {"best_single": {"model": name, "pass_rate": best[0], "cost": best[1], "oracle_gap": _r(oracle[0] - best[0])},
            "oracle": {**_score("oracle", oracle, best, oracle[0]), "routes": oracle_routes},
            "cheapest_sufficient": {**_score("cheapest-sufficient", sufficient, best, oracle[0]), "routes": sufficient_routes,
                                    "fallback_tasks": sum(task.cheapest is None for task in tasks)},
            "recommended": recommended, "routing_helps": recommended["cost_regret"] < 0,
            "policy_count": len(policies), "policies": policies}


def _task_json(task: Task) -> dict[str, Any]:
    return {"task": task.workload[0], "mode": task.workload[1], "evaluated": not task.missing,
            "missing_models": list(task.missing), "oracle": task.oracle, "cheapest_sufficient": task.cheapest,
            "models": {model: cell._asdict() for model, cell in task.cells.items()}}


def _check(report: Mapping[str, Any]) -> None:
    runs, params, recommended = report["runs"], report["params"], report["recommended"]
    assert runs["total"] == runs["used"] + sum(runs["excluded"].values()) and runs["used"] >= 0
    assert report["task_count"] == report["evaluated_tasks"] + len(report["skipped_tasks"]) == len(report["tasks"])
    assert len(report["policies"]) == min(report["policy_count"], params["top"])
    if report["best_single"] is None:
        assert report["evaluated_tasks"] == 0 and report["policy_count"] == 0 and not report["ok"]
        return
    assert report["evaluated_tasks"] > 0 and report["best_single"]["oracle_gap"] >= 0
    assert report["oracle"]["pass_regret"] <= 0 and report["oracle"]["oracle_gap"] == 0
    assert recommended["pass_regret"] <= 0 >= recommended["cost_regret"] and report["routing_helps"] == (recommended["depth"] > 1)
    for row in report["policies"]:
        assert 0 <= row["pass_rate"] <= 1 and row["cost"] >= 0 and 1 <= row["depth"] <= params["max_depth"]


def advise(runs: Sequence[Run], *, prices: Mapping[str, Price] | None = None, models: Sequence[str] = (),
           min_pass_rate: float = DEFAULT_MIN_PASS_RATE, min_runs: int = DEFAULT_MIN_RUNS,
           max_depth: int = DEFAULT_MAX_DEPTH, top: int = DEFAULT_TOP) -> dict[str, Any]:
    assert len(runs) <= MAX_RUNS and math.isfinite(min_pass_rate) and 0 <= min_pass_rate <= 1
    assert 1 <= min_runs <= MAX_RUNS and 1 <= max_depth <= MAX_DEPTH and 1 <= top <= MAX_POLICIES
    prices = prices or {}
    selected = frozenset(models) if models else None
    samples, excluded, known = _collect(runs, selected)
    candidates = _candidates(known, selected, prices)
    tasks = [_task(key, samples[key], candidates, prices, min_pass_rate, min_runs) for key in sorted(samples)]
    evaluated = [task for task in tasks if not task.missing]
    routing = _routing(evaluated, candidates, max_depth)
    unroutable = [{"task": task.workload[0], "mode": task.workload[1]} for task in tasks if task.cheapest is None]
    report = {
        "schema": SCHEMA, "ok": bool(evaluated) and len(evaluated) == len(tasks) and not unroutable,
        "cost_unit": "usd" if prices else "tokens", "models": candidates,
        "params": {"min_pass_rate": min_pass_rate, "min_runs": min_runs, "max_depth": max_depth, "top": top},
        "runs": {"total": len(runs), "used": len(runs) - sum(excluded.values()), "excluded": excluded},
        "task_count": len(tasks), "evaluated_tasks": len(evaluated), "unroutable_tasks": unroutable,
        "skipped_tasks": [{"task": task.workload[0], "mode": task.workload[1], "missing_models": list(task.missing)}
                          for task in tasks if task.missing],
        "tasks": [_task_json(task) for task in tasks],
        **routing, "policies": routing["policies"][:top], "assumptions": list(ASSUMPTIONS),
    }
    _check(report)
    return report


def advise_db(db_path: Path, task: str | None = None, mode: str | None = None, **options: Any) -> dict[str, Any]:
    report = advise(load_runs(db_path, task, mode), **options)
    return {**report, "filters": {"task": task, "mode": mode}}


def _scored_text(label: str, row: Mapping[str, Any]) -> str:
    return (f"{label} pass_rate={row['pass_rate']} cost={row['cost']} pass_regret={row['pass_regret']} "
            f"cost_regret={row['cost_regret']} oracle_gap={row['oracle_gap']} verdict={row['verdict']}")


def format_text(report: Mapping[str, Any]) -> str:
    runs, best = report["runs"], report["best_single"]
    lines = [
        f"schema={report['schema']} ok={report['ok']} cost_unit={report['cost_unit']} tasks={report['task_count']} "
        f"evaluated={report['evaluated_tasks']} models={','.join(report['models']) or 'none'} policy_count={report['policy_count']}",
        f"runs total={runs['total']} used={runs['used']} " + " ".join(f"{name}={runs['excluded'][name]}" for name in EXCLUSIONS),
    ]
    if best is not None:
        recommended, sufficient = report["recommended"], report["cheapest_sufficient"]
        lines.extend([
            f"best_single model={best['model']} pass_rate={best['pass_rate']} cost={best['cost']} "
            f"oracle_gap={best['oracle_gap']}",
            _scored_text("oracle", report["oracle"]),
            _scored_text("cheapest_sufficient", sufficient) + f" fallback_tasks={sufficient['fallback_tasks']}",
            _scored_text(f"recommended policy={recommended['policy']}", recommended) + f" routing_helps={report['routing_helps']}",
        ])
    lines.extend(
        f"task={task['task']} mode={task['mode']} evaluated={task['evaluated']} oracle={task['oracle'] or 'none'} "
        f"cheapest_sufficient={task['cheapest_sufficient'] or 'none'} missing={','.join(task['missing_models']) or 'none'}"
        for task in report["tasks"])
    lines.extend(_scored_text(f"policy={row['policy']} depth={row['depth']}", row) for row in report["policies"])
    return "\n".join(lines)


def _execute(args: argparse.Namespace) -> int:
    if args.out is not None and args.out.resolve() == args.db.resolve():
        raise ValueError("--out must not overwrite the database")
    report = advise_db(args.db, args.task, args.mode, prices=_price_map(args.price), models=args.model, top=args.top,
                       min_pass_rate=args.min_pass_rate, min_runs=args.min_runs, max_depth=args.max_depth)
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
        return _execute(args)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    raise AssertionError("unreachable")


DstRun = tuple[str | None, str, Any, tuple[tuple[str | None, int | None, int | None], ...]]
DST_SEEDS = (20261207, 20261208, 20261209)
DST_TOLERANCE = 2e-6
DST_PLAN: tuple[tuple[str, str, tuple[int, ...], int], ...] = (
    ("easy", "m-cheap", (1, 1, 1, 1), 100), ("easy", "m-big", (1, 1, 1, 1), 1000),
    ("mid", "m-cheap", (1, 0, 1, 0), 100), ("mid", "m-big", (1, 1, 1, 1), 1000),
    ("hard", "m-cheap", (0, 0, 0, 0), 100), ("hard", "m-big", (0, 1, 1, 0), 1000),
)
DST_NOISE: tuple[DstRun, ...] = (
    ("easy", "solo", None, (("m-cheap", 50, 50),)), ("mid", "solo", 1.0, (("m-cheap", 50, 50), ("m-big", 500, 500))),
    ("mid", "solo", 1.0, ()), ("hard", "solo", 1.0, ((None, 5, 5),)), (None, "solo", 1.0, (("m-big", 5, 5),)),
    ("hard", "solo", 1.0, (("m-big", None, 7),)),
)
DST_EXCLUDED = {"unattributed": 3, "mixed_model": 1, "other_model": 0, "unmeasured": 1, "uncosted": 1}


def _dst_plan(rng: random.Random, skip: Workload | None = None) -> list[DstRun]:
    runs: list[DstRun] = []
    for task, model, rewards, tokens in DST_PLAN:
        if (task, model) == skip:
            continue
        for reward in rewards:
            first = rng.randint(0, tokens)
            split = rng.randint(0, first)
            runs.append((task, "solo", float(reward), ((model, split, first - split), (model, tokens - first, 0))))
    return runs


def _dst_write(db: Path, runs: Sequence[DstRun], seed: int) -> Path:
    assert len(runs) <= 64
    rng = random.Random(seed)
    order = rng.sample(list(runs), len(runs))
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, reward, seats) in enumerate(order):
            key = f"run-{rng.randrange(16**8):08x}-{index:03d}"
            conn.execute("INSERT INTO runs(run_key,label,task,mode,reward) VALUES (?,?,?,?,?)", (key, key, task, mode, reward))
            conn.executemany("INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)",
                             [(key, f"seat{number}", *seat) for number, seat in enumerate(seats)])
    return db


def _dst_rejects(action: Callable[[], Any], label: str) -> None:
    try:
        action()
    except ValueError:
        return
    raise AssertionError(f"accepted {label}")


def _dst_core(db: Path) -> dict[str, Any]:
    report = advise_db(db, mode="solo")
    assert report["cost_unit"] == "tokens" and report["models"] == ["m-big", "m-cheap"] and not report["ok"]
    assert report["runs"] == {"total": 24, "used": 24, "excluded": dict.fromkeys(EXCLUSIONS, 0)}
    assert report["best_single"] == {"model": "m-big", "pass_rate": 0.833333, "cost": 1000.0, "oracle_gap": 0.0}
    oracle, sufficient = report["oracle"], report["cheapest_sufficient"]
    assert (oracle["pass_rate"], oracle["cost"], oracle["cost_regret"], oracle["verdict"]) == (0.833333, 700.0, -300.0, "dominates")
    assert oracle["routes"] == {"m-big": 2, "m-cheap": 1} == sufficient["routes"]
    assert sufficient["fallback_tasks"] == 1 and sufficient["cost"] == 700.0
    rows = {row["policy"]: row for row in report["policies"]}
    assert list(rows) == ["m-cheap>m-big", "m-big", "m-big>m-cheap", "m-cheap"] and report["policy_count"] == 4
    assert [row["verdict"] for row in rows.values()] == ["dominates", "equal", "dominated", "cheaper_but_weaker"]
    cascade = rows["m-cheap>m-big"]
    assert (cascade["pass_rate"], cascade["cost"], cascade["cost_regret"]) == (0.833333, 600.0, -400.0)
    assert rows["m-big>m-cheap"]["cost"] == 1016.666667 and rows["m-cheap"]["pass_regret"] == 0.333333
    assert report["recommended"] == cascade and report["routing_helps"]
    assert report["unroutable_tasks"] == [{"task": "hard", "mode": "solo"}] and report["skipped_tasks"] == []
    picks = [(task["task"], task["oracle"], task["cheapest_sufficient"]) for task in report["tasks"]]
    assert picks == [("easy", "m-cheap", "m-cheap"), ("hard", "m-big", None), ("mid", "m-big", "m-big")]
    return report


def _dst_options(runs: Sequence[Run]) -> None:
    loose = advise(runs, min_pass_rate=0.5)
    sufficient = loose["cheapest_sufficient"]
    assert loose["ok"] and loose["unroutable_tasks"] == [] and sufficient["fallback_tasks"] == 0
    assert (sufficient["pass_rate"], sufficient["cost"], sufficient["verdict"]) == (0.666667, 400.0, "cheaper_but_weaker")
    assert sufficient["routes"] == {"m-big": 1, "m-cheap": 2}
    flat = advise(runs, max_depth=1)
    assert flat["policy_count"] == 2 and flat["recommended"]["policy"] == "m-big" and not flat["routing_helps"]
    short = advise(runs, top=1)
    assert len(short["policies"]) == 1 and short["policy_count"] == 4
    thin = advise(runs, min_runs=5)
    assert thin["best_single"] is None and thin["policies"] == [] and not thin["ok"]
    assert thin["evaluated_tasks"] == 0 and len(thin["skipped_tasks"]) == len(thin["unroutable_tasks"]) == 3
    only = advise(runs, models=["m-big"])
    assert only["models"] == ["m-big"] and only["runs"]["excluded"]["other_model"] == 12
    assert only["policy_count"] == 1 and only["recommended"]["verdict"] == "equal"
    empty = advise([])
    assert not empty["ok"] and empty["models"] == [] and empty["tasks"] == [] and empty["best_single"] is None
    assert format_text(empty).startswith("schema=1 ok=False cost_unit=tokens tasks=0 evaluated=0 models=none")
    big = Price(Decimal(10), Decimal(10))
    priced = advise(runs, prices={"m-cheap": Price(Decimal(1), Decimal(1)), "m-big": big})
    assert priced["cost_unit"] == "usd" and priced["best_single"]["cost"] == 0.01
    recommended = priced["recommended"]
    assert (recommended["policy"], recommended["cost"], recommended["cost_regret"]) == ("m-cheap>m-big", 0.0051, -0.0049)
    spike = advise(runs, prices={"m-cheap": Price(Decimal(200), Decimal(200)), "m-big": big})
    assert spike["recommended"]["policy"] == "m-big" and not spike["routing_helps"]
    assert {row["policy"]: row["verdict"] for row in spike["policies"]}["m-cheap>m-big"] == "dominated"
    lone = advise([Run("t", "solo", 1.0, 1, "m", 0, 0, 1_000_000, 500_000)], prices={"m": Price(Decimal(2), Decimal(4))})
    assert lone["ok"] and lone["tasks"][0]["models"]["m"] == {"runs": 1, "passed": 1, "pass_rate": 1.0, "cost": 4.0}
    _dst_rejects(lambda: advise(runs, prices={"m-big": big}), "a candidate without a price")
    _dst_rejects(lambda: advise(runs, models=["m-absent"]), "an unknown model")
    extra = [Run("easy", "solo", 1.0, 1, f"m-extra-{index}", 0, 0, 10, 10) for index in range(MAX_MODELS - 1)]
    _dst_rejects(lambda: advise([*runs, *extra]), "more candidate models than the bound")
    bounded = advise([*runs, *extra], models=["m-big", "m-cheap"])
    assert bounded["runs"]["excluded"]["other_model"] == len(extra) and bounded["policies"] == advise(runs)["policies"]


def _dst_faults(root: Path, core: Mapping[str, Any]) -> None:
    rng = random.Random(DST_SEEDS[0])
    hole = advise_db(_dst_write(root / "hole.db", _dst_plan(rng, skip=("mid", "m-big")), DST_SEEDS[0]))
    assert hole["skipped_tasks"] == [{"task": "mid", "mode": "solo", "missing_models": ["m-big"]}]
    assert hole["evaluated_tasks"] == 2 and not hole["ok"] and hole["best_single"]["pass_rate"] == 0.75
    team: DstRun = ("easy", "team", 1.0, (("m-big", 500, 500),))
    mixed = _dst_write(root / "modes.db", [*_dst_plan(rng), team], DST_SEEDS[1])
    both = advise_db(mixed)
    assert both["skipped_tasks"] == [{"task": "easy", "mode": "team", "missing_models": ["m-cheap"]}]
    assert both["task_count"] == 4 and both["evaluated_tasks"] == 3 and both["policies"] == core["policies"]
    solo = advise_db(mixed, mode="solo")
    assert solo["skipped_tasks"] == [] and solo["filters"] == {"task": None, "mode": "solo"}
    assert advise_db(mixed, task="easy", mode="solo")["task_count"] == 1
    assert advise_db(mixed, task="absent")["runs"]["total"] == 0
    for label, bad in (("negative seat tokens", ("easy", "solo", 1.0, (("m-big", -5, 10),))),
                       ("a text reward", ("easy", "solo", "pass", (("m-big", 5, 10),)))):
        broken = _dst_write(root / "broken.db", [*_dst_plan(rng), bad], DST_SEEDS[2])
        _dst_rejects(lambda broken=broken: load_runs(broken), label)
    _dst_rejects(lambda: load_runs(root / "absent.db"), "a missing database")
    assert not (root / "absent.db").exists()
    expected = canon({key: value for key, value in core.items() if key != "runs"})
    for seed in DST_SEEDS:
        runs = [*_dst_plan(random.Random(seed)), *DST_NOISE]
        report = advise_db(_dst_write(root / f"noise-{seed}.db", runs, seed), mode="solo")
        assert report["runs"] == {"total": 30, "used": 24, "excluded": DST_EXCLUDED}, seed
        assert canon({key: value for key, value in report.items() if key != "runs"}) == expected, seed


def _dst_invariants(seed: int) -> None:
    rng = random.Random(seed)
    runs: list[Run] = []
    for task in ("t0", "t1", "t2", "t3"):
        for index, model in enumerate(("m-a", "m-b", "m-c")):
            rate, size = rng.choice((0.0, 0.25, 0.5, 0.75, 1.0)), 10 ** (index + 2)
            runs.extend(Run(task, "solo", float(rng.random() < rate), 1, model, 0, 0, rng.randint(size, 2 * size),
                            rng.randint(0, size)) for _ in range(rng.randint(2, 5)))
    report = advise(runs, max_depth=3, top=MAX_POLICIES, min_pass_rate=0.0)
    rng.shuffle(runs)
    assert canon(advise(runs, max_depth=3, top=MAX_POLICIES, min_pass_rate=0.0)) == canon(report), seed
    assert report["ok"] and report["policy_count"] == len(report["policies"]) == 15, seed
    rows = {tuple(row["models"]): row for row in report["policies"]}
    assert rows[(report["best_single"]["model"],)]["verdict"] == "equal", seed
    for order, row in rows.items():
        singles = [rows[(model,)] for model in order]
        assert row["pass_rate"] >= max(single["pass_rate"] for single in singles), (seed, order)
        assert abs(row["pass_rate"] - rows[tuple(sorted(order))]["pass_rate"]) <= DST_TOLERANCE, (seed, order)
        ceiling = math.fsum(single["cost"] for single in singles) + DST_TOLERANCE
        assert singles[0]["cost"] - DST_TOLERANCE <= row["cost"] <= ceiling, (seed, order)
        assert row["oracle_gap"] == _r(report["oracle"]["pass_rate"] - row["pass_rate"]), (seed, order)
    allowed = [row["cost"] for row in rows.values() if row["pass_regret"] <= 0]
    assert report["recommended"]["cost"] == min(allowed), seed


def _dst_cli(root: Path, db: Path, core: Mapping[str, Any]) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--max-depth" in output and "--strict" in output and errors == ""
    base = ["--db", str(db), "--mode", "solo"]
    code, output, errors = _capture(lambda: main([*base, "--json"]))
    assert code == 0 and errors == "" and output == canon(core) + "\n" == canon(json.loads(output)) + "\n"
    code, output, _ = _capture(lambda: main([*base, "--json", "--strict"]))
    assert code == 1 and output == canon(core) + "\n"
    assert _capture(lambda: main([*base, "--strict", "--min-pass-rate", "0.5"]))[0] == 0
    target = root / "nested" / "advice.json"
    code, output, errors = _capture(lambda: main([*base, "--json", "--out", str(target)]))
    assert code == 0 and output == "" == errors and target.read_text(encoding="utf-8") == canon(core) + "\n"
    code, output, errors = _capture(lambda: main(base))
    assert code == 0 and errors == "" and output.startswith("schema=1 ok=False cost_unit=tokens tasks=3 evaluated=3")
    assert "recommended policy=m-cheap>m-big" in output and "routing_helps=True" in output
    assert "task=hard mode=solo evaluated=True oracle=m-big cheapest_sufficient=none missing=none" in output
    assert "policy=m-big depth=1 pass_rate=0.833333 cost=1000.0" in output and "verdict=equal" in output
    priced = [*base, "--price", "m-cheap=1:1", "--price", "m-big=10:10", "--json"]
    code, output, _ = _capture(lambda: main([*priced, "--model", "m-big", "--model", "m-cheap", "--max-depth", "1"]))
    report = json.loads(output)
    assert code == 0 and report["cost_unit"] == "usd" and report["policy_count"] == 2
    garbage = root / "garbage.db"
    garbage.write_text("not a database", encoding="utf-8")
    before = db.read_bytes()
    for argv in ([*base, "--min-pass-rate", "nan"], [*base, "--min-pass-rate", "2"], [*base, "--max-depth", "0"],
                 [*base, "--max-depth", str(MAX_DEPTH + 1)], [*base, "--min-runs", "0"], [*base, "--top", "x"],
                 [*base, "--price", "m-big=1"], [*base, "--price", "m-big=1:1"], [*priced, "--price", "m-big=2:2"],
                 [*base, "--model", "m-absent"], [*base, "--out", str(db)], ["--db", str(garbage)],
                 ["--db", str(root / "missing.db")], ["--mode", "solo"]):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    assert db.read_bytes() == before and not (root / "missing.db").exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = _dst_write(root / "warehouse.db", _dst_plan(random.Random(DST_SEEDS[0])), DST_SEEDS[0])
    core = _dst_core(db)
    runs = load_runs(db)
    assert len(runs) == 24 and canon(advise(runs)) == canon({k: v for k, v in core.items() if k != "filters"})
    _dst_options(runs)
    _dst_faults(root, core)
    for seed in DST_SEEDS:
        _dst_invariants(seed)
    _dst_cli(root, db, core)
    args = build_parser().parse_args(["--db", "d"])
    assert args.min_pass_rate == DEFAULT_MIN_PASS_RATE and args.min_runs == DEFAULT_MIN_RUNS
    assert args.max_depth == DEFAULT_MAX_DEPTH and args.top == DEFAULT_TOP and args.model == [] and args.price == []
    assert args.task is None and args.mode is None and args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

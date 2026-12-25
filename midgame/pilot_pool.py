import argparse
import json
import random
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from midgame.points import TASK_ID
from midgame.spread_design import (
    FAMILIES,
    STATES,
    STEP_MAX,
    TASKS,
    check_tasks,
    read_strict,
    refuse,
    write_new,
)

RESERVES = 2
RUNS_MAX = 4
POOL_MAX = RUNS_MAX * len(FAMILIES) * (TASKS + RESERVES)
MOMENTS = STATES["keep"]
SEED_MAX = 2**64 - 1
OUTCOME_KEYS = {"task", "run", "step", "name", "usable"}
RUN_NAME = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class Asked:
    task: str
    run: int
    step: int


@dataclass(frozen=True)
class Progress:
    moments: tuple[dict, ...]
    asked: tuple[Asked, ...]

    @property
    def leaves(self) -> bool:
        return len(self.moments) < MOMENTS and not self.asked


@dataclass(frozen=True)
class Pool:
    asked: tuple[Asked, ...]
    tasks: dict[str, dict] | None
    left: tuple[str, ...]
    broken: tuple[str, ...]


def check_lists(lists: object) -> dict[str, dict]:
    if not isinstance(lists, dict) or set(lists) != set(FAMILIES):
        raise ValueError(f"the task lists do not have the families {' and '.join(FAMILIES)}")
    names: list[str] = []
    for family in FAMILIES:
        mine = lists[family]
        good = isinstance(mine, dict) and set(mine) == {"level", "reserve"}
        refuse(good, f"{family} does not have the lists level and reserve")
        for kind, size in (("level", TASKS), ("reserve", RESERVES)):
            good = isinstance(mine[kind], list) and len(mine[kind]) == size
            refuse(good, f"{family} does not have {size} {kind} tasks")
            names += mine[kind]
    good = all(isinstance(name, str) and TASK_ID.fullmatch(name) for name in names)
    refuse(good, "a task name is not a task ID")
    refuse(len(set(names)) == len(names), "a task is in the lists twice")
    return lists


def steps_of(seed: int, task: str) -> list[int]:
    return random.Random(f"midgame-pilot-pool/{seed}/{task}").sample(
        range(1, STEP_MAX + 1), MOMENTS
    )


def build_pool(lists: object, seed: int) -> dict:
    good = check_lists(lists)
    assert type(seed) is int and 0 <= seed <= SEED_MAX
    names = [name for family in FAMILIES for kind in good[family].values() for name in kind]
    return {"seed": seed, "lists": good, "steps": {name: steps_of(seed, name) for name in names}}


def check_pool(pool: object) -> dict:
    if not isinstance(pool, dict) or set(pool) != {"seed", "lists", "steps"}:
        raise ValueError("the pool plan does not have the keys seed, lists and steps")
    seed = pool["seed"]
    refuse(type(seed) is int and 0 <= seed <= SEED_MAX, "the seed of the pool plan is wrong")
    same = build_pool(pool["lists"], seed) == pool
    refuse(same, "the steps of the pool plan are not those of its seed")
    return pool


def check_outcomes(rows: object, pool: dict) -> dict[str, list[dict]]:
    refuse(isinstance(rows, list) and len(rows) <= POOL_MAX, f"more than {POOL_MAX} pool runs")
    assert isinstance(rows, list)
    found: dict[str, list[dict]] = {name: [] for name in pool["steps"]}
    for number, row in enumerate(rows, 1):
        good = isinstance(row, dict) and set(row) == OUTCOME_KEYS and type(row["usable"]) is bool
        good = good and all(type(row[key]) is int for key in ("run", "step"))
        good = good and isinstance(row["name"], str) and bool(RUN_NAME.fullmatch(row["name"]))
        refuse(
            good and isinstance(row["task"], str), f"pool run {number} does not have usable keys"
        )
        refuse(row["task"] in found, f"pool run {number}: {row['task']!r} is not in the pool plan")
        found[row["task"]].append(row)
    names = [(row["task"], row["name"]) for row in rows]
    refuse(len(set(names)) == len(names), "a pool run is there twice")
    return found


def progress_of(task: str, steps: list[int], rows: list[dict]) -> Progress:
    assert len(steps) == MOMENTS and len(set(steps)) == MOMENTS
    given = {row["run"]: row for row in rows}
    refuse(len(given) == len(rows), f"{task} has a run number twice")
    kept: dict[int, dict] = {}
    asked: list[Asked] = []
    run = 0
    for _ in range(RUNS_MAX):
        open_steps = [step for step in steps if step not in kept][: RUNS_MAX - run]
        if not open_steps or asked:
            break
        for step in open_steps:
            run += 1
            row = given.pop(run, None)
            if row is None:
                asked.append(Asked(task, run, step))
                continue
            right = row["step"] == step
            refuse(right, f"{task}, run {run}: step {row['step']}, the plan has step {step}")
            if row["usable"]:
                kept[step] = row
    assert run <= RUNS_MAX
    refuse(not given, f"{task}: the plan did not ask for run {min(given, default=0)}")
    return Progress(tuple(kept[step] for step in steps if step in kept), tuple(asked))


def table_row(family: str, task: str, moments: tuple[dict, ...]) -> dict:
    assert len(moments) == MOMENTS
    first = min(moments, key=lambda row: row["run"])
    return {
        "family": family,
        "keep": [f"{task}-{row['name']}-s{row['step']}" for row in moments],
        "restart": f"{task}-{first['name']}-s0",
        "original": f"{task}-origin-s0",
    }


def read_pool(plan: object, rows: object) -> Pool:
    pool = check_pool(plan)
    outcomes = check_outcomes(rows, pool)
    asked: list[Asked] = []
    table, left, broken = {}, [], []
    for family in FAMILIES:
        lists = pool["lists"][family]
        waiting = [*lists["level"], *lists["reserve"]]
        active = {t: progress_of(t, pool["steps"][t], outcomes[t]) for t in waiting[:TASKS]}
        gone = [task for task, mine in active.items() if mine.leaves]
        for task in waiting[TASKS:]:
            if len(gone) <= len(active) - TASKS:
                refuse(not outcomes[task], f"the reserve task {task} ran, but no task left for it")
                continue
            active[task] = progress_of(task, pool["steps"][task], outcomes[task])
            gone += [task] if active[task].leaves else []
        stay = {task: mine for task, mine in active.items() if not mine.leaves}
        assert len(stay) <= TASKS
        broken += [family] if len(stay) < TASKS else []
        left += gone
        asked += [run for mine in stay.values() for run in mine.asked]
        ready = {task: mine.moments for task, mine in stay.items() if not mine.asked}
        table |= {task: table_row(family, task, moments) for task, moments in ready.items()}
    done = not asked and not broken
    tasks = check_tasks(table) if done else None
    return Pool(() if broken else tuple(asked), tasks, tuple(left), tuple(broken))


def show(found: Pool) -> None:
    for task in found.left:
        print(f"LEFT: {task} has fewer than {MOMENTS} usable moments after {RUNS_MAX} pool runs")
    for run in found.asked:
        print(f"RUN: {run.task} run {run.run} step {run.step}")
    for family in found.broken:
        print(f"RESULT: no result: the family {family} is repaired first")


def act(args: argparse.Namespace) -> int:
    if args.command == "plan":
        lists = read_strict(args.tasks.read_text(encoding="utf-8"))
        write_new(args.pool, json.dumps(build_pool(lists, args.seed), indent=1) + "\n")
        return 0
    lines = args.outcomes.read_text(encoding="utf-8").splitlines()
    refuse(len(lines) <= POOL_MAX, f"{args.outcomes.name} has more than {POOL_MAX} pool runs")
    pool = read_strict(args.pool.read_text(encoding="utf-8"))
    found = read_pool(pool, [read_strict(line) for line in lines])
    show(found)
    if args.command == "tasks":
        refuse(found.tasks is not None, "the pool is not complete: there is no task table")
        write_new(args.table, json.dumps(found.tasks, indent=1) + "\n")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.pilot_pool")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="draw the 2 steps of each task before the first run")
    plan.add_argument("tasks", type=Path, help="JSON: level and reserve tasks of each family")
    plan.add_argument("pool", type=Path, help="the new pool plan")
    plan.add_argument("--seed", type=int, required=True)
    for name, text in (
        ("next", "print the pool runs that are still needed"),
        ("tasks", "write the task table for spread design"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("pool", type=Path)
        command.add_argument("outcomes", type=Path, help="1 JSON line for each finished pool run")
        if name == "tasks":
            command.add_argument("table", type=Path, help="the new task table")
    args = parser.parse_args(argv)
    if args.command == "plan" and not 0 <= args.seed <= SEED_MAX:
        parser.error("use an unsigned 64-bit seed")
    try:
        return act(args)
    except (OSError, ValueError, RecursionError) as error:
        print(f"pilot_pool: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

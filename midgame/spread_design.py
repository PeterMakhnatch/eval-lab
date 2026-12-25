import json
import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from fractions import Fraction
from pathlib import Path

from midgame.runs import check_rows

FAMILIES = ("repair", "famdata")
KINDS = {("keep", "snapshot"): "keep", ("restart", "snapshot"): "restart"}
KINDS |= {("restart", "original"): "original"}
PLACES = {kind: place for place, kind in KINDS.items()}
BLOCKS = 8
IN_BLOCK = {"keep": 2, "restart": 2, "original": 1}
RUNS = {kind: BLOCKS * count for kind, count in IN_BLOCK.items()}
STATES = {"keep": 2, "restart": 1, "original": 1}
TASKS = 6
SLOTS = len(FAMILIES) * TASKS * sum(IN_BLOCK[kind] * STATES[kind] for kind in STATES)
PLANNED = BLOCKS * SLOTS
STEP_MAX = 12
ATTEMPTS_MAX = 3
ROWS_MAX = ATTEMPTS_MAX * PLANNED
TASK_KEYS = {"family", "keep", "restart", "original"}
RUN_TEXTS = ("task", "state", "move", "start")
RUN_KEYS = {"block", "slot", *RUN_TEXTS}
TEXT_KEYS = ("job", "family", *RUN_TEXTS)
OTHER_KEYS = ("trial", "attempt", "graded", "reward", "unmeasured_reason", "exception_type")
PASSES_KEY = "snapshot_passes"
Place = tuple[int, int]


@dataclass(frozen=True)
class Cell:
    passed: int
    graded: int
    planned: int
    blocks: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        assert not self.blocks or sum(self.blocks) == self.passed, self
        assert 0 <= self.passed <= self.graded <= self.planned and self.planned > 0, self

    @property
    def lost(self) -> int:
        return self.planned - self.graded

    @property
    def most(self) -> int:
        return self.passed + self.lost

    @property
    def span(self) -> tuple[Fraction, Fraction]:
        return Fraction(self.passed, self.planned), Fraction(self.most, self.planned)


@dataclass(frozen=True)
class Task:
    name: str
    family: str
    restart: Cell
    original: Cell


@dataclass(frozen=True)
class Moment:
    name: str
    task: Task
    keep: Cell
    passes: bool | None


def refuse(good: bool, text: str) -> None:
    if not good:
        raise ValueError(text)


def one_object(pairs: list[tuple[str, object]]) -> dict:
    twice = [key for key, times in Counter(key for key, _ in pairs).items() if times > 1]
    refuse(not twice, f"the key {', '.join(map(repr, twice))} is there twice")
    return dict(pairs)


def exact_number(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except DecimalException as error:
        raise ValueError(f"the number {text[:40]} cannot be read") from error
    refuse(value.is_finite(), f"the number {text[:40]} is not finite")
    return value


def no_constant(name: str) -> None:
    raise ValueError(f"the file has the value {name}")


def read_strict(text: str) -> object:
    return json.loads(
        text,
        object_pairs_hook=one_object,
        parse_float=exact_number,
        parse_constant=no_constant,
    )


def read_lines(data: bytes) -> list:
    lines = data.decode("utf-8").removesuffix("\n").split("\n")
    refuse(len(lines) <= ROWS_MAX, f"the export has {len(lines)} rows, more than {ROWS_MAX}")
    return [read_strict(line) for line in lines]


def write_new(path: Path, text: str) -> None:
    if path.exists():
        same = path.read_text(encoding="utf-8") == text
        refuse(same, f"{path.name} exists with another content: move it first")
        return
    with path.open("x", encoding="utf-8") as file:
        file.write(text)


def is_state(state: object, task: str, steps: tuple[str, ...]) -> bool:
    parts = state.rsplit("-", 2) if isinstance(state, str) else []
    return len(parts) == 3 and parts[0] == task and bool(parts[1]) and parts[2] in steps


def check_tasks(tasks: object) -> dict[str, dict]:
    if not isinstance(tasks, dict):
        raise ValueError("the tasks of the design are not a table")
    seen: list[str] = []
    for name, task in tasks.items():
        good = isinstance(task, dict) and set(task) == TASK_KEYS and bool(name)
        refuse(good, f"the task {name!r} does not have the keys {', '.join(sorted(TASK_KEYS))}")
        refuse(task["family"] in FAMILIES, f"{name}: unknown family {task['family']!r}")
        keep, restart, original = task["keep"], task["restart"], task["original"]
        steps = tuple(f"s{step}" for step in range(1, STEP_MAX + 1))
        good = isinstance(keep, list) and len(keep) == STATES["keep"]
        good = good and all(is_state(state, name, steps) for state in keep)
        refuse(good, f"{name} does not have {STATES['keep']} KEEP states of steps 1 to {STEP_MAX}")
        origin = f"{name}-origin-s0"
        good = is_state(restart, name, ("s0",)) and restart != origin
        refuse(good, f"{name}: {restart!r} is no step-0 snapshot state")
        refuse(original in (name, origin), f"{name}: {original!r} is no original-image state")
        seen += [*keep, restart, original]
    refuse(len(set(seen)) == len(seen), "a state is in the design twice")
    for family in FAMILIES:
        found = sum(task["family"] == family for task in tasks.values())
        refuse(found == TASKS, f"the family {family} has {found} tasks, not {TASKS}")
    return tasks


def block_runs(tasks: dict[str, dict]) -> list[dict]:
    runs = []
    for name in sorted(tasks):
        for kind, times in IN_BLOCK.items():
            states = tasks[name][kind] if kind == "keep" else [tasks[name][kind]]
            move, start = PLACES[kind]
            for state in sorted(states):
                run = {"task": name, "state": state, "move": move, "start": start}
                runs += [dict(run) for _ in range(times)]
    assert len(runs) == SLOTS
    return runs


def build_design(tasks: object, seed: int) -> dict:
    good = check_tasks(tasks)
    assert type(seed) is int and seed >= 0
    rng, schedule = random.Random(f"midgame-spread-design/{seed}"), []
    for block in range(1, BLOCKS + 1):
        runs = block_runs(good)
        rng.shuffle(runs)
        schedule += [{"block": block, "slot": slot, **run} for slot, run in enumerate(runs, 1)]
    design = {"seed": seed, "tasks": good, "schedule": schedule}
    assert len(check_design(design)) == PLANNED
    return design


def check_design(design: object) -> dict[Place, dict]:
    if not isinstance(design, dict) or set(design) != {"seed", "tasks", "schedule"}:
        raise ValueError("the design does not have the keys seed, tasks and schedule")
    refuse(type(design["seed"]) is int, "the seed of the design is not a whole number")
    tasks, schedule = check_tasks(design["tasks"]), design["schedule"]
    good = isinstance(schedule, list) and len(schedule) == PLANNED
    refuse(good, f"the schedule does not have {PLANNED} runs")
    plan: dict[Place, dict] = {}
    blocks = defaultdict(Counter)
    for place, run in enumerate(schedule, 1):
        good = isinstance(run, dict) and set(run) == RUN_KEYS
        good = good and all(isinstance(run[key], str) for key in RUN_TEXTS)
        good = good and all(type(run[key]) is int for key in ("block", "slot"))
        refuse(good, f"planned run {place} does not have the keys of a run")
        block, slot = run["block"], run["slot"]
        good = 1 <= block <= BLOCKS and 1 <= slot <= SLOTS and (block, slot) not in plan
        refuse(good, f"planned run {place}: block {block}, slot {slot} is wrong or used twice")
        plan[block, slot] = run
        blocks[block][tuple(run[key] for key in RUN_TEXTS)] += 1
    wanted = Counter(tuple(run[key] for key in RUN_TEXTS) for run in block_runs(tasks))
    for block in range(1, BLOCKS + 1):
        refuse(blocks[block] == wanted, f"block {block} of the design has other runs than the plan")
    return plan


def check_reward(where: str, row: dict) -> None:
    graded, reward = row["graded"], row["reward"]
    refuse(type(graded) is bool, f"{where}: graded is not true or false")
    refuse(not graded or bool(row["trial"]), f"{where} is graded and names no trial")
    if reward is None:
        refuse(not graded, f"{where} is graded without a reward")
        return
    good = type(reward) in (int, Decimal) and 0 <= reward <= 1
    refuse(good, f"{where} has the reward {str(reward)[:40]}, not a number from 0 to 1")


def check_row(place: int, row: object, plan: dict[Place, dict], tasks: dict) -> tuple[Place, dict]:
    where = f"row {place}"
    if not isinstance(row, dict):
        raise ValueError(f"{where} is not a run")
    missing = [key for key in ("block", "slot", *TEXT_KEYS, *OTHER_KEYS) if key not in row]
    refuse(not missing, f"{where} has no key {', '.join(missing)}")
    for key in TEXT_KEYS:
        refuse(isinstance(row[key], str) and bool(row[key]), f"{where}: {key} is not a text")
    for key in ("trial", "unmeasured_reason", "exception_type"):
        refuse(row[key] is None or isinstance(row[key], str), f"{where}: {key} is not a text")
    for key in ("block", "slot", "attempt"):
        refuse(type(row[key]) is int, f"{where}: {key} is not a whole number")
    run = plan.get((row["block"], row["slot"]))
    if run is None:
        raise ValueError(f"{where}: block {row['block']}, slot {row['slot']} is not planned")
    wanted = {**run, "family": tasks[run["task"]]["family"]}
    for key in ("family", *RUN_TEXTS):
        text = f"{where}: {key} is {row[key]!r}, but the design has {wanted[key]!r}"
        refuse(row[key] == wanted[key], text)
    check_reward(where, row)
    passes = row.get(PASSES_KEY)
    refuse(passes is None or type(passes) is bool, f"{where}: {PASSES_KEY} is not true or false")
    passed = int(row["reward"] == 1) if row["graded"] else None
    return (row["block"], row["slot"]), {**row, "reward": passed}


def last_attempts(rows: list, plan: dict[Place, dict], tasks: dict) -> dict[Place, dict]:
    refuse(0 < len(rows) <= ROWS_MAX, f"the export has {len(rows)} rows, not 1 to {ROWS_MAX}")
    tried: dict[Place, list[dict]] = {place: [] for place in plan}
    clean = []
    for number, raw in enumerate(rows, 1):
        place, row = check_row(number, raw, plan, tasks)
        tried[place].append(row)
        clean.append(row)
    check_rows(clean)
    missing = [place for place, mine in tried.items() if not mine]
    if missing:
        block, slot = missing[0]
        text = f"{len(missing)} planned runs have no row, first block {block}, slot {slot}"
        raise ValueError(f"the export is not complete: {text}")
    for (block, slot), mine in tried.items():
        mine.sort(key=lambda row: row["attempt"])
        found, where = [row["attempt"] for row in mine], f"block {block}, slot {slot}"
        good = found == list(range(1, len(mine) + 1)) and len(mine) <= ATTEMPTS_MAX
        refuse(good, f"{where} has the attempts {found}, not 1 to {ATTEMPTS_MAX} in order")
        repeated = any(row["graded"] for row in mine[:-1])
        refuse(not repeated, f"{where} repeats a run that has a grade")
    assert len(tried) == PLANNED
    return {place: mine[-1] for place, mine in tried.items()}


def cell_of(kind: str, rows: list[dict]) -> Cell:
    assert len(rows) == RUNS[kind], f"{kind} has {len(rows)} runs"
    good = Counter(row["block"] for row in rows if row["reward"] == 1)
    blocks = tuple(good[block] for block in range(1, BLOCKS + 1))
    return Cell(sum(blocks), sum(row["graded"] for row in rows), len(rows), blocks)


def read_pilot(design: object, rows: list) -> list[Moment]:
    plan = check_design(design)
    assert isinstance(design, dict)
    tasks, states = design["tasks"], defaultdict(list)
    for row in last_attempts(rows, plan, tasks).values():
        states[row["state"]].append(row)
    told: dict[str, set] = defaultdict(set)
    for row in rows:
        told[row["state"]].add(row.get(PASSES_KEY))
    moments = []
    for name, task in sorted(tasks.items()):
        restart, original = (cell_of(kind, states[task[kind]]) for kind in ("restart", "original"))
        found = Task(name, task["family"], restart, original)
        for state in sorted(task["keep"]):
            refuse(len(told[state]) == 1, f"{state} has more than 1 value of {PASSES_KEY}")
            passes = next(iter(told[state]))
            moments.append(Moment(state, found, cell_of("keep", states[state]), passes))
    known = sum(moment.passes is not None for moment in moments)
    refuse(known in (0, len(moments)), f"only {known} of {len(moments)} moments tell {PASSES_KEY}")
    assert len(moments) == len(FAMILIES) * TASKS * STATES["keep"]
    return sorted(moments, key=lambda moment: (FAMILIES.index(moment.task.family), moment.name))

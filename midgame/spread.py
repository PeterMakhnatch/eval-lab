import argparse
import hashlib
import itertools
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

from midgame.moments import GRADED_MIN, as_grades, mean
from midgame.runs import check_rows, number
from midgame.verdict import count

FAMILIES = ("repair", "famdata")
BOTH = "both"
KINDS = {("keep", "snapshot"): "keep", ("restart", "snapshot"): "restart"}
KINDS |= {("restart", "original"): "original"}
RUNS = {"keep": 16, "restart": 16, "original": 8}
STATES = {"keep": 2, "restart": 1, "original": 1}
TASKS = 6
STEP_MAX = 12
ATTEMPTS_MAX = 3
ROWS_MAX = ATTEMPTS_MAX * len(FAMILIES) * TASKS * sum(RUNS[kind] * STATES[kind] for kind in RUNS)
PLAN_LIMIT = Fraction(10)
LOST_MAX = Fraction(5, 100)
IMAGE_MAX = Fraction(15, 100)
TEXT_KEYS = ("job", "task", "state", "move", "family", "start")
OTHER_KEYS = ("trial", "attempt", "graded", "reward", "unmeasured_reason", "exception_type")
PASSES_KEY = "snapshot_passes"
Cell = tuple[int, int]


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

    def lead(self) -> Fraction | None:
        keep, restart = rate(self.keep), rate(self.task.restart)
        return None if keep is None or restart is None else keep - restart


@dataclass(frozen=True)
class Spread:
    moments: int
    variance: Fraction
    noise: Fraction

    @property
    def excess(self) -> Fraction:
        return self.variance - self.noise

    @property
    def points(self) -> float:
        return 100 * math.sqrt(max(self.excess, Fraction(0)))


def rate(cell: Cell) -> Fraction | None:
    passed, graded = cell
    assert 0 <= passed <= graded, cell
    return Fraction(passed, graded) if graded >= GRADED_MIN else None


def noise(cell: Cell) -> Fraction:
    passed, graded = cell
    assert 0 <= passed <= graded and graded >= GRADED_MIN, cell
    return Fraction(passed * (graded - passed), graded * graded * (graded - 1))


def spread_of(moments: list[Moment]) -> Spread | None:
    leads = [moment.lead() for moment in moments]
    groups, sizes = defaultdict(list), Counter(moment.task.family for moment in moments)
    freedom = len(moments) - len(sizes)
    if freedom < 1 or None in leads:
        return None
    total = error = Fraction(0)
    for moment, lead in zip(moments, leads, strict=True):
        assert lead is not None
        groups[moment.task.family].append(lead)
        error += noise(moment.keep) * (1 - Fraction(1, sizes[moment.task.family]))
    for values in groups.values():
        total += sum(((value - mean(values)) ** 2 for value in values), Fraction(0))
    for task, shared in Counter(moment.task for moment in moments).items():
        error += noise(task.restart) * shared * (1 - Fraction(shared, sizes[task.family]))
    assert total >= 0 and error >= 0
    return Spread(len(moments), total / freedom, error / freedom)


@lru_cache(maxsize=4096)
def shuffled(sizes: tuple[int, int, int], passed: int) -> tuple[Fraction, Fraction]:
    runs = sum(sizes)
    assert 0 <= passed <= runs and min(sizes) >= 1 and runs <= 3 * max(RUNS.values())
    first = second = 0
    for left, right in itertools.product(range(sizes[0] + 1), range(sizes[1] + 1)):
        rest = passed - left - right
        if 0 <= rest <= sizes[2]:
            parts = (left, right, rest)
            weight = math.prod(map(math.comb, sizes, parts))
            value = distance(sizes, parts)
            first, second = first + weight * value, second + weight * value * value
    ways, unit = math.comb(runs, passed), runs * runs
    center = Fraction(first, ways * unit)
    return center, Fraction(second, ways * unit * unit) - center * center


def distance(sizes: tuple[int, ...], parts: tuple[int, ...]) -> int:
    runs, passed = sum(sizes), sum(parts)
    return sum((runs * part - size * passed) ** 2 for size, part in zip(sizes, parts, strict=True))


def shuffle_score(moments: list[Moment]) -> float | None:
    cells = defaultdict(list)
    for moment in moments:
        cells[moment.task].append(moment.keep)
    value = center = width = Fraction(0)
    for task, keeps in cells.items():
        found = (*keeps, task.restart)
        assert len(found) == 3, f"{task.name} has {len(keeps)} moments"
        if any(graded < GRADED_MIN for _, graded in found):
            return None
        parts, sizes = zip(*found, strict=True)
        first, second = shuffled(sizes, sum(parts))
        value += Fraction(distance(sizes, parts), sum(sizes) ** 2)
        center, width = center + first, width + second
    assert width >= 0
    return float(value - center) / math.sqrt(width) if width > 0 else None


def refuse(good: bool, text: str) -> None:
    if not good:
        raise ValueError(text)


def check_row(place: int, row: object) -> None:
    where = f"row {place}"
    if not isinstance(row, dict):
        raise ValueError(f"{where} is not a run")
    missing = [key for key in (*TEXT_KEYS, *OTHER_KEYS) if key not in row]
    refuse(not missing, f"{where} has no key {', '.join(missing)}")
    for key in TEXT_KEYS:
        refuse(isinstance(row[key], str) and bool(row[key]), f"{where}: {key} is not a text")
    for key in ("trial", "unmeasured_reason", "exception_type"):
        refuse(row[key] is None or isinstance(row[key], str), f"{where}: {key} is not a text")
    refuse(row["family"] in FAMILIES, f"{where}: unknown family {row['family']!r}")
    kind = KINDS.get((row["move"], row["start"]))
    refuse(kind is not None, f"{where}: unknown move {row['move']!r} from {row['start']!r}")
    attempt, graded, reward = row["attempt"], row["graded"], row["reward"]
    good = type(attempt) is int and 1 <= attempt <= ATTEMPTS_MAX
    refuse(good, f"{where}: attempt {attempt!r} is not 1 to {ATTEMPTS_MAX}")
    refuse(type(graded) is bool, f"{where}: graded is not true or false")
    if graded:
        refuse(bool(row["trial"]), f"{where} is graded and names no trial")
        good = type(reward) in (int, float) and 0 <= reward <= 1 and number(reward) is not None
        refuse(good, f"{where} is graded with the reward {reward!r}")
    passes = row.get(PASSES_KEY)
    refuse(passes is None or type(passes) is bool, f"{where}: {PASSES_KEY} is not true or false")
    check_state(where, row)


def check_state(where: str, row: dict) -> None:
    kind, state, task = KINDS[row["move"], row["start"]], row["state"], row["task"]
    if kind == "original":
        refuse(state == task, f"{where}: the state {state!r} is not the original task {task!r}")
        return
    steps = ("s0",) if kind == "restart" else tuple(f"s{n}" for n in range(1, STEP_MAX + 1))
    parts = state.rsplit("-", 2)
    good = len(parts) == 3 and parts[0] == task and bool(parts[1]) and parts[2] in steps
    refuse(good, f"{where}: {state!r} is no {kind} state of {task!r}")


def cell_of(name: str, kind: str, rows: list[dict]) -> Cell:
    tried = Counter(row["attempt"] for row in rows)
    lost = Counter(row["attempt"] for row in rows if not row["graded"])
    refuse(tried[1] == RUNS[kind], f"{name} has {tried[1]} {kind} runs, not {RUNS[kind]}")
    for attempt in range(2, ATTEMPTS_MAX + 1):
        text = f"{name} repeats {tried[attempt]} {kind} runs, but {lost[attempt - 1]} were lost"
        refuse(tried[attempt] <= lost[attempt - 1], text)
    passed, graded = count(as_grades(rows))
    assert passed <= graded <= RUNS[kind], f"{name}: {passed}/{graded}"
    return passed, graded


def passes_of(name: str, rows: list[dict]) -> bool | None:
    told = {row.get(PASSES_KEY) for row in rows}
    refuse(len(told) == 1, f"{name} has more than 1 value of {PASSES_KEY}")
    return told.pop()


def read_task(name: str, rows: list[dict]) -> list[Moment]:
    families = sorted({row["family"] for row in rows})
    refuse(len(families) == 1, f"{name} is in {len(families)} families")
    states = defaultdict(lambda: defaultdict(list))
    for row in rows:
        states[KINDS[row["move"], row["start"]]][row["state"]].append(row)
    for kind, wanted in STATES.items():
        found = len(states[kind])
        refuse(found == wanted, f"{name} has {found} {kind} states, not {wanted}")
    cells = {
        kind: {state: cell_of(state, kind, mine) for state, mine in sorted(states[kind].items())}
        for kind in RUNS
    }
    (restart,), (original,) = cells["restart"].values(), cells["original"].values()
    task = Task(name, families[0], restart, original)
    return [
        Moment(state, task, cell, passes_of(state, states["keep"][state]))
        for state, cell in cells["keep"].items()
    ]


def read_pilot(rows: list) -> list[Moment]:
    refuse(0 < len(rows) <= ROWS_MAX, f"the export has {len(rows)} rows, not 1 to {ROWS_MAX}")
    for place, row in enumerate(rows, 1):
        check_row(place, row)
    check_rows(rows)
    tasks = defaultdict(list)
    for row in rows:
        tasks[row["task"]].append(row)
    moments = [moment for name in sorted(tasks) for moment in read_task(name, tasks[name])]
    for family in FAMILIES:
        found = len({moment.task for moment in moments if moment.task.family == family})
        refuse(found == TASKS, f"the family {family} has {found} tasks, not {TASKS}")
    told = sum(moment.passes is not None for moment in moments)
    refuse(told in (0, len(moments)), f"only {told} of {len(moments)} moments tell {PASSES_KEY}")
    assert len(moments) == len(FAMILIES) * TASKS * STATES["keep"]
    return sorted(moments, key=lambda moment: (FAMILIES.index(moment.task.family), moment.name))


def tasks_of(moments: list[Moment]) -> list[Task]:
    return list(dict.fromkeys(moment.task for moment in moments))


def lost_runs(moments: list[Moment]) -> dict[str, tuple[int, int]]:
    tasks, found = tasks_of(moments), {}
    cells = {"keep": [moment.keep for moment in moments]}
    cells |= {"restart": [t.restart for t in tasks], "original": [t.original for t in tasks]}
    for kind, mine in cells.items():
        planned = RUNS[kind] * len(mine)
        found[kind] = (planned - sum(graded for _, graded in mine), planned)
        assert 0 <= found[kind][0] <= planned
    lost, planned = (sum(column) for column in zip(*found.values(), strict=True))
    return {**found, "all": (lost, planned)}


def image_gap(moments: list[Moment]) -> dict[str, Fraction | None]:
    rates: dict[str, Fraction | None] = {}
    for kind in ("restart", "original"):
        cells = [getattr(task, kind) for task in tasks_of(moments)]
        passed, graded = (sum(column) for column in zip(*cells, strict=True))
        rates[kind] = Fraction(passed, graded) if graded else None
    first, second = rates["restart"], rates["original"]
    known = first is not None and second is not None
    return {**rates, "difference": first - second if known else None}


def group_report(moments: list[Moment]) -> dict:
    leads = [lead for moment in moments if (lead := moment.lead()) is not None]
    told = all(moment.passes is not None for moment in moments)
    unsolved = [moment for moment in moments if moment.passes is False]
    return {
        "moments": len(moments),
        "mean_d": mean(leads) if len(leads) == len(moments) else None,
        "spread": spread_of(moments),
        "already_pass": len(moments) - len(unsolved) if told else None,
        "spread_without_already_pass": spread_of(unsolved) if told else None,
        "shuffle_score": shuffle_score(moments),
        "lost": lost_runs(moments),
        "image": image_gap(moments),
    }


def problems_of(moments: list[Moment], groups: dict[str, dict]) -> list[str]:
    found = []
    for family in FAMILIES:
        lost, planned = groups[family]["lost"]["all"]
        if Fraction(lost, planned) > LOST_MAX:
            found.append(f"{family} lost {lost} of {planned} runs, more than {float(LOST_MAX):.0%}")
    few = [moment.name for moment in moments if moment.lead() is None]
    if few:
        found.append(f"fewer than {GRADED_MIN} graded runs in a cell of {', '.join(few)}")
    gap = groups[BOTH]["image"]["difference"]
    if gap is None:
        found.append("the image check has no graded run")
    elif abs(gap) > IMAGE_MAX:
        limit = f"{float(100 * IMAGE_MAX):.0f}"
        found.append(f"the image check differs by {signed(gap)} points, more than {limit}")
    return found


def decide(spread: Spread | None, limit: Fraction, problems: list[str]) -> tuple[str, str]:
    assert 0 < limit <= 100
    if problems:
        return "no result", "; ".join(problems)
    assert spread is not None, "a pilot without a problem has a spread"
    small = spread.excess < (limit / 100) ** 2
    text = f"the spread {spread.points:.2f} is {'under' if small else 'not under'} {float(limit):g} points"
    return "do not buy" if small else "go on", text


def report(rows: list, limit: Fraction = PLAN_LIMIT) -> dict:
    moments = read_pilot(rows)
    groups = {
        family: group_report([moment for moment in moments if moment.task.family == family])
        for family in FAMILIES
    }
    groups[BOTH] = group_report(moments)
    result, reason = decide(groups[BOTH]["spread"], limit, problems_of(moments, groups))
    table = [
        {
            "moment": moment.name,
            "family": moment.task.family,
            "keep": moment.keep,
            "restart": moment.task.restart,
            "d": moment.lead(),
            PASSES_KEY: moment.passes,
        }
        for moment in moments
    ]
    plan = limit == PLAN_LIMIT
    rule = {"limit_points": limit, "limit_of_the_plan": plan, "result": result, "reason": reason}
    return {**rule, "groups": groups, "moments": table}


def exact(value: object) -> object:
    if isinstance(value, Fraction):
        return str(value)
    assert isinstance(value, Spread), type(value).__name__
    return {
        "moments": value.moments,
        "V": value.variance,
        "N": value.noise,
        "V_minus_N": value.excess,
        "spread_points": round(value.points, 4),
    }


def signed(value: Fraction | None) -> str:
    return "unmeasured" if value is None else f"{float(100 * value):+.1f}"


def percent(value: Fraction | None) -> str:
    return "unmeasured" if value is None else f"{float(value):.1%}"


def spread_text(spread: Spread | None) -> str:
    if spread is None:
        return "no number"
    square = [f"{float(10_000 * value):.1f}" for value in (spread.variance, spread.noise)]
    return f"{spread.points:.2f} points (V {square[0]}, N {square[1]}, {spread.moments} moments)"


def show_group(name: str, group: dict) -> None:
    solved, score, image = group["already_pass"], group["shuffle_score"], group["image"]
    print(f"{name}: {group['moments']} moments, mean d {signed(group['mean_d'])} points")
    print(f"  spread: {spread_text(group['spread'])}")
    if solved is None:
        print(f"  without moments that already pass: not told (no key {PASSES_KEY})")
    else:
        rest = spread_text(group["spread_without_already_pass"])
        print(f"  without the {solved} moments that already pass: {rest}")
    print(f"  shuffle score (no rule): {'no number' if score is None else f'{score:.2f}'}")
    lost = [f"{kind} {gone}/{planned}" for kind, (gone, planned) in group["lost"].items()]
    limit = "no limit for both" if name == BOTH else f"limit {float(LOST_MAX):.0%} of all"
    print(f"  lost runs: {', '.join(lost)} ({limit})")
    limit = f"limit {float(100 * IMAGE_MAX):.0f}" if name == BOTH else "no limit for 1 family"
    print(
        f"  image check: snapshot {percent(image['restart'])}, original"
        f" {percent(image['original'])}, difference {signed(image['difference'])} points ({limit})"
    )


def show(found: dict) -> None:
    print(f"{'moment':44} {'family':8} {'KEEP':>7} {'RESTART':>8} {'d':>10}  already passes")
    for row in found["moments"]:
        keep, restart = (f"{passed}/{graded}" for passed, graded in (row["keep"], row["restart"]))
        passes = {None: "not told", True: "yes", False: "no"}[row[PASSES_KEY]]
        cells = f"{keep:>7} {restart:>8} {signed(row['d']):>10}"
        print(f"{row['moment']:44} {row['family']:8} {cells}  {passes}")
    for name, group in found["groups"].items():
        show_group(name, group)
    if not found["limit_of_the_plan"]:
        print(f"WARNING: the limit of the plan is {float(PLAN_LIMIT):g} points, not this limit")


def no_constant(name: str) -> None:
    raise ValueError(f"the export has the value {name}")


def read_lines(data: bytes) -> list:
    lines = data.decode("utf-8").removesuffix("\n").split("\n")
    refuse(len(lines) <= ROWS_MAX, f"the export has {len(lines)} rows, more than {ROWS_MAX}")
    return [json.loads(line, parse_constant=no_constant) for line in lines]


def write_new(path: Path, text: str) -> None:
    if path.exists():
        same = path.read_text(encoding="utf-8") == text
        refuse(same, f"{path.name} exists with another content: move it first")
        return
    with path.open("x", encoding="utf-8") as file:
        file.write(text)


def check(path: Path, limit: Fraction, out: bool) -> int:
    try:
        data = path.read_bytes()
        found = report(read_lines(data), limit)
        if out:
            source = {"input": path.name, "input_sha256": hashlib.sha256(data).hexdigest()}
            text = json.dumps({**source, **found}, indent=1, default=exact) + "\n"
            write_new(path.with_name(f"{path.name}.spread.json"), text)
    except (OSError, ValueError, RecursionError) as error:
        print(f"spread: {type(error).__name__}: {error}", file=sys.stderr)
        print("RESULT: no result: the input is refused")
        return 1
    show(found)
    print(f"RESULT: {found['result']}: {found['reason']}")
    return 0


def limit_of(text: str) -> Fraction:
    try:
        value = Fraction(text)
    except (ValueError, ZeroDivisionError) as error:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from error
    if not 0 < value <= 100:
        raise argparse.ArgumentTypeError("use a limit above 0 and up to 100 points")
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.spread")
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("check", help="apply the stop rule of the spread pilot to its export")
    one.add_argument("export", type=Path, help="the .jsonl rows of the pilot")
    one.add_argument("--limit-points", type=limit_of, default=PLAN_LIMIT)
    one.add_argument("--out", action="store_true", help="write EXPORT.spread.json beside the input")
    args = parser.parse_args(argv)
    return check(args.export, args.limit_points, args.out)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

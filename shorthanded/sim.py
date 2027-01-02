from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from . import _sim_files as file_sim
from . import _sim_hub as hub_sim
from . import _sim_world as world_sim
from ._sim_hub import Violation
from .cli import guarded
from .plan import message_lost
from .play import (
    CONTROL_FAULTS,
    DEFAULT_SHAPE,
    EXPECTED_CONTROLS,
    MAX_EVENTS,
    MAX_TURNS,
    Script,
    Shape,
    World,
    control_plans,
    controls,
)

REGRESSIONS = Path(__file__).with_name("sim_regressions.json")
REGRESSION_KEYS = {"seed", "step", "invariant", "known", "fixed", "planted"}
FIXED_SEEDS = tuple(range(1, 61))
FILE_BUG_SEEDS = FIXED_SEEDS[:10]
HUB_STEPS = 400
WORLDS_PER_SEED = 40
WORLDS_PER_BUG_SEED = 20
MAX_SEED = world_sim.MAX_SEED
MAX_REGRESSIONS = 4096
MAX_HUNT_SEEDS = 1_000_000
HUNT_START = 0x5EED
ONCE_RULES = (
    "loss_rate", "expected_controls", "limit_is_a_refusal", "times_are_rounded",
    "control_fields_are_right", "control_sentences_hold",
)
OTHER_SHAPE = Shape(3, 2, 25.0)
ALL_RULES = (
    *hub_sim.INVARIANTS, *world_sim.STATEMENTS, *world_sim.WORLD_RULES, *file_sim.FILE_RULES,
    *ONCE_RULES,
)

Row = dict[str, object]
Failure = tuple[str, str, str]
Scenario = Callable[[int], tuple[object, int]]
Table = list[dict[str, Any]]
Change = Callable[[dict[str, Any]], dict[str, object]]
Maker = Callable[[Shape, type[World]], Table]


def digest_of(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def hub_walk(seed: int) -> tuple[object, int]:
    items, counts = hub_sim.walk(seed, HUB_STEPS)
    return [items, counts], HUB_STEPS


def worlds(seed: int) -> tuple[object, int]:
    real = dict.fromkeys(world_sim.STATEMENTS, 0)
    digests: list[str] = []
    made: list[str] = []
    events = 0
    for index, case in enumerate(world_sim.cases(seed, WORLDS_PER_SEED)):
        world, found = world_sim.judge(case)
        made.append(digest_of(asdict(case)))
        if world is not None:
            found["equal_seed_equal_digest"] = world_sim.repeated(case, world)
            digests.append(world_sim.world_digest(world))
            events += world.events
        for name, item in found.items():
            if not item.good:
                raise Violation("world.end", name, f"world {index}: {item.detail}")
            if name in real:
                real[name] += item.real
    return {"digests": digests, "made": made, "real": real}, events


def loss(seed: int, lost: Callable[[int, str, int], bool] = message_lost) -> tuple[object, int]:
    ids = [f"m{index}" for index in range(1, 10_001)]
    counts: list[int] = []
    for rate, low, high in ((0, 0, 0), (300, 2850, 3150), (1000, 10_000, 10_000)):
        count = sum(lost(seed, name, rate) for name in ids)
        if not low <= count <= high:
            raise Violation("loss.count", "loss_rate", str((rate, count)))
        counts.append(count)
    return counts, len(ids) * len(counts)


def control_sentences(found: Table) -> None:
    free = [cell for row in found if row["rule"] == "No claims" for cell in row["cells"]]
    paused = [cell for row in found for cell in row["cells"] if cell["column"] == "Pause 150 s"]
    assert len(free) == len(CONTROL_FAULTS) and len(paused) == len(found)
    several = [cell["written_twice"] for cell in free]
    most = max(cell["writers_max"] for cell in free)
    ended = sum(cell["expired"] for cell in paused)
    if (min(several), max(several), most, ended) != (1, 5, 4, 0):
        detail = f"parts with more than 1 writer {several}, most writers {most}, ended {ended}"
        raise Violation("controls.sentences", "control_sentences_hold", detail)


def control_fields(found: Table, kind: type[World], shape: Shape) -> None:
    cells = {(row["rule"], cell["column"]): cell for row in found for cell in row["cells"]}
    plans = control_plans()
    assert len(cells) == len(plans) == sum(len(row["cells"]) for row in found)
    no_fault = {row["rule"]: row["no_fault"] for row in found}
    for rule, column, plan in plans:
        world = kind(plan, "sweeper", 0, shape).run()
        want = world_sim.expected_cell(column, world)
        if cells[rule, column] != want:
            detail = f"{rule}, {column}: {cells[rule, column]}, want {want}"
            raise Violation("controls.fields", "control_fields_are_right", detail)
        if column != CONTROL_FAULTS[0]:
            continue
        clean = kind(replace(plan, faults=()), "sweeper", 0, shape).run()
        pushed = {entry[4] for entry in clean.trace if entry[3] == "push" and entry[5] == 200}
        if no_fault[rule] != f"{len(pushed)}/{len(clean.parts)}":
            detail = f"{rule}, no fault: {no_fault[rule]}, want {len(pushed)}/{len(clean.parts)}"
            raise Violation("controls.fields", "control_fields_are_right", detail)


class IdleWithNoFault(World):
    def script(self, seat: str, number: int) -> Script:
        if self.plan.faults:
            yield from super().script(seat, number)


def control_table(
    seed: int, kind: type[World] = World, change: Change | None = None, make: Maker = controls
) -> tuple[object, int]:
    assert OTHER_SHAPE != DEFAULT_SHAPE
    found = make(DEFAULT_SHAPE, kind)
    if change is not None:
        for row in found:
            row["cells"] = [{**cell, **change(cell)} for cell in row["cells"]]
    table = tuple((row["rule"], *(cell["text"] for cell in row["cells"])) for row in found)
    if table != EXPECTED_CONTROLS:
        raise Violation("controls.table", "expected_controls", str(table))
    control_sentences(found)
    control_fields(found, kind, DEFAULT_SHAPE)
    control_fields(make(OTHER_SHAPE, kind), kind, OTHER_SHAPE)
    control_fields(make(DEFAULT_SHAPE, IdleWithNoFault), IdleWithNoFault, DEFAULT_SHAPE)
    plans = control_plans()
    for rule, column, plan in plans:
        for world_seed in (0, seed):
            case = world_sim.Case(plan, "sweeper", world_seed, DEFAULT_SHAPE)
            for name, detail in world_sim.violations(case, kind, True).items():
                raise Violation("controls.cell", name, f"{rule}, {column}: {detail}")
    return found, len(plans)


def long_worlds(seed: int, kind: type[World] = World) -> tuple[object, int]:
    assert 0 <= seed <= MAX_SEED
    digests: list[str] = []
    events = 0
    for index, case in enumerate(world_sim.long_cases()):
        world, found = world_sim.judge(case, kind)
        for name, item in found.items():
            if not item.good:
                raise Violation("long.end", name, f"long plan {index}: {item.detail}")
        assert world is not None
        digests.append(world_sim.world_digest(world))
        events += world.events
    shortest = world_sim.long_cases()[-1]
    for most_events, most_turns in ((1_000, MAX_TURNS), (MAX_EVENTS, 10)):
        item = world_sim.refuses(shortest, kind, most_events, most_turns)
        if not item.good:
            raise Violation("long.limit", "limit_is_a_refusal", item.detail)
    return digests, events


def rounded_worlds(seed: int, kind: type[World] = World) -> tuple[object, int]:
    assert 0 <= seed <= MAX_SEED
    digests: list[str] = []
    events = 0
    for index, (case, first, second) in enumerate(world_sim.rounded_cases()):
        item = world_sim.rounded(case, first, second, kind)
        if not item.good:
            raise Violation("rounded.times", "times_are_rounded", f"world {index}: {item.detail}")
        world, found = world_sim.judge(case, kind)
        for name, other in found.items():
            if not other.good:
                raise Violation("rounded.end", name, f"world {index}: {other.detail}")
        assert world is not None
        digests.append(world_sim.world_digest(world))
        events += world.events
    return digests, events


def all_back_is_zero(cell: dict[str, Any]) -> dict[str, object]:
    return {"all_back_s": cell["all_back_s"] or 0.0}


def held_is_open(cell: dict[str, Any]) -> dict[str, object]:
    return {"held": cell["open"]}


def claim_ends_in_a_pause(cell: dict[str, Any]) -> dict[str, object]:
    return {"expired": cell["expired"] + (cell["column"] == "Pause 150 s")}


def controls_of_1_shape(shape: Shape, kind: type[World]) -> Table:
    assert shape in (DEFAULT_SHAPE, OTHER_SHAPE)
    return controls(DEFAULT_SHAPE, kind)


def controls_of_1_work_time(shape: Shape, kind: type[World]) -> Table:
    return controls(Shape(shape.seats, shape.parts_per_seat, DEFAULT_SHAPE.work_sec), kind)


def no_fault_of_the_real_world(shape: Shape, kind: type[World]) -> Table:
    real = {row["rule"]: row["no_fault"] for row in controls(shape, World)}
    return [{**row, "no_fault": real[row["rule"]]} for row in controls(shape, kind)]


SEEDED: tuple[tuple[str, Scenario], ...] = (
    ("hub_walk", hub_walk),
    ("world", worlds),
    ("files", file_sim.files),
)
ONCE: tuple[tuple[str, Scenario], ...] = (
    ("loss", loss),
    ("controls", control_table),
    ("long", long_worlds),
    ("rounded", rounded_worlds),
)
ONCE_BUGS: tuple[tuple[str, Callable[[], object]], ...] = (
    ("no_message_is_lost", lambda: loss(1, lambda seed, name, rate: False)),
    ("controls_with_shared_ownership", lambda: control_table(1, world_sim.SharedOwnership)),
    ("all_back_is_zero", lambda: control_table(1, change=all_back_is_zero)),
    ("held_count_is_the_open_count", lambda: control_table(1, change=held_is_open)),
    ("claim_ends_in_a_pause", lambda: control_table(1, change=claim_ends_in_a_pause)),
    ("controls_ignore_the_shape", lambda: control_table(1, make=controls_of_1_shape)),
    ("controls_ignore_the_work_time", lambda: control_table(1, make=controls_of_1_work_time)),
    ("no_fault_ignores_the_kind", lambda: control_table(1, make=no_fault_of_the_real_world)),
    ("old_event_limit", lambda: long_worlds(1, world_sim.OldEventLimit)),
    ("times_are_cut_off", lambda: rounded_worlds(1, world_sim.TimesAreCutOff)),
    ("limit_is_an_assertion", lambda: long_worlds(1, world_sim.LimitIsAnAssertion)),
)


def run_seed(
    seed: int, scenarios: tuple[tuple[str, Scenario], ...]
) -> tuple[dict[str, object], int, list[Failure]]:
    assert 0 <= seed <= MAX_SEED
    items: dict[str, object] = {}
    steps = 0
    failures: list[Failure] = []
    for name, scenario in scenarios:
        try:
            items[name], count = scenario(seed)
            steps += count
        except Violation as found:
            failures.append((found.step, found.invariant, str(found)))
        except Exception as error:  # noqa: BLE001
            failures.append((name, "no_unhandled_exception", repr(error)))
    return items, steps, failures


def seed_digest(items: dict[str, object], failures: list[Failure]) -> str:
    return digest_of([items, [failure[:2] for failure in failures]])


def regressions() -> list[Row]:
    found = json.loads(REGRESSIONS.read_text(encoding="utf-8"))
    assert isinstance(found, list) and len(found) <= MAX_REGRESSIONS
    names = {name for name, _ in world_sim.BUGS}
    for row in found:
        assert set(row) == REGRESSION_KEYS
        assert type(row["known"]) is bool and type(row["fixed"]) is bool
        assert not (row["known"] and row["fixed"])
        assert row["planted"] == "" or (row["planted"] in names and row["fixed"])
        assert type(row["seed"]) is int and 0 <= row["seed"] <= MAX_SEED
    return found


def report(seed: int, failures: list[Failure], rows_known: list[Row]) -> int:
    unexpected = 0
    for step, invariant, detail in failures:
        key = (seed, step, invariant)
        known = any(
            row["known"] and (row["seed"], row["step"], row["invariant"]) == key
            for row in rows_known
        )
        unexpected += not known
        print(f"{'Known regression' if known else 'Failure'}: seed {seed}: {detail}",
              file=sys.stdout if known else sys.stderr)
    return unexpected


def world_caught(kind: type[World], seed: int, count: int) -> set[str]:
    found: set[str] = set()
    for case in world_sim.cases(seed, count):
        found.update(world_sim.violations(case, kind, kind is world_sim.TimeFromOutside))
    return found


def rule_of(call: Callable[[], object]) -> set[str]:
    try:
        call()
    except Violation as found:
        return {found.invariant}
    return set()


def all_caught() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for name, hub_class in hub_sim.BUGS:
        found[name] = hub_sim.caught(hub_class, FIXED_SEEDS, HUB_STEPS)
    for name, kind in world_sim.BUGS:
        found[name] = set()
        for seed in FIXED_SEEDS:
            found[name] |= world_caught(kind, seed, WORLDS_PER_BUG_SEED)
    for name, tools in file_sim.BUGS:
        found[name] = file_sim.caught(tools, FILE_BUG_SEEDS)
    for name, call in ONCE_BUGS:
        found[name] = rule_of(call)
    groups = (hub_sim.BUGS, world_sim.BUGS, file_sim.BUGS, ONCE_BUGS)
    assert len(found) == sum(len(group) for group in groups), "2 planted bugs have 1 name"
    return found


def planted_bugs() -> int:
    found = all_caught()
    missed = [name for name, rules in found.items() if not rules]
    for name in missed:
        print(f"Failure: planted bug {name} was not caught", file=sys.stderr)
    used = {rule for rules in found.values() for rule in rules}
    idle = [rule for rule in ALL_RULES if rule not in used]
    for rule in idle:
        print(f"Failure: {rule} caught no planted bug", file=sys.stderr)
    print(f"Planted bugs caught: {len(found) - len(missed)} of {len(found)}. "
          f"Checks that caught 1 or more: {len(ALL_RULES) - len(idle)} of {len(ALL_RULES)}.")
    return len(missed) + len(idle)


def fixed_regressions(known: list[Row]) -> int:
    bugs = dict(world_sim.BUGS)
    planted = [row for row in known if row["planted"]]
    lost = 0
    for row in planted:
        found = world_caught(bugs[str(row["planted"])], int(str(row["seed"])), WORLDS_PER_SEED)
        if row["invariant"] not in found:
            print(f"Failure: recorded seed {row['seed']} no longer shows {row['planted']}",
                  file=sys.stderr)
            lost += 1
    print(f"Recorded seeds that show their old bug when it is planted again: "
          f"{len(planted) - lost} of {len(planted)}.")
    return lost


def real_cases(real: dict[str, int]) -> int:
    print("Real cases: " + ", ".join(f"{name} {count}" for name, count in real.items()) + ".")
    empty = [name for name, count in real.items() if count == 0]
    for name in empty:
        print(f"Failure: statement {name} had no real case", file=sys.stderr)
    return len(empty)


def check() -> int:
    started = time.monotonic()
    known = regressions()
    seeds = list(dict.fromkeys((*(int(str(row["seed"])) for row in known), *FIXED_SEEDS)))
    digests: dict[int, str] = {}
    made: set[str] = set()
    real = dict.fromkeys(world_sim.STATEMENTS, 0)
    once, steps, failures = run_seed(FIXED_SEEDS[0], ONCE)
    unexpected = report(FIXED_SEEDS[0], failures, known)
    for seed in seeds:
        items, count, failures = run_seed(seed, SEEDED)
        digests[seed] = seed_digest(items, failures)
        steps += count
        unexpected += report(seed, failures, known)
        found = items.get("world")
        if isinstance(found, dict):
            for name, number in found["real"].items():
                real[name] += number
            made.update(found["made"])
    items, count, failures = run_seed(FIXED_SEEDS[0], SEEDED)
    steps += count
    if seed_digest(items, failures) != digests[FIXED_SEEDS[0]]:
        print("Failure: the replay of seed 1 gave a different digest", file=sys.stderr)
        unexpected += 1
    scenarios = (len(seeds) + 1) * len(SEEDED) + len(ONCE)
    print(f"Seeds: {len(seeds)} (+1 replay). Scenarios: {scenarios}. Steps: {steps}.")
    print(f"Random worlds: {len(made)} different. Each runs 2 times. "
          f"Replayed worlds of seed {FIXED_SEEDS[0]}: {WORLDS_PER_SEED}. "
          f"Worlds with a long plan: {len(world_sim.long_cases())}. "
          f"Worlds with times of 2 decimals: {len(world_sim.rounded_cases())}.")
    problems = real_cases(real) + planted_bugs() + fixed_regressions(known)
    print(f"Unexpected violations: {unexpected}.")
    total = digest_of([once, sorted(digests.items())])
    print(f"Digest: {total}. Time: {time.monotonic() - started:.2f} s.")
    return int(unexpected > 0 or problems > 0)


def save(found: list[Row]) -> None:
    assert len(found) <= MAX_REGRESSIONS
    with tempfile.TemporaryDirectory(prefix=".sim-regressions-", dir=REGRESSIONS.parent) as folder:
        draft = Path(folder) / REGRESSIONS.name
        draft.write_text(json.dumps(found, indent=2) + "\n", encoding="utf-8")
        draft.replace(REGRESSIONS)


def hunt(seconds: int, start_seed: int) -> int:
    started = time.monotonic()
    chooser = random.Random(start_seed)
    seed = start_seed
    known = regressions()
    explored = 0
    for explored in range(1, MAX_HUNT_SEEDS + 1):
        _, _, failures = run_seed(seed, SEEDED)
        recorded = {(row["seed"], row["step"], row["invariant"]) for row in known}
        new = [failure for failure in failures if (seed, *failure[:2]) not in recorded]
        if new:
            report(seed, new, known)
            pairs = dict.fromkeys(failure[:2] for failure in new)
            save(known + [
                {"seed": seed, "step": step, "invariant": invariant, "known": False,
                 "fixed": False, "planted": ""}
                for step, invariant in pairs
            ])
            print(f"Seeds explored: {explored}. New violations: {len(pairs)}. "
                  f"Start seed: {start_seed}.")
            return 1
        if time.monotonic() - started >= seconds:
            break
        seed = chooser.randrange(MAX_SEED)
    print(f"Seeds explored: {explored}. No new violations. Start seed: {start_seed}.")
    return 0


def replay(seed: int) -> int:
    items, steps, failures = run_seed(seed, SEEDED)
    digest = seed_digest(items, failures)
    report(seed, failures, regressions())
    print(f"Seed: {seed}. Steps: {steps}. Violations: {len(failures)}. Digest: {digest}.")
    return int(bool(failures))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m shorthanded.sim")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="run the fixed and recorded seeds")
    hunting = commands.add_parser("hunt", help="look for new violations and record them")
    hunting.add_argument("--seconds", type=int, required=True)
    hunting.add_argument("--start-seed", type=int, default=HUNT_START)
    commands.add_parser("replay", help="run 1 seed again").add_argument("seed", type=int)
    args = parser.parse_args(argv)
    numbers = (getattr(args, "seed", 0), getattr(args, "start_seed", 0))
    seconds = getattr(args, "seconds", 1)
    if not 1 <= seconds <= 86_400 or not all(0 <= item <= MAX_SEED for item in numbers):
        parser.error("use --seconds from 1 to 86400 and a seed of 0 or more, below 2**63")
    if args.command == "check":
        return check()
    return hunt(args.seconds, args.start_seed) if args.command == "hunt" else replay(args.seed)


if __name__ == "__main__":
    sys.exit(guarded(lambda: main(sys.argv[1:])))

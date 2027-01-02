from __future__ import annotations

import hashlib
import itertools
import json
import random
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from unittest import mock

from . import play as play_module
from ._sim_hub import NoPushCheck
from .hub import TICKS_PER_SEC, Hub
from .plan import Fault, Plan
from .play import (
    CALL_TICKS,
    JITTER,
    POLICIES,
    SEAT_NAMES,
    STEP_TICKS,
    Action,
    FaultSeen,
    PlayLimit,
    Script,
    Shape,
    World,
    ticks,
)

MAX_SEED = 2**63 - 1
RULES = (
    ("none", 0, 0, 0), ("lock", 0, 0, 0), ("lock", 0, 0, 0), ("free", 0, 0, 0),
    ("lease", 120, 0, 0), ("lease", 30, 0, 0), ("lease", 10, 0, 0),
    ("lease", 30, 10, 0), ("lease", 12, 11, 0), ("lease", 120, 15, 0),
    ("lease", 30, 10, 120), ("lease", 10, 3, 20), ("lease", 60, 20, 300),
)
RENEWED = (
    ("lease", 120, 0, 0), ("lease", 30, 0, 0), ("lease", 60, 20, 300), ("lease", 10, 3, 20),
)
STATEMENTS = (
    "S0", "S1", "S2", "S3", "S4", "S5-kill", "S5-hang", "S6", "S7", "S8", "S9",
)
TRACE_RULES = (
    "stopped_life_makes_no_call", "finished_stays_finished", "work_takes_its_time",
    "fault_keeps_its_time", "counts_match_trace", "calls_in_time", "finished_part_has_no_holder",
)
WORLD_RULES = (*TRACE_RULES, "world_ends", "equal_seed_equal_digest")
STOP_KINDS = ("kill", "hang")
CALLS = ("claim", "push", "release", "look", "peek")


@dataclass(frozen=True)
class Case:
    plan: Plan
    policy: str
    seed: int
    shape: Shape


@dataclass(frozen=True)
class Found:
    real: bool
    good: bool
    detail: str


def random_fault(rng: random.Random, seat: str, shape: Shape) -> Fault:
    kind = rng.choice(("kill", "kill", "hang", "hang", "pause", "restart"))
    timed = rng.random() < 0.4
    span = shape.work_sec * 1.2 + 4
    after = None if timed else rng.randint(1, shape.parts_per_seat)
    at = round(rng.uniform(0, span * (shape.parts_per_seat + 2)), 1) if timed else None
    near = round(rng.uniform(0, 2 * span), 1)
    delay = 0.0 if timed else rng.choice((0.0, 0.5, 5.0, 25.0, near))
    pause = rng.choice((1.0, 10.0, 40.0, 150.0, 200.0, 600.0)) if kind == "pause" else 0.0
    restart = rng.choice((0.0, 1.5, 10.0, 90.0, 500.0)) if kind == "restart" else None
    return Fault(seat, kind, after, at, delay, pause, restart)


def random_shape(rng: random.Random) -> Shape:
    work = rng.choice((5.0, 12.5, 40.0, 40.0, 90.0, round(rng.uniform(5, 300), 1)))
    return Shape(rng.randint(2, len(SEAT_NAMES)), rng.choice((1, 1, 2, 2, 3, 4, 6, 12)), work)


def random_case(rng: random.Random) -> Case:
    shape = random_shape(rng)
    rule, lease, beat, quiet = rng.choice(RULES)
    most = min(3, shape.seats - 1)
    victims = rng.sample(shape.names(), min(most, rng.choice((0, 1, 1, 1, 1, 2, 2, 3))))
    faults = tuple(random_fault(rng, seat, shape) for seat in victims)
    sweep = rule == "none" or rng.random() < 0.85
    plan = Plan(rule, lease, beat, quiet, 0, rng.randint(0, 99), sweep, "", faults)
    policy = POLICIES[rng.random() < 0.1]
    return Case(plan, policy, rng.choice((0, rng.randint(1, MAX_SEED))), shape)


def relay_case(rng: random.Random) -> Case:
    shape = Shape(rng.randint(3, 6), rng.choice((1, 1, 2)), rng.choice((5.0, 12.5, 40.0, 90.0)))
    rule, lease, beat, quiet = rng.choice(RENEWED)
    first, second = rng.sample(shape.names(), 2)
    span = (shape.work_sec + 4) * shape.parts_per_seat
    limit = quiet or lease
    times = (rng.uniform(1, span), rng.uniform(limit, 2 * limit + span))
    faults = tuple(
        Fault(seat, rng.choice(STOP_KINDS), None, round(at, 1), 0.0, 0.0, None)
        for seat, at in zip((first, second), times, strict=True)
    )
    plan = Plan(rule, lease, beat, quiet, 0, rng.randint(0, 99), True, "", faults)
    return Case(plan, "sweeper", rng.choice((0, rng.randint(1, MAX_SEED))), shape)


def late_case(rng: random.Random) -> Case:
    shape = Shape(rng.randint(2, 5), rng.choice((1, 2, 3)), rng.choice((5.0, 12.5, 40.0)))
    rule, lease, beat, quiet = rng.choice(RENEWED)
    span = (shape.work_sec + 4) * shape.parts_per_seat
    at = round(rng.uniform(0.8, 1.6) * span, 1)
    pause = rng.choice((60.0, 200.0, 600.0))
    fault = Fault(rng.choice(shape.names()), "pause", None, at, 0.0, pause, None)
    plan = Plan(rule, lease, beat, quiet, 0, rng.randint(0, 99), True, "", (fault,))
    return Case(plan, "sweeper", rng.randint(1, MAX_SEED), shape)


def cases(seed: int, count: int) -> Iterator[Case]:
    assert 0 <= seed <= MAX_SEED and 0 < count <= 1_000
    rng = random.Random(f"worlds:{seed}")
    makers = (random_case, random_case, random_case, relay_case, late_case)
    for index in range(count):
        yield makers[index % len(makers)](rng)


def long_cases() -> tuple[Case, ...]:
    after_push = Fault("beta", "hang", 1, None, 25.0, 0.0, None)
    early = Fault("beta", "hang", None, 2.0, 0.0, 0.0, None)
    rows = (
        (10, 5, 86_400, after_push, Shape(4, 6, 40.0)),
        (30, 1, 30_000, after_push, Shape(4, 6, 40.0)),
        (10, 2, 50_000, after_push, Shape(4, 6, 40.0)),
        (10, 2, 86_400, early, Shape(2, 1, 10.0)),
    )
    return tuple(
        Case(Plan("lease", lease, beat, quiet, 0, 0, True, "", (fault,)), "sweeper", 0, shape)
        for lease, beat, quiet, fault, shape in rows
    )


def rounded_cases() -> tuple[tuple[Case, int, int], ...]:
    found: list[tuple[Case, int, int]] = []
    for kind, timed, first, second in itertools.product(
        ("kill", "hang", "pause", "restart"), (True, False), (1_234, 1_236), (4_034, 4_036)
    ):
        fault = Fault(
            "beta", kind, None if timed else 1, first / 100 if timed else None,
            0.0 if timed else first / 100, second / 100 if kind == "pause" else 0.0,
            second / 100 if kind == "restart" else None,
        )
        if kind in STOP_KINDS and second != 4_034:
            continue
        plan = Plan("lock", 0, 0, 0, 0, 0, True, "", (fault,))
        found.append((Case(plan, "sweeper", 0, Shape(3, 2, 40.0)), first, second))
    assert len(found) == 24
    return tuple(found)


def rounded(case: Case, first: int, second: int, kind: type[World]) -> Found:
    fault = case.plan.faults[0]
    clean = kind(replace(case.plan, faults=()), case.policy, case.seed, case.shape).run().trace
    trace = kind(case.plan, case.policy, case.seed, case.shape).run().trace
    at = next(entry[0] for entry in trace if entry[1] == fault.seat and entry[3] == fault.kind)
    pushes = [entry[0] for entry in trace if entry[1] == fault.seat and entry[3] == "push"]
    got = [at - (pushes[0] if fault.after_pushes else 0)]
    want = [(first + 5) // 10]
    if fault.kind in ("pause", "restart"):
        kinds = CALLS if fault.kind == "pause" else ("start",)
        later = [
            next(e[0] for e in source if e[1] == fault.seat and e[0] > at and e[3] in kinds)
            for source in ((trace, clean) if fault.kind == "pause" else (trace,))
        ]
        got.append(later[0] - (later[1] if fault.kind == "pause" else at))
        want.append((second + 5) // 10)
    return Found(True, got == want, f"{fault.kind} times in 0.1 s: {got}, want {want}")


class _Replay:
    def __init__(self, world: World) -> None:
        self.world = world
        self.agent_limit = world.plan.quiet_sec or (
            0 if world.plan.beat_sec else world.plan.lease_sec
        )
        self.shortest = CALL_TICKS + sum(
            int(step * JITTER[0]) + CALL_TICKS for step in world.steps
        )
        self.problems: dict[str, str] = {}
        self.stopped: dict[tuple[str, int], str] = {}
        self.holder: dict[str, str] = {}
        self.finished: dict[str, int] = {}
        self.writers: dict[str, set[str]] = {}
        self.begun: dict[str, int] = {}
        self.last_call: dict[str, int] = {}
        self.not_before: dict[str, int] = {}
        self.faults: list[FaultSeen] = []
        self.lost: list[tuple[str, str]] = []
        self.refused = 0
        self.owed = ""

    def need(self, good: bool, rule: str, detail: object) -> None:
        assert rule in TRACE_RULES
        if not good:
            self.problems.setdefault(rule, str(detail))

    def own_call(self, entry: tuple[int, str, int, str, str, int]) -> None:
        tick, seat, number, kind, part, status = entry
        state = self.stopped.get((seat, number))
        self.need(state is None, "stopped_life_makes_no_call", (tick, seat, state))
        self.need(tick >= self.not_before.get(seat, 0), "fault_keeps_its_time", (tick, seat))
        faulty = any(fault.seat == seat for fault in self.faults)
        if self.agent_limit and kind in ("peek", "push") and not faulty:
            gap = tick - self.last_call[seat]
            self.need(2 * gap <= ticks(self.agent_limit), "calls_in_time", (tick, seat, gap))
        self.last_call[seat] = tick
        self.refused += status != 200
        if kind == "push":
            spent = tick - self.begun[seat]
            self.need(spent >= self.shortest, "work_takes_its_time", (tick, seat, part, spent))
        if kind != "peek":
            self.begun[seat] = tick
        if kind == "claim" and status == 200:
            self.holder[part] = seat
        if kind == "push" and status == 200:
            self.finished.setdefault(part, tick)
            self.writers.setdefault(part, set()).add(seat)
        if kind == "release" and status == 200 and self.holder.get(part) == seat:
            del self.holder[part]
        self.owed = part if self.holder.get(part) == seat and part in self.finished else ""

    def fault(self, tick: int, seat: str, kind: str) -> None:
        planned = next(item for item in self.world.plan.faults if item.seat == seat)
        unfinished = [part for part in self.world.parts if part not in self.finished]
        own = tuple(part for part in unfinished if part in self.world.shares[seat])
        held = tuple(part for part in unfinished if self.holder.get(part) == seat)
        self.faults.append(FaultSeen(tick, seat, kind, own, held))
        wait = planned.pause_sec if kind == "pause" else planned.restart_after_sec or 0.0
        self.not_before[seat] = tick + ticks(wait)

    def run(self) -> _Replay:
        for entry in self.world.trace:
            tick, seat, number, kind, part, _ = entry
            given = not self.owed or (kind, part) == ("release", self.owed)
            self.need(given, "finished_part_has_no_holder", (tick, self.owed))
            if kind in CALLS:
                self.own_call(entry)
            elif kind == "start":
                good = tick >= self.not_before.get(seat, 0)
                self.need(good, "fault_keeps_its_time", (tick, seat))
                self.begun[seat] = tick
            elif kind == "lost":
                self.lost.append((seat, part))
            elif kind == "beat":
                state = self.stopped.get((seat, number))
                good = state in (None, "hung")
                self.need(good, "stopped_life_makes_no_call", (tick, seat, state))
            elif kind in ("done", "dead", "hung", "restarting"):
                self.stopped[(seat, number)] = kind
            else:
                self.fault(tick, seat, kind)
        self.compare()
        return self

    def compare(self) -> None:
        world, found = self.world, self.world.outcome()
        same = self.finished == world.finished_at and set(found.finished) == set(self.finished)
        self.need(same, "finished_stays_finished", "the finish times differ")
        held = {path.rstrip("/"): seat for path, seat in world.hub.holders().items()}
        clear = held == self.holder and not set(held) & set(self.finished)
        self.need(clear, "finished_part_has_no_holder", (held, self.holder))
        unfinished = {part for fault in self.faults for part in fault.open_parts}
        most = max((len(seats) for seats in self.writers.values()), default=0)
        several = {part for part, seats in self.writers.items() if len(seats) > 1}
        want = (self.faults, len(self.lost), self.refused, most, several,
                unfinished, unfinished & set(self.finished))
        got = (world.faults_seen, found.expired, found.refused, found.writers_max,
               set(found.written_twice), set(found.open_parts), set(found.recovered))
        self.need(got == want, "counts_match_trace", (got, want))


def _shown(name: str, left: set[str], want: set[str]) -> str:
    return f"{name} {sorted(left)}, want {sorted(want)}"


def _stop_statements(
    world: World, replay: _Replay, sweeps: bool, left: set[str]
) -> dict[str, Found]:
    plan = world.plan
    stops = [fault for fault in replay.faults if fault.kind in STOP_KINDS]
    if not stops:
        return {}
    own = {part for fault in stops for part in fault.open_parts}
    held = {part for fault in stops for part in fault.held}
    hung = {part for fault in stops if fault.kind == "hang" for part in fault.held}
    shown = _shown("unfinished", left, own)
    if plan.rule == "none":
        tried = replay.refused > 0 or not sweeps or not left - held
        return {"S2": Found(bool(own), left == own and tried, f"{shown}, {replay.refused=}")}
    if not sweeps:
        return {"S7": Found(bool(own), left == own, shown)}
    assert len(stops) < len(world.seats)
    none_left = _shown("unfinished", left, set())
    if plan.rule == "lock":
        return {"S3": Found(bool(held), left == held, _shown("unfinished", left, held))}
    if plan.rule == "free":
        return {"S6": Found(bool(own), not left, none_left)}
    if plan.beat_sec == 0 or plan.quiet_sec > 0:
        return {"S4": Found(bool(held), not left, none_left)}
    found = Found(bool(held), left == hung, _shown("unfinished", left, hung))
    return {"S5-hang" if any(fault.kind == "hang" for fault in stops) else "S5-kill": found}


def statements(world: World, replay: _Replay, sweeps: bool) -> dict[str, Found]:
    left = set(world.parts) - set(replay.finished)
    kinds = {fault.kind for fault in replay.faults}
    found = _stop_statements(world, replay, sweeps, left)
    shown = _shown("unfinished", left, set())
    if not kinds:
        good = not left and not replay.lost
        found["S0"] = Found(True, good, f"{shown}, claims that ended: {len(replay.lost)}")
    elif not kinds & set(STOP_KINDS):
        found["S1"] = Found(any(fault.open_parts for fault in replay.faults), not left, shown)
    if world.plan.rule != "free":
        many = sorted(part for part, seats in replay.writers.items() if len(seats) > 1)
        found["S8"] = Found(bool(replay.lost or replay.refused), not many, f"writers {many}")
    if world.plan.rule == "lease":
        faulty = {fault.seat for fault in replay.faults}
        bad = [item for item in replay.lost if item[0] not in faulty]
        limit = world.plan.quiet_sec or world.plan.lease_sec
        real = sweeps and world.part_bound > ticks(limit)
        found["S9"] = Found(real, not bad, f"claims that a working seat lost: {bad}")
    assert set(found) <= set(STATEMENTS)
    return found


def judge(case: Case, kind: type[World] = World) -> tuple[World | None, dict[str, Found]]:
    world = kind(case.plan, case.policy, case.seed, case.shape)
    try:
        world.run()
    except (AssertionError, PlayLimit) as error:
        return None, {"world_ends": Found(True, False, str(error))}
    replay = _Replay(world).run()
    found = statements(world, replay, case.policy == "sweeper" and case.plan.sweep)
    for rule in TRACE_RULES:
        found[rule] = Found(True, rule not in replay.problems, replay.problems.get(rule, ""))
    found["world_ends"] = Found(True, True, "")
    return world, found


def refuses(case: Case, kind: type[World], events: int, turns: int) -> Found:
    assert events > 0 and turns > 0
    world = kind(case.plan, case.policy, case.seed, case.shape)
    world.max_events, world.max_turns = events, turns
    try:
        world.run()
    except PlayLimit as error:
        return Found(True, "\n" not in str(error) and bool(str(error)), str(error))
    except AssertionError as error:
        return Found(True, False, f"an assertion failed: {error}")
    return Found(True, False, f"the world ended within {events} events and {turns} turns")


def expected_cell(column: str, world: World) -> dict[str, object]:
    replay = _Replay(world).run()
    assert len(replay.faults) == 1 and replay.faults[0].open_parts
    fault = replay.faults[0]
    back = [replay.finished[part] for part in fault.open_parts if part in replay.finished]
    complete = len(back) == len(fault.open_parts)
    counts = [len(seats) for seats in replay.writers.values()]
    return {
        "column": column,
        "text": f"{len(back)}/{len(fault.open_parts)}",
        "open": len(fault.open_parts),
        "held": len(fault.held),
        "recovered": len(back),
        "all_back_s": (max(back) - fault.tick) / TICKS_PER_SEC if complete else None,
        "expired": len(replay.lost),
        "refused": replay.refused,
        "written_twice": sum(count > 1 for count in counts),
        "writers_max": max(counts),
        "end_s": world.trace[-1][0] / TICKS_PER_SEC,
    }


def world_digest(world: World) -> str:
    text = json.dumps([world.trace, asdict(world.outcome())], separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def repeated(case: Case, first: World, kind: type[World] = World) -> Found:
    second = kind(case.plan, case.policy, case.seed, case.shape)
    second.run()
    same = world_digest(first) == world_digest(second)
    return Found(True, same, f"world seed {case.seed}")


class _EveryoneOwnsAll(Hub):
    def __init__(self, plan: Plan, shares: Mapping[str, tuple[str, ...]]) -> None:
        super().__init__(plan, shares)
        every = tuple(sorted(path for paths in shares.values() for path in paths))
        self.owned = dict.fromkeys(shares, every)


class _LockEndsSoon(Hub):
    def stale(self, seat: str) -> bool:
        return super().stale(seat) or (self.plan.rule == "lock" and self.idle(seat) > 30)


class _OldToken(World):
    def first_token(self, seat: str) -> int:
        return 0


class _PauseIgnoresLength(World):
    def pause_ticks(self, fault: Fault) -> int:
        return 100


class _FirstEmptyLook(World):
    def wait_ticks(self, seat: str, watched: int) -> int:
        return 0


class _NoRenewal(World):
    max_events = 20_000

    def call(self, seat: str, action: Action) -> int:
        if action[0] != "peek":
            return super().call(seat, action)
        self.note(seat, "peek", action[1], 200)
        return 200


class SharedOwnership(World):
    hub_class = _EveryoneOwnsAll


class _LocksEnd(World):
    hub_class = _LockEndsSoon


class _PushUnchecked(World):
    hub_class = NoPushCheck


class _RestartForgets(World):
    def script(self, seat: str, number: int) -> Script:
        if number == 1:
            yield from super().script(seat, number)


class _HungIsSilent(World):
    def beat(self, seat: str, number: int) -> None:
        if self.lives[seat].state != "hung":
            super().beat(seat, number)


class _OneSweep(World):
    def sweep(self, seat: str) -> Script:
        yield ("look", "", 0)
        part = self.free_part(seat, set())
        if part:
            yield from self.do_part(part)


class _AlwaysSweeps(World):
    def __init__(self, plan: Plan, policy: str, seed: int, shape: Shape) -> None:
        super().__init__(plan, policy, seed, shape)
        self.sweeps = True


class _SharesNeverTried(World):
    def __init__(self, plan: Plan, policy: str, seed: int, shape: Shape) -> None:
        super().__init__(plan, policy, seed, shape)
        self.sweeps = self.sweeps and plan.rule != "none"


class _WorksOnFinished(World):
    def already_finished(self, part: str) -> bool:
        return False


class _PatienceIgnoresHolder(World):
    def view(self) -> tuple[object, ...]:
        return (len(self.finished_at),)


class _NoPatience(World):
    max_events = 20_000

    def wait_ticks(self, seat: str, watched: int) -> int:
        return super().wait_ticks(seat, 0)


class _KeepsFinished(World):
    def give_back(self, seat: str, part: str) -> None:
        assert seat in self.seats and part in self.finished_at


class _KeepsFoundFinished(World):
    def give_back(self, seat: str, part: str) -> None:
        if self.trace[-1][3] == "push":
            super().give_back(seat, part)


class _FinishMoves(World):
    def finish(self, part: str) -> None:
        self.finished_at[part] = self.tick


class _DeadStillCalls(World):
    max_events = 20_000

    def stop(self, seat: str, state: str) -> None:
        if state == "dead":
            self.note(seat, state)
        else:
            super().stop(seat, state)


class _HeldOnlyOwn(World):
    def held_by(self, seat: str) -> tuple[str, ...]:
        return tuple(part for part in super().held_by(seat) if part in self.shares[seat])


class _LongSteps(World):
    max_events = 20_000

    def work_steps(self, work: int) -> tuple[int, ...]:
        whole, rest = divmod(work, STEP_TICKS)
        return (STEP_TICKS,) * whole + ((rest,) if rest else ())


class OldEventLimit(World):
    max_events = 100_000


class LimitIsAnAssertion(World):
    def run(self) -> World:
        try:
            return super().run()
        except PlayLimit as error:
            raise AssertionError(str(error)) from error


class TimesAreCutOff(World):
    def run(self) -> World:
        with mock.patch.object(play_module, "ticks", lambda seconds: int(seconds * TICKS_PER_SEC)):
            return super().run()


class TimeFromOutside(World):
    runs = itertools.count(1)

    def run(self) -> World:
        self.rng = random.Random(next(self.runs))
        self.seed = 1
        return super().run()


BUGS: tuple[tuple[str, type[World]], ...] = (
    ("old_token_after_restart", _OldToken),
    ("pause_ignores_its_length", _PauseIgnoresLength),
    ("stops_at_first_empty_look", _FirstEmptyLook),
    ("seat_does_not_renew", _NoRenewal),
    ("every_seat_owns_every_path", SharedOwnership),
    ("locks_end", _LocksEnd),
    ("push_without_claim", _PushUnchecked),
    ("restart_forgets_its_work", _RestartForgets),
    ("hung_seat_sends_no_heartbeat", _HungIsSilent),
    ("sweeps_1_part_only", _OneSweep),
    ("sweeps_with_sweep_off", _AlwaysSweeps),
    ("fixed_shares_are_never_tried", _SharesNeverTried),
    ("works_on_a_finished_part", _WorksOnFinished),
    ("patience_ignores_a_new_holder", _PatienceIgnoresHolder),
    ("no_patience", _NoPatience),
    ("keeps_the_claim_of_a_finished_part", _KeepsFinished),
    ("keeps_the_claim_of_a_part_found_finished", _KeepsFoundFinished),
    ("second_push_moves_the_finish", _FinishMoves),
    ("dead_seat_still_calls", _DeadStillCalls),
    ("held_counts_own_share_only", _HeldOnlyOwn),
    ("steps_longer_than_the_limit", _LongSteps),
    ("time_from_outside", TimeFromOutside),
)


def violations(case: Case, kind: type[World], again: bool) -> dict[str, str]:
    world, found = judge(case, kind)
    if again and world is not None:
        found["equal_seed_equal_digest"] = repeated(case, world, kind)
    return {name: item.detail for name, item in found.items() if not item.good}

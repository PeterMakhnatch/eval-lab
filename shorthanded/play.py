from __future__ import annotations

import heapq
import random
from collections.abc import Generator
from dataclasses import dataclass, replace

from .hub import TICKS_PER_SEC, Hub, Reply
from .plan import MIN_LIMIT_SEC, Fault, Plan, PlanError, plan_json

SEAT_NAMES = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta")
MIN_SEATS = 2
MAX_PARTS_PER_SEAT = 12
MIN_WORK_SEC = 5.0
MAX_WORK_SEC = 300.0
POLICIES = ("sweeper", "homebody")
CALL_TICKS = 10
STEP_TICKS = 200
JITTER = (0.75, 1.25)
MAX_EVENTS = 2_000_000
MAX_TURNS = MAX_EVENTS // 2
MAX_QUEUE = 8 * len(SEAT_NAMES)
MAX_TRACE = 4 * (MAX_EVENTS + len(SEAT_NAMES))
LIMIT_ADVICE = "Use a longer hb_sec, or shorter limits and fault times."

CONTROL_FAULTS = ("Kill", "Hang", "Pause 150 s", "Restart")
EXPECTED_CONTROLS = (
    ("Fixed shares", "0/5", "0/5", "5/5", "5/5"),
    ("Locks", "4/5", "4/5", "5/5", "5/5"),
    ("Leases of 120 s", "5/5", "5/5", "5/5", "5/5"),
    ("Heartbeat leases of 30 s", "5/5", "4/5", "5/5", "5/5"),
    ("Two signals, 30 s and 120 s", "5/5", "5/5", "5/5", "5/5"),
    ("No claims", "5/5", "5/5", "5/5", "5/5"),
    ("Leases of 120 s, no sweep", "0/5", "0/5", "5/5", "5/5"),
)

Action = tuple[str, str, int]
Script = Generator[Action, int, None]
PartScript = Generator[Action, int, int]


class PlayLimit(Exception):
    pass


@dataclass(frozen=True)
class Shape:
    seats: int
    parts_per_seat: int
    work_sec: float

    def __post_init__(self) -> None:
        assert MIN_SEATS <= self.seats <= len(SEAT_NAMES)
        assert 1 <= self.parts_per_seat <= MAX_PARTS_PER_SEAT
        assert MIN_WORK_SEC <= self.work_sec <= MAX_WORK_SEC

    def names(self) -> tuple[str, ...]:
        return SEAT_NAMES[:self.seats]

    def parts(self) -> tuple[str, ...]:
        return tuple(f"part{number}" for number in range(1, self.seats * self.parts_per_seat + 1))

    def shares(self) -> dict[str, tuple[str, ...]]:
        parts, size = self.parts(), self.parts_per_seat
        return {
            seat: parts[index * size:(index + 1) * size]
            for index, seat in enumerate(self.names())
        }


DEFAULT_SHAPE = Shape(4, 6, 40.0)
SEATS = DEFAULT_SHAPE.names()
PARTS = DEFAULT_SHAPE.parts()


@dataclass(frozen=True)
class Outcome:
    parts: int
    finished: tuple[str, ...]
    victims: tuple[str, ...]
    fault_s: float | None
    open_parts: tuple[str, ...]
    held: tuple[str, ...]
    recovered: tuple[str, ...]
    written_twice: tuple[str, ...]
    writers_max: int
    expired: int
    refused: int
    done_s: float | None
    end_s: float


@dataclass(frozen=True)
class FaultSeen:
    tick: int
    seat: str
    kind: str
    open_parts: tuple[str, ...]
    held: tuple[str, ...]


@dataclass
class _Life:
    number: int
    script: Script
    action: Action
    state: str
    due: int
    token: int


def ticks(seconds: float) -> int:
    assert seconds >= 0
    return round(seconds * TICKS_PER_SEC)


def step_limit(plan: Plan) -> int:
    limit = plan.quiet_sec or (0 if plan.beat_sec else plan.lease_sec)
    if not limit:
        return STEP_TICKS
    longest = int((ticks(limit) // 2 - CALL_TICKS) / JITTER[1])
    assert longest >= 1
    return min(STEP_TICKS, longest)


class World:
    hub_class: type[Hub] = Hub
    max_events = MAX_EVENTS
    max_turns = MAX_TURNS

    def __init__(self, plan: Plan, policy: str, seed: int, shape: Shape) -> None:
        assert policy in POLICIES and seed >= 0
        for limit in (plan.lease_sec, plan.quiet_sec):
            assert limit == 0 or limit >= MIN_LIMIT_SEC, "a limit is below 10 seconds"
        self.seats, self.parts, self.shares = shape.names(), shape.parts(), shape.shares()
        for fault in plan.faults:
            if fault.seat not in self.seats:
                raise PlanError(f"crash.seat: must be 1 of {', '.join(self.seats)}")
        self.plan = plan
        self.sweeps = policy == "sweeper" and plan.sweep
        self.seed = seed
        self.rng = random.Random(f"play:{seed}")
        self.steps = self.work_steps(ticks(shape.work_sec))
        self.part_bound = 2 * CALL_TICKS + sum(
            int(step * JITTER[1]) + CALL_TICKS for step in self.steps
        )
        owned = {seat: tuple(f"{part}/" for part in self.shares[seat]) for seat in self.seats}
        self.hub = self.hub_class(plan, owned)
        self.tick = 0
        self.order = 0
        self.queue: list[tuple[int, int, str, str, int]] = []
        self.lives: dict[str, _Life] = {}
        self.writers: dict[str, set[str]] = {}
        self.finished_at: dict[str, int] = {}
        self.pushes = dict.fromkeys(self.seats, 0)
        self.fired: set[str] = set()
        self.faults_seen: list[FaultSeen] = []
        self.expired = 0
        self.refused = 0
        self.trace: list[tuple[int, str, int, str, str, int]] = []
        self.events = 0

    def work_steps(self, work: int) -> tuple[int, ...]:
        count = -(-work // step_limit(self.plan))
        found = tuple(work // count + (index < work % count) for index in range(count))
        assert sum(found) == work and min(found) > 0
        return found

    def schedule(self, tick: int, kind: str, seat: str, token: int) -> None:
        assert tick >= self.tick and seat in self.seats
        self.order += 1
        heapq.heappush(self.queue, (tick, self.order, kind, seat, token))
        assert len(self.queue) <= MAX_QUEUE

    def note(self, seat: str, kind: str, detail: str = "", status: int = 0) -> None:
        assert seat in self.lives and kind
        self.trace.append((self.tick, seat, self.lives[seat].number, kind, detail, status))
        assert len(self.trace) <= MAX_TRACE

    def script(self, seat: str, number: int) -> Script:
        assert number >= 1
        for part in self.shares[seat]:
            if part not in self.finished_at:
                yield from self.do_part(part)
        if self.sweeps:
            yield from self.sweep(seat)

    def sweep(self, seat: str) -> Script:
        denied: set[str] = set()
        watched: tuple[object, ...] = ()
        since = self.tick
        for _ in range(self.max_turns):
            yield ("look", "", 0)
            part = self.free_part(seat, denied)
            if part:
                if (yield from self.do_part(part)) == 403 and self.plan.rule == "none":
                    denied.add(part)
                continue
            view = self.view()
            if view != watched:
                watched, since = view, self.tick
            wait = self.wait_ticks(seat, self.tick - since)
            if not wait:
                assert seat not in self.holders().values(), "a seat stops and holds an open part"
                return
            yield ("wait", "", wait)
        raise PlayLimit(
            f"this plan makes seat {seat} look for work more than {self.max_turns:,} times. "
            f"{LIMIT_ADVICE}"
        )

    def do_part(self, part: str) -> PartScript:
        assert part in self.parts
        if self.plan.rule != "free":
            status = yield ("claim", part, 0)
            if status != 200 or self.already_finished(part):
                return status
        for step in self.steps:
            yield ("work", part, step)
            yield ("peek", part, 0)
        return (yield ("push", part, 0))

    def already_finished(self, part: str) -> bool:
        return part in self.finished_at

    def holders(self) -> dict[str, str]:
        table = self.hub.holders()
        return {
            part: table[f"{part}/"]
            for part in self.parts
            if part not in self.finished_at and f"{part}/" in table
        }

    def free_part(self, seat: str, denied: set[str]) -> str:
        holders = self.holders()
        for part in self.parts:
            if part in self.finished_at or part in denied:
                continue
            holder = holders.get(part, seat)
            if holder == seat or self.hub.stale(holder):
                return part
        return ""

    def view(self) -> tuple[object, ...]:
        return (len(self.finished_at), tuple(self.holders().items()))

    def wait_ticks(self, seat: str, watched: int) -> int:
        assert watched >= 0
        others = set(self.holders().values())
        longest = ticks(self.plan.quiet_sec or self.plan.lease_sec)
        if not others or not longest or watched > self.part_bound + longest + TICKS_PER_SEC:
            return 0
        assert seat not in others
        found = min(self.ticks_to_stale(holder) for holder in others)
        assert 0 < found <= longest + 1
        return found

    def ticks_to_stale(self, holder: str) -> int:
        left = [ticks(self.plan.lease_sec) - ticks(self.hub.idle(holder))]
        if self.plan.quiet_sec:
            left.append(ticks(self.plan.quiet_sec) - ticks(self.hub.quiet(holder)))
        return min(left) + 1

    def duration(self, action: Action) -> int:
        kind, _, length = action
        if kind == "wait":
            return length
        if kind != "work":
            return CALL_TICKS
        return max(1, int(length * self.rng.uniform(*JITTER))) if self.seed else length

    def first_token(self, seat: str) -> int:
        return self.lives[seat].token + 1 if seat in self.lives else 0

    def start(self, seat: str, number: int, delay: int) -> None:
        assert delay >= 0 and (seat in self.lives) == (number > 1)
        script = self.script(seat, number)
        action = next(script, None)
        token = self.first_token(seat)
        due = self.tick + delay + (self.duration(action) if action else 0)
        self.lives[seat] = _Life(number, script, action or ("work", "", 0), "running", due, token)
        self.note(seat, "start")
        if action is None:
            self.stop(seat, "done")
            return
        self.schedule(due, "act", seat, token)
        if self.plan.beat_sec:
            self.schedule(self.tick + delay + ticks(self.plan.beat_sec), "beat", seat, number)

    def stop(self, seat: str, state: str) -> None:
        assert state in ("done", "dead", "hung", "restarting")
        self.note(seat, state)
        self.lives[seat].state = state
        self.lives[seat].token += 1

    def reply(self, seat: str, part: str, reply: Reply) -> int:
        self.expired += len(reply.took_over)
        self.refused += reply.status != 200
        for holder in reply.took_over:
            self.note(holder, "lost", part)
        return reply.status

    def peek(self, seat: str) -> None:
        self.hub.touch(seat, self.hub_time())

    def hub_time(self) -> float:
        return self.tick / TICKS_PER_SEC

    def call(self, seat: str, action: Action) -> int:
        kind, part, _ = action
        if kind in ("work", "wait"):
            return 0
        if kind in ("look", "peek"):
            self.peek(seat)
            status = 200
        else:
            status = self.reply(seat, part, self.ask(seat, kind, part))
        assert status in (200, 403, 409), "a scripted seat made a call that is not valid"
        self.note(seat, kind, part, status)
        if kind == "push" and status == 200:
            self.accept(seat, part)
            self.give_back(seat, part)
        if kind == "claim" and status == 200 and self.already_finished(part):
            self.give_back(seat, part)
        return status

    def ask(self, seat: str, kind: str, part: str) -> Reply:
        assert kind in ("claim", "push", "release") and part in self.parts
        self.hub.touch(seat, self.hub_time())
        if kind == "claim":
            return self.hub.claim(seat, f"{part}/")
        if kind == "push":
            return self.hub.push(seat, (f"{part}/work.py",))
        return self.hub.release(seat, f"{part}/")

    def give_back(self, seat: str, part: str) -> None:
        assert part in self.finished_at
        if self.plan.rule != "free":
            status = self.reply(seat, part, self.ask(seat, "release", part))
            self.note(seat, "release", part, status)

    def accept(self, seat: str, part: str) -> None:
        self.pushes[seat] += 1
        self.writers.setdefault(part, set()).add(seat)
        self.finish(part)
        for fault in self.plan.faults:
            due = fault.seat == seat and fault.after_pushes == self.pushes[seat]
            if due and seat not in self.fired:
                self.fired.add(seat)
                self.schedule(self.tick + ticks(fault.delay_sec), "fault", seat, 0)

    def finish(self, part: str) -> None:
        self.finished_at.setdefault(part, self.tick)

    def act(self, seat: str, token: int) -> None:
        life = self.lives[seat]
        if token != life.token:
            return
        assert life.state == "running"
        result = self.call(seat, life.action)
        try:
            life.action = life.script.send(result)
        except StopIteration:
            self.stop(seat, "done")
            return
        life.due = self.tick + self.duration(life.action)
        self.schedule(life.due, "act", seat, life.token)

    def beat(self, seat: str, number: int) -> None:
        life = self.lives[seat]
        if life.number != number or life.state not in ("running", "hung"):
            return
        self.hub.touch(seat, self.hub_time(), beat=True)
        self.note(seat, "beat")
        self.schedule(self.tick + ticks(self.plan.beat_sec), "beat", seat, number)

    def held_by(self, seat: str) -> tuple[str, ...]:
        return tuple(part for part, holder in self.holders().items() if holder == seat)

    def fault(self, seat: str) -> None:
        life = self.lives[seat]
        if life.state != "running":
            return
        fault: Fault = next(item for item in self.plan.faults if item.seat == seat)
        unfinished = tuple(part for part in self.shares[seat] if part not in self.finished_at)
        held = self.held_by(seat)
        self.faults_seen.append(FaultSeen(self.tick, seat, fault.kind, unfinished, held))
        self.note(seat, fault.kind)
        if fault.kind == "kill":
            self.stop(seat, "dead")
        elif fault.kind == "hang":
            self.stop(seat, "hung")
        elif fault.kind == "pause":
            life.token += 1
            life.due += self.pause_ticks(fault)
            self.schedule(life.due, "act", seat, life.token)
        else:
            assert fault.kind == "restart" and fault.restart_after_sec is not None
            self.stop(seat, "restarting")
            back = self.tick + ticks(fault.restart_after_sec)
            self.schedule(back, "start", seat, life.number + 1)

    def pause_ticks(self, fault: Fault) -> int:
        assert fault.kind == "pause"
        found = ticks(fault.pause_sec)
        assert found >= 1, "a pause is below 0.1 seconds"
        return found

    def busy(self) -> bool:
        return any(life.state in ("running", "restarting") for life in self.lives.values())

    def run(self) -> World:
        offsets = list(range(len(self.seats)))
        if self.seed:
            self.rng.shuffle(offsets)
        for seat, offset in zip(self.seats, offsets, strict=True):
            self.start(seat, 1, ticks(offset))
        for fault in self.plan.faults:
            if fault.at_sec is not None:
                self.fired.add(fault.seat)
                self.schedule(ticks(fault.at_sec), "fault", fault.seat, 0)
        for _ in range(self.max_events):
            if not self.busy():
                break
            assert self.queue
            tick, _, kind, seat, token = heapq.heappop(self.queue)
            assert tick >= self.tick
            self.tick = tick
            self.events += 1
            if kind == "act":
                self.act(seat, token)
            elif kind == "beat":
                self.beat(seat, token)
            elif kind == "fault":
                self.fault(seat)
            else:
                assert kind == "start"
                self.start(seat, token, 0)
        if self.busy():
            raise PlayLimit(
                f"this plan needs more than {self.max_events:,} events. {LIMIT_ADVICE}"
            )
        for seat, life in self.lives.items():
            if life.state == "hung":
                self.stop(seat, "dead")
        return self

    def outcome(self) -> Outcome:
        assert self.lives and not self.busy(), "the outcome needs a world that ended"
        seen = self.faults_seen
        unfinished = {part for fault in seen for part in fault.open_parts}
        held = {part for fault in seen for part in fault.held}
        finished = self.finished_at
        counts = {part: len(seats) for part, seats in self.writers.items()}
        return Outcome(
            parts=len(self.parts),
            finished=tuple(part for part in self.parts if part in finished),
            victims=tuple(fault.seat for fault in seen),
            fault_s=seen[0].tick / TICKS_PER_SEC if seen else None,
            open_parts=tuple(part for part in self.parts if part in unfinished),
            held=tuple(part for part in self.parts if part in held),
            recovered=tuple(p for p in self.parts if p in unfinished and p in finished),
            written_twice=tuple(part for part in self.parts if counts.get(part, 0) > 1),
            writers_max=max(counts.values(), default=0),
            expired=self.expired,
            refused=self.refused,
            done_s=max(finished.values()) / TICKS_PER_SEC if finished else None,
            end_s=self.tick / TICKS_PER_SEC,
        )


def play(
    plan: Plan, policy: str = "sweeper", seed: int = 0, shape: Shape = DEFAULT_SHAPE
) -> Outcome:
    return World(plan, policy, seed, shape).run().outcome()


def record(label: str, plan: Plan, outcome: Outcome, model: str) -> dict[str, object]:
    assert label and model and outcome.parts > 0
    assert len(outcome.victims) <= 1, "a record has room for at most 1 victim"
    victim: dict[str, object] = {
        "victim": outcome.victims[0] if outcome.victims else None,
        "crash_s": outcome.fault_s,
    }
    if outcome.fault_s is not None:
        extra = [part for part in outcome.held if part not in outcome.open_parts]
        touched = [*outcome.open_parts, *extra]
        victim["open_at_crash"] = touched
        victim["held_at_crash"] = list(outcome.held)
        victim["recovered"] = [part for part in touched if part in outcome.finished]
    return {
        "label": label,
        "task": "scripted-parts",
        "mode": "team",
        "plan": plan_json(plan),
        "parts": outcome.parts,
        "passed": len(outcome.finished),
        "seat_models": [model],
        "parts_with_two_writers": list(outcome.written_twice),
        "events": {"expire": outcome.expired, "refused": outcome.refused},
        "victim": victim,
    }


def _control_rules() -> tuple[tuple[str, Plan], ...]:
    base = Plan("none", 0, 0, 0, 0, 0, True, "", ())
    lease = replace(base, rule="lease", lease_sec=120)
    beats = replace(base, rule="lease", lease_sec=30, beat_sec=10)
    return (
        ("Fixed shares", base),
        ("Locks", replace(base, rule="lock")),
        ("Leases of 120 s", lease),
        ("Heartbeat leases of 30 s", beats),
        ("Two signals, 30 s and 120 s", replace(beats, quiet_sec=120)),
        ("No claims", replace(base, rule="free")),
        ("Leases of 120 s, no sweep", replace(lease, sweep=False)),
    )


def _control_faults() -> tuple[Fault, ...]:
    return (
        Fault("beta", "kill", 1, None, 25.0, 0.0, None),
        Fault("beta", "hang", 1, None, 25.0, 0.0, None),
        Fault("beta", "pause", 1, None, 25.0, 150.0, None),
        Fault("beta", "restart", 1, None, 25.0, 0.0, 10.0),
    )


def control_plans() -> list[tuple[str, str, Plan]]:
    return [
        (rule, column, replace(plan, faults=(fault,)))
        for rule, plan in _control_rules()
        for column, fault in zip(CONTROL_FAULTS, _control_faults(), strict=True)
    ]


def _cell(column: str, world: World) -> dict[str, object]:
    found = world.outcome()
    all_back = None
    if found.open_parts and len(found.recovered) == len(found.open_parts):
        assert found.fault_s is not None
        last = max(world.finished_at[part] for part in found.open_parts)
        all_back = (last - ticks(found.fault_s)) / TICKS_PER_SEC
    return {
        "column": column,
        "text": f"{len(found.recovered)}/{len(found.open_parts)}",
        "open": len(found.open_parts),
        "held": len(found.held),
        "recovered": len(found.recovered),
        "all_back_s": all_back,
        "expired": found.expired,
        "refused": found.refused,
        "written_twice": len(found.written_twice),
        "writers_max": found.writers_max,
        "end_s": found.end_s,
    }


def controls(
    shape: Shape = DEFAULT_SHAPE, kind: type[World] = World
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for rule, plan in _control_rules():
        cells = [
            _cell(column, kind(faulty, "sweeper", 0, shape).run())
            for name, column, faulty in control_plans()
            if name == rule
        ]
        clean = kind(plan, "sweeper", 0, shape).run().outcome()
        no_fault = f"{len(clean.finished)}/{clean.parts}"
        rows.append({"rule": rule, "cells": cells, "no_fault": no_fault})
    assert len(rows) == len(EXPECTED_CONTROLS)
    return rows

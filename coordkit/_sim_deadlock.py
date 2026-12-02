from __future__ import annotations

import hashlib
import itertools
import json
import math
import random
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import deadlock as dl
from ._sim_faults import Scenario, SimRun
from .codec import Reject

Row = dict[str, Any]
ANY: Any = object()
NAMES = ("s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7")
STATE_KEYS = ("epoch", "pools", "leases", "waits")
JUNK_IDS, JUNK_TICKS = ("bad id", "", 7, None, "x" * 65), ("5", True, -1, 1.5, 2**60)
JUNK_UNITS, JUNK_PRIORITIES = ("3", True, None, 1.5, 0, -1, 99), ("3", True, None, -1, dl.MAX_PRIORITY + 1)
WALK_PHASES = {"admit": 14, "release": 2, "commit": 3, "break": 3, "fault": 2}
BURST_PREFIX = ((0, "hot"), (1, "warm"), (2, "hot"), (3, "hot"), (4, "hot"), (4, "warm"), (5, "warm"), (5, "cold"), (6, "cold"), (7, "cold"), (8, "cold"))
MAX_BRUTE_NODES = 8


class _Unchecked(dl.DeadlockWatchdog):
    def _assert_invariants(self) -> None:
        return


class _SkipVictimRelease(_Unchecked):
    def _preempt(self, seat: str) -> list[Row]:
        return []


class _OverAllocate(_Unchecked):
    def _fits(self, pool: dl.ResourcePoolState, units: int) -> bool:
        return units <= pool.capacity


class _UnseededVictim(_Unchecked):
    births, birth = itertools.count(), -1

    def _pick_victim(self, ranking: Sequence[dl.Ranking]) -> str:
        self.birth = next(self.births) if self.birth < 0 else self.birth
        return ranking[-(self.birth % 2)][3]


class _StaleRelease(_Unchecked):
    def _epoch_matches(self, lease: dl.Lease, epoch: int) -> bool:
        return True


class _LostWakeup(_Unchecked):
    def _promote_all(self, now: int) -> list[Row]:
        return []


class _NoAging(_Unchecked):
    def _rank(self, wait: dl.Wait) -> tuple[int, int]:
        return -wait.priority, wait.seq


class _NoWindow(dl.LivelockTracker):
    def _horizon(self, now: int) -> int:
        return -1


class _NoQueueBound(dl.BackpressureGate):
    def _queue_full(self, pool_id: str) -> str | None:
        return None

    def _assert_invariants(self) -> None:
        return


@dataclass(frozen=True)
class Kit:
    watchdog: type[dl.DeadlockWatchdog] = dl.DeadlockWatchdog
    tracker: type[dl.LivelockTracker] = dl.LivelockTracker
    gate: type[dl.BackpressureGate] = dl.BackpressureGate


@dataclass(frozen=True)
class Knobs:
    backoff: int = 3
    aging: int = 4
    window: int = 40
    max_aborts: int = 3
    cooldown: int = 20
    global_waiters: int = 64
    pool_waiters: int = 64
    bucket: int = 100_000
    refill: float = 1.0
    queue_retry: int = 1


Probe = Callable[[SimRun, random.Random, Kit], None]
REAL, DEFAULT = Kit(), Knobs()


def _key(wait: Row, aging: int) -> tuple[int, int]:
    return wait["queued_tick"] - wait["priority"] * aging, wait["seq"]


def _rotate(loop: Sequence[str]) -> tuple[str, ...]:
    start = loop.index(min(loop))
    return tuple(loop[(start + offset) % len(loop)] for offset in range(len(loop)))


def _stuck(snap: Row, aging: int) -> set[str]:
    waits, caps = {wait["seat"]: wait for wait in snap["waits"]}, {row["pool_id"]: row["capacity"] for row in snap["pools"]}
    for _ in range(len(waits)):
        free, heads = dict(caps), dict[str, Row]()
        for lease in snap["leases"]:
            free[lease["pool"]] -= lease["units"] if lease["seat"] in waits else 0
        for wait in sorted(waits.values(), key=lambda wait: _key(wait, aging), reverse=True):
            heads[wait["pool"]] = wait
        ready = [head["seat"] for head in heads.values() if head["units"] <= free[head["pool"]]]
        if not ready:
            break
        for seat in ready:
            del waits[seat]
    return set(waits)


def _brute_cycles(graph: dict[str, set[str]]) -> list[tuple[str, ...]]:
    nodes = sorted(graph)
    assert len(nodes) <= MAX_BRUTE_NODES
    loops = [(first, *rest) for first in nodes for size in range(1, len(nodes)) for rest in itertools.permutations([node for node in nodes if node > first], size)]
    return sorted(loop for loop in loops if all(loop[(index + 1) % len(loop)] in graph[loop[index]] for index in range(len(loop))))


def _cycles(snap: Row, aging: int) -> list[tuple[str, ...]]:
    stuck = _stuck(snap, aging)
    return _brute_cycles({wait["seat"]: {lease["seat"] for lease in snap["leases"] if lease["pool"] == wait["pool"]} & stuck for wait in snap["waits"] if wait["seat"] in stuck})


def _ranking(snap: Row, cycle: Sequence[str]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for seat in cycle:
        held = [lease for lease in snap["leases"] if lease["seat"] == seat]
        wait = next(wait for wait in snap["waits"] if wait["seat"] == seat)
        rows.append([max([wait["priority"], *(lease["priority"] for lease in held)]), min(lease["acquired_tick"] for lease in held), len(held), seat])
    return sorted(rows, key=lambda row: (row[0], -row[1], row[2], row[3]))


def _invariants(run: SimRun, step: str, dog: dl.DeadlockWatchdog, before: Row, reply: Row, knobs: Knobs) -> Row:
    snap = dog.snapshot()
    leases, waits, pools, m = snap["leases"], snap["waits"], snap["pools"], snap["metrics"]
    used, caps = Counter[str](), {row["pool_id"]: row["capacity"] for row in pools}
    holders, queues = {pool: list[str]() for pool in caps}, {pool: list[Row]() for pool in caps}
    for lease in leases:
        used[lease["pool"]] += lease["units"]
        holders[lease["pool"]].append(lease["seat"])
    for wait in waits:
        queues[wait["pool"]].append(wait)
    run.require(step, "pool_used_within_capacity", all(0 <= row["used"] <= row["capacity"] and row["free"] == row["capacity"] - row["used"] for row in pools), str(pools)[:300])
    summed = all(row["used"] == used[row["pool_id"]] and row["holders"] == sorted(set(holders[row["pool_id"]])) == sorted(holders[row["pool_id"]]) for row in pools)
    run.require(step, "held_equals_sum_of_seat_leases", summed, str(pools)[:300])
    edges, waiting = sorted([wait["seat"], holder] for wait in waits for holder in holders[wait["pool"]]), [wait["seat"] for wait in waits]
    formed = snap["edges"] == edges and len(set(waiting)) == len(waiting) and all(holders[wait["pool"]] for wait in waits)
    run.require(step, "wait_graph_well_formed", formed and all(seat != holder and {seat, holder} <= set(dog.seats) for seat, holder in snap["edges"]), str(snap["edges"])[:300])
    heads = [min(queue, key=lambda wait: _key(wait, knobs.aging)) for queue in queues.values() if queue]
    run.require(step, "no_lost_wakeup", all(head["units"] > caps[head["pool"]] - used[head["pool"]] for head in heads), str(heads)[:300])
    epochs, old, rows = [lease["epoch"] for lease in leases], {lease["epoch"] for lease in before["leases"]}, reply.get("breaks", [reply])
    started = {lease["epoch"] for row in rows for lease in (*row.get("promoted", []), *([row["lease"]] if row.get("lease") else []))}
    ended = {lease["epoch"] for row in rows for lease in (*row.get("released", []), *row.get("preempted", []))}
    fresh = len(set(epochs)) == len(epochs) and before["epoch"] <= snap["epoch"] and all(before["epoch"] < epoch <= snap["epoch"] for epoch in set(epochs) - old)
    run.require(step, "lease_epochs_unique_and_fresh", fresh, f"epochs={epochs} before={before['epoch']} after={snap['epoch']}")
    run.require(step, "leases_change_only_as_replied", old - set(epochs) == ended - started and set(epochs) - old == started - ended, f"started={sorted(started)} ended={sorted(ended)}")
    conserved = m["calls"] == m["invalid"] + m["deferred"] + m["offered"] and m["offered"] == m["granted"] + m["enqueued"] + m["rejected"] and m["rejected"] == m["throttled"]
    conserved = conserved and m["enqueued"] == m["promoted"] + m["cancelled"] + len(waits) and m["granted"] + m["promoted"] == m["released"] + m["preempted"] + len(leases)
    run.require(step, "admission_ledger_conserved", conserved and (m["queued"], m["in_flight"]) == (len(waits), len(leases)), str(m)[:380])
    run.require(step, "queue_bounds_hold", len(waits) <= knobs.global_waiters and all(len(queue) <= knobs.pool_waiters for queue in queues.values()), f"waits={len(waits)}")
    return snap


class _Drive:
    def __init__(self, run: SimRun, name: str, kit: Kit, pools: dict[str, int], seats: Sequence[str], knobs: Knobs = DEFAULT) -> None:
        gate, tracker = kit.gate(knobs.global_waiters, knobs.pool_waiters, knobs.bucket, knobs.refill, knobs.queue_retry), kit.tracker(knobs.window, knobs.max_aborts, knobs.cooldown)
        self.dog = kit.watchdog(pools, seats, gate, tracker, backoff_ticks=knobs.backoff, aging_ticks=knobs.aging)
        self.run, self.name, self.knobs, self.now, self.cycles = run, name, knobs, 0, 0
        self.trail, self.victims, self.snap = list[Any](), list[str](), self.dog.snapshot()

    def call(self, phase: str, verb: str, *args: Any, want: Any = ANY, check: str = "reply_matches_expectation", at: Any = ANY) -> Row:
        step, before, tick = f"{self.name}.{phase}", self.snap, self.now if at is ANY else at
        oracle = _cycles(before, self.knobs.aging) if verb == "break_deadlocks" else []
        if verb == "break_deadlocks":
            self.run.require(step, "cycles_match_oracle", self.dog.detect_deadlock_cycles() == oracle[:dl.MAX_CYCLES], f"oracle={oracle[:3]}")
        try:
            out = getattr(self.dog, verb)(*args, tick)
            reply: Row = {"breaks": out} if isinstance(out, list) else out
            reply["error"] = None
        except Reject as exc:
            reply = dict[str, Any](exc.body, status=exc.status)
        error = reply["error"]
        self.snap = after = _invariants(self.run, step, self.dog, before, reply, self.knobs)
        if error is not None:
            retry = reply.get("retry_after_ticks")
            self.run.require(step, "reject_leaves_state_untouched", all(before[key] == after[key] for key in STATE_KEYS), str(error))
            self.run.require(step, "overload_reply_names_a_retry_tick", (reply["status"] == 429) == (type(retry) is int and retry >= 1), f"status={reply['status']} retry={retry}")
        elif verb == "break_deadlocks":
            _break_checks(self, step, before, oracle, reply["breaks"])
        if want is not ANY:
            self.run.require(step, check, error == want, f"want={want} error={error}")
        self.trail.append([verb, list(args), tick, reply])
        return reply

    def digest(self) -> list[Any]:
        blob = json.dumps(self.trail, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return [hashlib.sha256(blob).hexdigest(), self.cycles, self.victims, self.snap["metrics"]]


def _break_checks(drive: _Drive, step: str, before: Row, oracle: list[tuple[str, ...]], breaks: list[Row]) -> None:
    run, after, victims = drive.run, drive.snap, [row["victim"] for row in breaks]
    first = not breaks or (tuple(breaks[0]["cycle"]) == oracle[0] and breaks[0]["ranking"] == _ranking(before, oracle[0]))
    run.require(step, "break_iff_deadlocked", bool(breaks) == bool(oracle) and first, f"oracle={oracle[:2]} breaks={[row['cycle'] for row in breaks]}")
    policy = all(row["victim"] == row["ranking"][0][3] and sorted(item[3] for item in row["ranking"]) == sorted(row["cycle"]) and row["ranking"] == sorted(row["ranking"], key=lambda item: (item[0], -item[1], item[2], item[3])) for row in breaks)
    run.require(step, "victim_is_policy_minimum", policy, str([(row["victim"], row["ranking"]) for row in breaks])[:380])
    busy = {row["seat"] for row in (*after["leases"], *after["waits"])}
    unwound = all(row["victim"] not in busy and after["backoff"].get(row["victim"]) == row["retry_tick"] == drive.now + drive.knobs.backoff for row in breaks)
    run.require(step, "victim_fully_unwound", unwound and len(set(victims)) == len(victims), f"victims={victims} busy={sorted(busy)}")
    run.require(step, "no_deadlock_survives_break", not _stuck(after, drive.knobs.aging) and drive.dog.detect_deadlock_cycles() == [], str(after["edges"])[:300])
    drive.cycles, drive.victims = drive.cycles + len(oracle), drive.victims + victims


def _settle(drive: _Drive, phase: str, breaking: bool = False) -> None:
    done, owed = list[str](), {row["seat"] for row in (*drive.snap["leases"], *drive.snap["waits"])}
    for _ in range(len(drive.dog.seats) + 2):
        if breaking:
            owed -= {row["victim"] for row in drive.call(phase, "break_deadlocks", want=None).get("breaks", [])}
        idle = sorted({lease["seat"] for lease in drive.snap["leases"]} - {wait["seat"] for wait in drive.snap["waits"]})
        if not idle:
            break
        drive.now += 1
        for seat in idle:
            drive.call(phase, "commit", seat, want=None, check="runnable_seat_commits")
        done += idle
    empty = not drive.snap["leases"] and not drive.snap["waits"]
    drive.run.require(f"{drive.name}.{phase}", "forward_commit_drains_every_seat", empty and sorted(done) == sorted(owed), f"done={done} owed={sorted(owed)}")
    drive.run.note([drive.name, *drive.digest()])


def _ring_retry(drive: _Drive, rng: random.Random, hit: Row, pool: str) -> None:
    victim, retry, old, step = hit["victim"], hit["retry_tick"], hit["preempted"][0]["epoch"], f"{drive.name}.retry"
    out = drive.call("backoff", "admit_or_wait", victim, pool, 1, 0, want="seat_backing_off", check="victim_waits_out_backoff")
    drive.run.require(f"{drive.name}.backoff", "backoff_retry_is_exact", out.get("retry_after_ticks") == retry - drive.now, f"retry={retry} now={drive.now}")
    drive.call("backoff", "release", victim, pool, old, want="stale_lease_epoch", check="preempted_epoch_is_dead")
    _settle(drive, "settle")
    drive.now += max(0, retry - drive.now) + rng.randint(0, 2)
    fresh = drive.call("retry", "admit_or_wait", victim, pool, 1, 0, want=None, check="victim_readmitted_after_backoff")
    epoch = (fresh.get("lease") or {}).get("epoch", 0)
    drive.call("retry", "release", victim, pool, old, want="stale_lease_epoch", check="stale_epoch_release_refused")
    drive.call("retry", "release", victim, pool, epoch + 7, want="unknown_lease_epoch", check="future_epoch_release_refused")
    drive.call("retry", "release", victim, pool, epoch, want=None, check="active_epoch_release_accepted")
    m = drive.snap["metrics"]
    settled = (m["cycles_broken"], m["preempted"], m["cancelled"], m["in_flight"], m["queued"], m["stale_releases"]) == (1, 1, 1, 0, 0, 3)
    drive.run.require(step, "ring_ledger_settles", settled and epoch > old, str(m)[:380])


def _ring(run: SimRun, rng: random.Random, kit: Kit, size: int) -> None:
    seats, caps, name = rng.sample(NAMES, size), [rng.randint(1, 3) for _ in range(size)], f"ring{size}"
    held, drive = [rng.randint(1, cap) for cap in caps], _Drive(run, name, kit, {f"p{index}": cap for index, cap in enumerate(caps)}, seats)
    for index in rng.sample(range(size), size):
        drive.now += rng.randint(0, 2)
        drive.call("hold", "admit_or_wait", seats[index], f"p{index}", held[index], rng.randint(0, 2), want=None, check="free_pool_grants_at_once")
    for index in rng.sample(range(size), size):
        after = (index + 1) % size
        drive.now += rng.randint(0, 2)
        out = drive.call("wait", "admit_or_wait", seats[index], f"p{after}", rng.randint(caps[after] - held[after] + 1, caps[after]), rng.randint(0, 2), want=None)
        run.require(f"{name}.wait", "blocked_request_waits_on_holder", (out.get("status"), out.get("blockers")) == ("queued", [seats[after]]), str(out)[:300])
    run.require(f"{name}.detect", "ring_is_one_canonical_cycle", drive.dog.detect_deadlock_cycles() == [_rotate(seats)] and len(drive.snap["edges"]) == size == len(drive.snap["leases"]), str(drive.snap["edges"]))
    drive.now += rng.randint(0, 2)
    breaks = drive.call("break", "break_deadlocks", want=None).get("breaks", [])
    if not run.require(f"{name}.break", "ring_breaks_with_one_victim", len(breaks) == 1, f"breaks={len(breaks)}"):
        return
    index = seats.index(breaks[0]["victim"])
    run.require(f"{name}.break", "victim_break_wakes_blocked_waiter", [(lease["seat"], lease["pool"]) for lease in breaks[0]["promoted"]] == [(seats[index - 1], f"p{index}")], str(breaks[0]["promoted"]))
    _ring_retry(drive, rng, breaks[0], f"p{index}")


def _rings(run: SimRun, rng: random.Random, kit: Kit) -> None:
    for size in (2, 3, 5):
        _ring(run, rng, kit, size)


def _diamond(run: SimRun, rng: random.Random, kit: Kit) -> None:
    a, b, c, d = seats = rng.sample(NAMES, 4)
    need, drive = rng.choice((1, 2)), _Drive(run, "diamond", kit, {"x": 2, "y": 1, "z": 1}, seats)
    for seat, pool in rng.sample([(a, "z"), (b, "x"), (c, "x"), (d, "y")], 4):
        drive.now += rng.randint(0, 2)
        drive.call("hold", "admit_or_wait", seat, pool, 1, rng.randint(0, 2), want=None)
    for seat, pool, units in rng.sample([(a, "x", need), (b, "y", 1), (c, "y", 1), (d, "z", 1)], 4):
        drive.now += rng.randint(0, 2)
        drive.call("wait", "admit_or_wait", seat, pool, units, rng.randint(0, 2), want=None)
    loops = sorted(_rotate(loop) for loop in ((a, b, d), (a, c, d)))
    run.require("diamond.detect", "diamond_has_two_cycles", drive.dog.detect_deadlock_cycles() == loops and (len(drive.snap["waits"]), len(drive.snap["edges"])) == (4, 5), str(drive.snap["edges"]))
    victims = [row["victim"] for row in drive.call("break", "break_deadlocks", want=None).get("breaks", [])]
    run.require("diamond.break", "diamond_breaks_minimal_victims", len(victims) == (2 if need == 2 and victims[:1] in ([b], [c]) else 1), f"need={need} victims={victims}")
    _settle(drive, "settle")


def _phantom(run: SimRun, rng: random.Random, kit: Kit) -> None:
    a, b, c = seats = rng.sample(NAMES, 3)
    drive = _Drive(run, "phantom", kit, {"p": 2, "q": 1}, seats)
    for seat, pool in ((a, "p"), (b, "p"), (c, "q"), (c, "p"), (a, "q")):
        drive.now += rng.randint(0, 1)
        drive.call("build", "admit_or_wait", seat, pool, 1, rng.randint(0, dl.MAX_PRIORITY), want=None)
    graph = {seat: sorted(holder for waiter, holder in drive.snap["edges"] if waiter == seat) for seat in seats}
    breaks = drive.call("break", "break_deadlocks", want=None).get("breaks")
    run.require("phantom.break", "runnable_holder_is_not_a_deadlock", dl.find_cycles(graph) == [_rotate((a, c))] and breaks == [] and drive.snap["metrics"]["preempted"] == 0, f"graph={graph} breaks={breaks}")
    _settle(drive, "settle")


def _shapes(run: SimRun, rng: random.Random, kit: Kit) -> None:
    _diamond(run, rng, kit)
    _phantom(run, rng, kit)
    for size, density in (*((rng.randint(2, 6), rng.choice((0.2, 0.4, 0.7))) for _ in range(4)), (6, 1.0)):
        nodes, cut = NAMES[:size], rng.randint(1, 4)
        graph = {node: [other for other in nodes if other != node and rng.random() < density] for node in nodes}
        brute = _brute_cycles({node: set(targets) for node, targets in graph.items()})
        same = dl.find_cycles(graph, dl.MAX_CYCLE_LIMIT) == brute and dl.find_cycles(graph) == brute[:dl.MAX_CYCLES] and dl.find_cycles(graph, cut) == brute[:cut]
        run.require("cycle_fuzz.compare", "cycles_match_brute_force", same, f"size={size} density={density} brute={len(brute)}")


def _fairness(run: SimRun, rng: random.Random, kit: Kit) -> None:
    (low, high, *rivals), knobs = rng.sample(NAMES, 6), Knobs(aging=rng.choice((2, 3)))
    drive, bound, served, ordered = _Drive(run, "fairness", kit, {"p": 1, "q": 1}, [low, high, *rivals], knobs), dl.MAX_PRIORITY * knobs.aging + len(rivals) + 3, list[str](), True
    drive.call("setup", "admit_or_wait", low, "p", 1, 0, want=None)
    drive.call("setup", "admit_or_wait", rivals[0], "q", 1, dl.MAX_PRIORITY, want=None)
    drive.now += 1
    drive.call("setup", "admit_or_wait", low, "q", 1, 0, want=None)
    drive.call("setup", "admit_or_wait", high, "p", 1, dl.MAX_PRIORITY, want=None)
    for _ in range(bound):
        drive.now += 1
        holder = drive.snap["pools"][1]["holders"][0]
        for seat in sorted(set(rivals) - {holder} - {wait["seat"] for wait in drive.snap["waits"]}):
            drive.call("stream", "admit_or_wait", seat, "q", 1, dl.MAX_PRIORITY, want=None)
        head = min((wait for wait in drive.snap["waits"] if wait["pool"] == "q"), key=lambda wait: _key(wait, knobs.aging))["seat"]
        got = [lease["seat"] for lease in drive.call("stream", "commit", holder, want=None).get("promoted", [])]
        served, ordered = served + got[:1], ordered and got == [head]
        if got == [low]:
            break
    run.require("fairness.stream", "queue_promotes_in_rank_order", ordered, str(served))
    run.require("fairness.stream", "low_priority_waiter_not_starved", served[-1:] == [low] and 1 < len(served) <= bound, f"rounds={len(served)} bound={bound}")
    out = drive.call("inherit", "commit", low, want=None, check="served_low_seat_commits")
    run.require("fairness.inherit", "priority_inversion_bounded", high in [lease["seat"] for lease in out.get("promoted", [])], str(out)[:300])
    _settle(drive, "settle")


def _volley(drive: _Drive, rng: random.Random, pair: Sequence[str], rounds: int, gap: int) -> list[Row | None]:
    (holder, loser), pools, verdicts = pair, [row["pool_id"] for row in drive.snap["pools"]], list[Row | None]()
    for pool in pools[:2]:
        drive.call("serve", "admit_or_wait", holder, pool, 1, 1, want=None)
    for turn in range(1, rounds + 1):
        drive.now += drive.knobs.backoff + gap + rng.randint(0, 1)
        mine = [lease["pool"] for lease in drive.snap["leases"] if lease["seat"] == holder]
        spare = next(pool for pool in pools if pool not in mine)
        drive.call("volley", "admit_or_wait", loser, spare, 1, turn + 1, want=None)
        drive.call("volley", "admit_or_wait", holder, spare, 1, 0, want=None)
        drive.call("volley", "admit_or_wait", loser, rng.choice(mine), 1, turn + 1, want=None)
        breaks = drive.call("volley", "break_deadlocks", want=None).get("breaks", [])
        drive.run.require(f"{drive.name}.volley", "ping_pong_alternates_victims", [row["victim"] for row in breaks] == [holder], f"turn={turn} holder={holder}")
        verdicts.append(breaks[0]["quarantine"] if breaks else None)
        if verdicts[-1] is not None:
            break
        holder, loser = loser, holder
    return verdicts


def _quarantine(drive: _Drive, victim: str, rival: str, until: int) -> None:
    out = drive.call("cooldown", "admit_or_wait", victim, "p", 1, 5, want="seat_quarantined", check="quarantined_seat_is_refused")
    drive.run.require(f"{drive.name}.cooldown", "quarantine_retry_is_exact", out.get("retry_after_ticks") == until - drive.now, f"until={until} now={drive.now}")
    spare = next(row["pool_id"] for row in drive.snap["pools"] if not row["holders"])
    drive.call("cooldown", "admit_or_wait", rival, spare, 1, 5, want=None, check="rival_advances_during_quarantine")
    drive.call("cooldown", "commit", rival, want=None, check="rival_commits_during_quarantine")
    drive.now += until - drive.now - 1
    drive.call("cooldown", "admit_or_wait", victim, "p", 1, 5, want="seat_quarantined", check="quarantine_holds_until_cooldown")
    drive.now += 1
    drive.call("cooldown", "admit_or_wait", victim, "p", 1, 5, want=None, check="quarantine_lifts_at_cooldown")
    drive.call("cooldown", "commit", victim, want=None, check="released_seat_commits")
    live = drive.snap["livelock"]
    drive.run.require(f"{drive.name}.cooldown", "commit_clears_abort_history", (live["aborts_in_window"], live["cooldown_until_tick"], live["quarantines"], drive.snap["leases"]) == ({}, {}, 1, []), str(live))


def _storm(run: SimRun, rng: random.Random, kit: Kit, pair: Sequence[str], knobs: Knobs) -> None:
    (winner, loser), drive, verdicts, stamp = pair, _Drive(run, "abort_storm", kit, {"p": 1, "q": 1}, pair, knobs), list[Row | None](), 0
    for _ in range(knobs.max_aborts + 1):
        drive.call("storm", "admit_or_wait", winner, "p", 1, 5, want=None)
        drive.now += 1
        for seat, pool in ((loser, "q"), (winner, "q"), (loser, "p")):
            drive.call("storm", "admit_or_wait", seat, pool, 1, 5, want=None)
        breaks, stamp = drive.call("storm", "break_deadlocks", want=None).get("breaks", []), drive.now
        verdicts.append(breaks[0]["quarantine"] if [row["victim"] for row in breaks] == [loser] else {"victim": "unexpected"})
        drive.call("storm", "commit", winner, want=None)
        drive.now += knobs.backoff + rng.randint(0, 1)
    want = {"seat": loser, "kind": "abort_storm", "rivals": [winner], "aborts_in_window": knobs.max_aborts + 1, "cooldown_until_tick": stamp + knobs.cooldown}
    run.require("abort_storm.storm", "repeat_victim_quarantined_as_abort_storm", verdicts == [None] * knobs.max_aborts + [want], str(verdicts)[:380])


def _livelock(run: SimRun, rng: random.Random, kit: Kit) -> None:
    limit = rng.choice((2, 3))
    knobs = Knobs(backoff=2, window=rng.choice((60, 90)), max_aborts=limit, cooldown=rng.choice((15, 25)))
    pair, pools = rng.sample(NAMES, 2), dict.fromkeys(("p", "q", "r"), 1)
    slow = _Drive(run, "slow_volley", kit, pools, pair, knobs)
    quiet = _volley(slow, rng, pair, limit + 3, knobs.window)
    run.require("slow_volley.volley", "slow_aborts_never_quarantine", quiet == [None] * (limit + 3), str(quiet)[:380])
    fast = _Drive(run, "ping_pong", kit, pools, pair, knobs)
    verdicts = _volley(fast, rng, pair, limit + 4, 0)
    victim, rival, until = pair[limit % 2], pair[(limit + 1) % 2], fast.now + knobs.cooldown
    want = {"seat": victim, "kind": "ping_pong", "rivals": [rival], "aborts_in_window": limit // 2 + 1, "cooldown_until_tick": until}
    if run.require("ping_pong.volley", "ping_pong_quarantined_within_bound", verdicts == [None] * limit + [want], str(verdicts)[:380]):
        _quarantine(fast, victim, rival, until)
    run.note(["ping_pong", *fast.digest(), *slow.digest()])
    _storm(run, rng, kit, pair, knobs)


class _GateModel:
    def __init__(self, knobs: Knobs, caps: dict[str, int]) -> None:
        self.knobs, self.caps, self.tokens, self.last, self.tally = knobs, caps, Fraction(knobs.bucket), 0, Counter[str]()
        self.holds, self.queue = {pool: set[str]() for pool in caps}, {pool: list[str]() for pool in caps}

    def offer(self, seat: str, pool: str, now: int) -> tuple[str | None, int]:
        knobs, rate = self.knobs, Fraction(self.knobs.refill)
        self.tokens, self.last = min(Fraction(knobs.bucket), self.tokens + (now - self.last) * rate), now
        queues = len(self.holds[pool]) >= self.caps[pool]
        full = "pool_queue_full" if len(self.queue[pool]) >= knobs.pool_waiters else "global_queue_full" if sum(len(queue) for queue in self.queue.values()) >= knobs.global_waiters else None
        error, retry = (full, knobs.queue_retry) if queues and full else ("admission_rate_limited", math.ceil((1 - self.tokens) / rate)) if self.tokens < 1 else (None, 0)
        self.tally[error or ("queued" if queues else "granted")] += 1
        if error is None:
            self.tokens -= 1
            (self.queue[pool].append if queues else self.holds[pool].add)(seat)
        return error, retry

    def choices(self, seats: Sequence[str]) -> list[tuple[str, str]]:
        waiting, pinned = {seat for queue in self.queue.values() for seat in queue}, self.holds["hot"] | self.holds["warm"]
        return [(seat, pool) for seat in seats if seat not in waiting for pool in sorted(self.caps) if seat not in self.holds[pool] and (pool == "cold" or seat not in pinned)]


def _backpressure(run: SimRun, rng: random.Random, kit: Kit) -> None:
    knobs = Knobs(global_waiters=3, pool_waiters=2, bucket=rng.choice((7, 8)), refill=rng.choice((0.25, 0.5)), queue_retry=rng.choice((1, 3)))
    caps, seats = {"cold": 8, "hot": 1, "warm": 1}, [f"b{index}" for index in range(12)]
    drive, model, kinds = _Drive(run, "burst", kit, caps, seats, knobs), _GateModel(knobs, caps), list[str | None]()

    def send(seat: str, pool: str) -> None:
        want, retry = model.offer(seat, pool, drive.now)
        out = drive.call("offer", "admit_or_wait", seat, pool, 1, 5, want=want, check="overload_reply_matches_model")
        run.require("burst.offer", "retry_after_is_exact", want is None or out.get("retry_after_ticks") == retry, f"want={want} retry={retry} got={out.get('retry_after_ticks')}")
        kinds.append(out["error"])

    for index, pool in BURST_PREFIX:
        send(seats[index], pool)
    for ticks in (0, math.ceil(1 / knobs.refill) - 1, 1):
        drive.now += ticks
        send(seats[9], "cold")
    run.require("burst.offer", "retry_after_is_honest", kinds[-3:] == ["admission_rate_limited", "admission_rate_limited", None], str(kinds[-3:]))
    for _ in range(rng.randint(14, 22)):
        drive.now += rng.choice((0, 0, 1, 3))
        options = model.choices(seats)
        if options:
            send(*rng.choice(options))
    tally, live = model.tally, (len(drive.snap["leases"]), len(drive.snap["waits"]))
    run.require("burst.tally", "burst_rejects_each_overload_kind", all(tally[kind] >= 1 for kind in dl.OVERLOAD_ERRORS) and live == (tally["granted"], tally["queued"]), str(sorted(tally.items())))
    _settle(drive, "drain")
    m, shed = drive.snap["metrics"], sum(tally[kind] for kind in dl.OVERLOAD_ERRORS)
    got = (m["granted"], m["enqueued"], m["rejected"], m["promoted"], m["released"], m["cancelled"], m["preempted"], m["queued"], m["in_flight"])
    want = (tally["granted"], tally["queued"], shed, tally["queued"], tally["granted"] + tally["queued"], 0, 0, 0, 0)
    run.require("burst.drain", "queue_drains_without_leaks", got == want, f"got={got} want={want}")


def _walk_admit(drive: _Drive, rng: random.Random, seat: str, pool: str) -> None:
    snap, aging = drive.snap, drive.knobs.aging
    row, waiting = next(row for row in snap["pools"] if row["pool_id"] == pool), {wait["seat"]: wait["pool"] for wait in snap["waits"]}
    units, priority = rng.randint(1, row["capacity"]), rng.randint(0, dl.MAX_PRIORITY)
    first = units <= row["free"] and all(drive.now - priority * aging < _key(wait, aging)[0] for wait in snap["waits"] if wait["pool"] == pool)
    blocked = "duplicate_hold" if seat in row["holders"] else ("duplicate_wait" if waiting[seat] == pool else "seat_blocked") if seat in waiting else None
    cooling = "seat_quarantined" if snap["livelock"]["cooldown_until_tick"].get(seat, 0) > drive.now else "seat_backing_off" if snap["backoff"].get(seat, 0) > drive.now else None
    want = blocked or cooling
    out = drive.call("admit", "admit_or_wait", seat, pool, units, priority)
    error = out["error"]
    drive.run.require("walk.admit", "admit_error_matches_oracle", error == want if want is not None else error is None or error in dl.OVERLOAD_ERRORS, f"want={want} error={error}")
    if error is None:
        drive.run.require("walk.admit", "grant_iff_fits_and_first", (out["status"] == "granted") == first and out["blockers"] == ([] if first else row["holders"]), f"status={out['status']} first={first} blockers={out['blockers']}")


def _walk_release(drive: _Drive, rng: random.Random, seat: str, pool: str) -> None:
    snap = drive.snap
    if snap["leases"] and rng.random() < 0.85:
        pick = rng.choice(snap["leases"])
        seat, pool = pick["seat"], pick["pool"]
    held = next((lease["epoch"] for lease in snap["leases"] if (lease["seat"], lease["pool"]) == (seat, pool)), None)
    stray: tuple[Any, ...] = (1, snap["epoch"], snap["epoch"] + 2, -4) if held is None else (*(held,) * 6, held - 1, snap["epoch"], snap["epoch"] + 3, 0, "7", True)
    epoch = rng.choice(stray)
    want = "invalid_lease_epoch" if type(epoch) is not int or epoch < 1 else None if epoch == held else "stale_lease_epoch" if epoch <= snap["epoch"] else "unknown_lease_epoch"
    drive.call("release", "release", seat, pool, epoch, want=want, check="release_needs_active_epoch")


def _walk_fault(drive: _Drive, rng: random.Random, seat: str, pool: str) -> None:
    last = drive.snap["tick"]
    faults: list[tuple[str, tuple[Any, ...], str, Any]] = [
        ("admit_or_wait", (rng.choice(JUNK_IDS), pool, 1, 1), "invalid_seat_id", ANY), ("admit_or_wait", ("zz", pool, 1, 1), "unknown_seat", ANY),
        ("admit_or_wait", (seat, rng.choice(JUNK_IDS), 1, 1), "invalid_pool_id", ANY), ("release", (seat, "nope", 1), "unknown_pool", ANY),
        ("admit_or_wait", (seat, pool, rng.choice(JUNK_UNITS), 1), "invalid_units", ANY), ("admit_or_wait", (seat, pool, 1, rng.choice(JUNK_PRIORITIES)), "invalid_priority", ANY),
        ("commit", (rng.choice(JUNK_IDS),), "invalid_seat_id", ANY), ("release", ("zz", pool, 1), "unknown_seat", ANY),
        ("break_deadlocks", (), "invalid_tick", rng.choice(JUNK_TICKS)), ("commit", (seat,), "invalid_tick", rng.choice(JUNK_TICKS)),
        ("admit_or_wait", (seat, pool, 1, 1), "tick_regressed" if last else "invalid_tick", last - 1),
    ]
    verb, args, want, at = rng.choice(faults)
    drive.call("fault", verb, *args, want=want, check="malformed_request_refused", at=at)


def _walk(run: SimRun, seed: int, kit: Kit) -> list[Any]:
    rng = random.Random(seed)
    seats, caps = list(NAMES[:6]), {f"p{index}": rng.randint(1, 3) for index in range(rng.randint(3, 4))}
    knobs = Knobs(backoff=rng.randint(1, 4), aging=rng.randint(1, 6), window=60, max_aborts=rng.choice((1, 2)), cooldown=8, global_waiters=5, pool_waiters=3, bucket=8, refill=rng.choice((1.0, 2.0, 4.0)), queue_retry=2)
    drive = _Drive(run, "walk", kit, caps, seats, knobs)
    for seat, pool in ((seats[0], "p0"), (seats[1], "p1"), (seats[0], "p1"), (seats[1], "p0")):
        drive.call("prologue", "admit_or_wait", seat, pool, caps[pool], rng.randint(0, dl.MAX_PRIORITY), want=None)
    drive.call("prologue", "break_deadlocks", want=None)
    for _ in range(rng.randint(180, 240)):
        drive.now += rng.choice((0, 0, 1, 1, 2))
        blocked = {wait["seat"] for wait in drive.snap["waits"]}
        idle, loose = sorted({lease["seat"] for lease in drive.snap["leases"]} - blocked), [seat for seat in seats if seat not in blocked] or seats
        hot = [(seat, row["pool_id"]) for row in drive.snap["pools"] if not row["free"] for seat in idle if seat not in row["holders"]]
        phase, (seat, pool) = rng.choices(list(WALK_PHASES), weights=list(WALK_PHASES.values()))[0], rng.choice(hot) if hot and rng.random() < 0.6 else (rng.choice(loose if rng.random() < 0.85 else seats), rng.choice(sorted(caps)))
        if phase == "admit":
            _walk_admit(drive, rng, seat, pool)
        elif phase == "release":
            _walk_release(drive, rng, seat, pool)
        elif phase == "commit":
            busy, blocked = any(lease["seat"] == seat for lease in drive.snap["leases"]), any(wait["seat"] == seat for wait in drive.snap["waits"])
            drive.call(phase, "commit", seat, want="seat_blocked" if blocked else None if busy else "nothing_to_commit", check="commit_needs_a_runnable_holder")
        elif phase == "break":
            drive.call(phase, "break_deadlocks", want=None)
        else:
            _walk_fault(drive, rng, seat, pool)
    drive.now += 1
    _settle(drive, "drain", breaking=True)
    return drive.digest()


def _replay(run: SimRun, rng: random.Random, kit: Kit) -> None:
    first, again = (_walk(run, seed, kit) for seed in [rng.getrandbits(64)] * 2)
    run.require("walk.replay", "same_seed_same_digest", first == again, f"first={str(first[:3])[:150]} again={str(again[:3])[:150]}")


MUTANTS: tuple[tuple[str, Kit, Probe, str], ...] = (
    ("skip_victim_release", Kit(watchdog=_SkipVictimRelease), _rings, "victim_fully_unwound"), ("over_allocate_capacity", Kit(watchdog=_OverAllocate), _rings, "pool_used_within_capacity"),
    ("unseeded_victim_choice", Kit(watchdog=_UnseededVictim), _replay, "same_seed_same_digest"), ("accept_stale_epoch_release", Kit(watchdog=_StaleRelease), _rings, "stale_epoch_release_refused"),
    ("lost_wakeup_after_break", Kit(watchdog=_LostWakeup), _rings, "no_lost_wakeup"), ("no_queue_aging", Kit(watchdog=_NoAging), _fairness, "low_priority_waiter_not_starved"),
    ("ignore_livelock_window", Kit(tracker=_NoWindow), _livelock, "slow_aborts_never_quarantine"), ("bypass_queue_bound", Kit(gate=_NoQueueBound), _backpressure, "queue_bounds_hold"),
)


def _mutants(run: SimRun, rng: random.Random, root: Path) -> None:
    assert root.is_dir() and len({name for name, *_ in MUTANTS}) == len(MUTANTS) >= 5
    for name, kit, probe, target in MUTANTS:
        scratch, seed = SimRun(run.seed), rng.getrandbits(64)
        try:
            probe(scratch, random.Random(seed), kit)
        except Exception as exc:
            scratch.require(name, "no_unhandled_exception", False, repr(exc))
        hits = sorted({violation.invariant for violation in scratch.violations})
        run.require(f"deadlock_mutants.{name}", "mutant_caught_by_target_invariant", target in hits, f"target={target} hits={hits}")
        run.note(["deadlock_mutant", name, target in hits])


DEADLOCK_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("deadlock_rings", lambda run, rng, root: _rings(run, rng, REAL)), ("deadlock_shapes", lambda run, rng, root: _shapes(run, rng, REAL)),
    ("deadlock_fairness", lambda run, rng, root: _fairness(run, rng, REAL)), ("deadlock_livelock", lambda run, rng, root: _livelock(run, rng, REAL)),
    ("deadlock_backpressure", lambda run, rng, root: _backpressure(run, rng, REAL)), ("deadlock_walk", lambda run, rng, root: _replay(run, rng, REAL)), ("deadlock_mutants", _mutants),
)

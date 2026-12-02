from __future__ import annotations

import math
import re
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from .codec import Reject, strict_int

MAX_SEATS, MAX_POOLS, MAX_WAITERS, MAX_CAPACITY, MAX_PRIORITY = 64, 32, 64, 1024, 15
MAX_TICK, MAX_SPAN_TICKS, MAX_BUCKET_TOKENS = 2**53, 1_000_000, 1_000_000
MAX_CYCLES, MAX_CYCLE_LIMIT, MAX_BREAKS, MAX_ABORT_EVENTS = 64, 4096, MAX_SEATS, 64
ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
COOLDOWN_ERRORS = ("seat_backing_off", "seat_quarantined")
OVERLOAD_ERRORS = ("pool_queue_full", "global_queue_full", "admission_rate_limited")
LIVELOCK_KINDS = ("ping_pong", "abort_storm")
LEDGER_KEYS = ("offered", "granted", "enqueued", "rejected", "promoted", "cancelled", "released", "preempted")
COUNT_KEYS = ("calls", "invalid", "deferred", "throttled", "cycles_broken", "stale_releases")
View = dict[str, Any]
Ranking = tuple[int, int, int, str]
AbortLog = deque[tuple[int, tuple[str, ...]]]


@dataclass(frozen=True)
class Lease:
    seat: str
    pool: str
    units: int
    priority: int
    epoch: int
    acquired_tick: int


@dataclass(frozen=True)
class Wait:
    seat: str
    pool: str
    units: int
    priority: int
    seq: int
    queued_tick: int


@dataclass
class ResourcePoolState:
    pool_id: str
    capacity: int
    leases: dict[str, Lease] = field(default_factory=dict)
    queue: dict[str, Wait] = field(default_factory=dict)

    @property
    def used(self) -> int:
        return sum(lease.units for lease in self.leases.values())

    @property
    def free(self) -> int:
        return self.capacity - self.used

    def assert_invariants(self) -> None:
        assert 1 <= self.capacity <= MAX_CAPACITY and len(self.leases) <= MAX_SEATS and len(self.queue) <= MAX_WAITERS
        assert 0 <= self.used <= self.capacity, "a pool never grants more than its capacity"
        assert not set(self.leases) & set(self.queue), "a seat never waits on a pool it holds"
        assert all(lease.seat == seat and lease.pool == self.pool_id and lease.units >= 1 for seat, lease in self.leases.items())
        assert all(wait.seat == seat and wait.pool == self.pool_id and 1 <= wait.units <= self.capacity for seat, wait in self.queue.items())

    def view(self, order: Sequence[Wait]) -> View:
        assert len(order) == len(self.queue)
        return {"pool_id": self.pool_id, "capacity": self.capacity, "used": self.used, "free": self.free, "holders": sorted(self.leases), "queue": [wait.seat for wait in order]}


@dataclass
class _Frame:
    node: str
    index: int = 0
    found: bool = False


def _unblock(node: str, blocked: set[str], parked: dict[str, set[str]], bound: int) -> int:
    stack, steps = [node], 0
    while stack:
        steps += 1
        assert steps <= bound
        current = stack.pop()
        if current in blocked:
            blocked.discard(current)
            stack.extend(sorted(parked[current]))
            parked[current].clear()
    return steps


def find_cycles(graph: Mapping[str, Sequence[str]], limit: int = MAX_CYCLES) -> list[tuple[str, ...]]:
    nodes, edges = sorted(graph), sum(len(targets) for targets in graph.values())
    assert len(nodes) <= MAX_SEATS and 1 <= limit <= MAX_CYCLE_LIMIT
    assert all(node not in graph[node] and list(graph[node]) == sorted(set(graph[node])) and set(graph[node]) <= set(nodes) for node in nodes)
    budget, steps, cycles = 8 * (len(nodes) + edges + 1) * (limit + len(nodes) + 1), 0, list[tuple[str, ...]]()
    for start in nodes:
        if len(cycles) >= limit:
            break
        blocked, parked, frames = {start}, {node: set[str]() for node in nodes}, [_Frame(start)]
        while frames:
            steps += 1
            assert steps <= budget, "cycle search stays inside its polynomial bound"
            frame = frames[-1]
            targets = graph[frame.node]
            if frame.index < len(targets) and len(cycles) < limit:
                target, frame.index = targets[frame.index], frame.index + 1
                if target == start:
                    cycles.append(tuple(item.node for item in frames))
                    frame.found = True
                elif target > start and target not in blocked:
                    blocked.add(target)
                    frames.append(_Frame(target))
                continue
            frames.pop()
            if frame.found:
                steps += _unblock(frame.node, blocked, parked, budget)
                if frames:
                    frames[-1].found = True
            else:
                for target in targets:
                    if target > start:
                        parked[target].add(frame.node)
    assert cycles == sorted(set(cycles)) and all(cycle[0] == min(cycle) and len(set(cycle)) == len(cycle) >= 2 for cycle in cycles)
    return cycles


class LivelockTracker:
    def __init__(self, window_ticks: int, max_aborts_in_window: int, cooldown_ticks: int) -> None:
        assert all(strict_int(value) is not None for value in (window_ticks, max_aborts_in_window, cooldown_ticks))
        assert 1 <= window_ticks <= MAX_SPAN_TICKS and 1 <= cooldown_ticks <= MAX_SPAN_TICKS and 1 <= max_aborts_in_window < MAX_ABORT_EVENTS
        self.window_ticks, self.max_aborts_in_window, self.cooldown_ticks = window_ticks, max_aborts_in_window, cooldown_ticks
        self._aborts: dict[str, AbortLog] = {}
        self._cooldown: dict[str, int] = {}
        self.quarantines = 0

    def _horizon(self, now: int) -> int:
        return now - self.window_ticks

    def _recent(self, seat: str, now: int) -> AbortLog:
        events = self._aborts.setdefault(seat, deque(maxlen=MAX_ABORT_EVENTS))
        assert len(self._aborts) <= MAX_SEATS
        for _ in range(len(events)):
            if events[0][0] > self._horizon(now):
                break
            events.popleft()
        return events

    def note_abort(self, seat: str, rivals: Sequence[str], now_tick: int) -> View | None:
        assert ID_RE.fullmatch(seat) is not None and seat not in rivals and len(rivals) < MAX_SEATS and 0 <= now_tick <= MAX_TICK
        events = self._recent(seat, now_tick)
        assert not events or events[-1][0] <= now_tick
        events.append((now_tick, tuple(sorted(rivals))))
        peers = sorted({peer for _, group in events for peer in group})
        mutual = [peer for peer in peers if any(seat in group for _, group in self._recent(peer, now_tick))]
        volley = sum(1 for _, group in events if set(group) & set(mutual)) + sum(1 for peer in mutual for _, group in self._aborts[peer] if seat in group)
        kind = "ping_pong" if volley > self.max_aborts_in_window else "abort_storm" if len(events) > self.max_aborts_in_window else None
        if kind is None:
            return None
        assert kind in LIVELOCK_KINDS and (kind == "abort_storm" or mutual)
        self.quarantines += 1
        self._cooldown[seat] = now_tick + self.cooldown_ticks
        return {"seat": seat, "kind": kind, "rivals": mutual if kind == "ping_pong" else sorted(rivals), "aborts_in_window": len(events), "cooldown_until_tick": self._cooldown[seat]}

    def note_commit(self, seat: str) -> None:
        self._aborts.pop(seat, None)

    def cooldown_until(self, seat: str) -> int:
        return self._cooldown.get(seat, 0)

    def view(self, now_tick: int) -> View:
        counts = {seat: len(self._recent(seat, now_tick)) for seat in sorted(self._aborts)}
        return {
            "window_ticks": self.window_ticks, "max_aborts_in_window": self.max_aborts_in_window, "cooldown_ticks": self.cooldown_ticks, "quarantines": self.quarantines,
            "aborts_in_window": {seat: count for seat, count in counts.items() if count}, "cooldown_until_tick": {seat: self._cooldown[seat] for seat in sorted(self._cooldown) if self._cooldown[seat] > now_tick},
        }


class BackpressureGate:
    def __init__(self, max_global_waiters: int, max_pool_waiters: int, capacity: int, refill_per_tick: float, queue_retry_ticks: int = 1) -> None:
        assert all(strict_int(value) is not None for value in (max_global_waiters, max_pool_waiters, capacity, queue_retry_ticks))
        assert 1 <= max_pool_waiters <= max_global_waiters <= MAX_WAITERS and 1 <= capacity <= MAX_BUCKET_TOKENS and 1 <= queue_retry_ticks <= MAX_SPAN_TICKS
        assert isinstance(refill_per_tick, (int, float)) and not isinstance(refill_per_tick, bool) and math.isfinite(refill_per_tick) and refill_per_tick > 0
        self.max_global_waiters, self.max_pool_waiters, self.capacity, self.queue_retry_ticks = max_global_waiters, max_pool_waiters, capacity, queue_retry_ticks
        self.refill_per_tick = float(refill_per_tick)
        self._rate_num, self._rate_den = self.refill_per_tick.as_integer_ratio()
        self._tokens, self._fraction, self._last_tick = capacity, 0, 0
        self._queued: Counter[str] = Counter()
        self._count: Counter[str] = Counter()

    def _refill(self, now: int) -> None:
        assert self._last_tick <= now <= MAX_TICK
        added, fraction = divmod(self._fraction + (now - self._last_tick) * self._rate_num, self._rate_den)
        full = self._tokens + added >= self.capacity
        self._tokens, self._fraction, self._last_tick = (self.capacity, 0, now) if full else (self._tokens + added, fraction, now)

    def _queue_full(self, pool_id: str) -> str | None:
        if self._queued[pool_id] >= self.max_pool_waiters:
            return "pool_queue_full"
        return "global_queue_full" if sum(self._queued.values()) >= self.max_global_waiters else None

    def admit(self, pool_id: str, queues: bool, now_tick: int) -> None:
        self._refill(now_tick)
        self._count["offered"] += 1
        reason, retry = self._queue_full(pool_id) if queues else None, self.queue_retry_ticks
        if reason is None and self._tokens < 1:
            reason, retry = "admission_rate_limited", (self._rate_den - self._fraction + self._rate_num - 1) // self._rate_num
        if reason is not None:
            assert reason in OVERLOAD_ERRORS and retry >= 1
            self._count["rejected"] += 1
            self._assert_invariants()
            raise Reject(429, reason, pool_id=pool_id, retry_after_ticks=retry)
        self._tokens -= 1
        self._count["enqueued" if queues else "granted"] += 1
        if queues:
            self._queued[pool_id] += 1
        self._assert_invariants()

    def leave_queue(self, pool_id: str, granted: bool) -> None:
        assert self._queued[pool_id] >= 1
        self._queued[pool_id] -= 1
        self._count["promoted" if granted else "cancelled"] += 1
        self._assert_invariants()

    def lease_ended(self, preempted: bool) -> None:
        self._count["preempted" if preempted else "released"] += 1
        self._assert_invariants()

    def ledger(self) -> dict[str, int]:
        count = self._count
        return {**{key: count[key] for key in LEDGER_KEYS}, "queued": sum(self._queued.values()), "in_flight": count["granted"] + count["promoted"] - count["released"] - count["preempted"]}

    def _assert_invariants(self) -> None:
        ledger = self.ledger()
        assert ledger["offered"] == ledger["granted"] + ledger["enqueued"] + ledger["rejected"], "every offered admission is granted, queued or rejected"
        assert ledger["enqueued"] == ledger["promoted"] + ledger["cancelled"] + ledger["queued"], "no waiter leaks from a queue"
        assert ledger["in_flight"] >= 0 and 0 <= self._tokens <= self.capacity and 0 <= self._fraction < self._rate_den
        assert ledger["queued"] <= self.max_global_waiters and all(0 <= count <= self.max_pool_waiters for count in self._queued.values())

    def view(self) -> View:
        return {
            "max_global_waiters": self.max_global_waiters, "max_pool_waiters": self.max_pool_waiters, "capacity": self.capacity, "refill_per_tick": self.refill_per_tick,
            "tokens": self._tokens, "fraction": [self._fraction, self._rate_den], "last_tick": self._last_tick, "queued": {pool: self._queued[pool] for pool in sorted(self._queued) if self._queued[pool]},
        }


class DeadlockWatchdog:
    def __init__(self, pools: Mapping[str, int], seats: Sequence[str], gate: BackpressureGate, tracker: LivelockTracker, *, backoff_ticks: int, aging_ticks: int) -> None:
        assert 1 <= len(pools) <= MAX_POOLS and 1 <= len(seats) <= MAX_SEATS and len(set(seats)) == len(seats)
        assert all(isinstance(name, str) and ID_RE.fullmatch(name) is not None for name in (*pools, *seats))
        assert all(strict_int(capacity) is not None and 1 <= capacity <= MAX_CAPACITY for capacity in pools.values())
        assert all(strict_int(value) is not None and 1 <= value <= MAX_SPAN_TICKS for value in (backoff_ticks, aging_ticks))
        assert not any(gate.ledger().values()), "a gate serves exactly one watchdog"
        self.seats, self.gate, self.tracker, self.backoff_ticks, self.aging_ticks = tuple(sorted(seats)), gate, tracker, backoff_ticks, aging_ticks
        self._pools = {pool_id: ResourcePoolState(pool_id, pools[pool_id]) for pool_id in sorted(pools)}
        self._waiting: dict[str, str] = {}
        self._backoff: dict[str, int] = {}
        self._count: Counter[str] = Counter()
        self._epoch = self._seq = self._tick = 0

    def _advance(self, raw: Any) -> int:
        now = strict_int(raw)
        if now is None or not 0 <= now <= MAX_TICK:
            raise Reject(400, "invalid_tick")
        if now < self._tick:
            raise Reject(409, "tick_regressed", now_tick=now, last_tick=self._tick)
        self._tick = now
        return now

    def _seat(self, raw: Any) -> str:
        if not isinstance(raw, str) or ID_RE.fullmatch(raw) is None:
            raise Reject(400, "invalid_seat_id")
        if raw not in self.seats:
            raise Reject(404, "unknown_seat", seat_id=raw)
        return raw

    def _pool(self, raw: Any) -> ResourcePoolState:
        if not isinstance(raw, str) or ID_RE.fullmatch(raw) is None:
            raise Reject(400, "invalid_pool_id")
        pool = self._pools.get(raw)
        if pool is None:
            raise Reject(404, "unknown_pool", pool_id=raw)
        return pool

    def _rank(self, wait: Wait) -> tuple[int, int]:
        return wait.queued_tick - wait.priority * self.aging_ticks, wait.seq

    def _order(self, pool: ResourcePoolState) -> list[Wait]:
        return sorted(pool.queue.values(), key=self._rank)

    def _fits(self, pool: ResourcePoolState, units: int) -> bool:
        return units <= pool.free

    def _epoch_matches(self, lease: Lease, epoch: int) -> bool:
        return lease.epoch == epoch

    def _pick_victim(self, ranking: Sequence[Ranking]) -> str:
        return ranking[0][3]

    def _assert_invariants(self) -> None:
        epochs, ledger = list[int](), self.gate.ledger()
        for pool_id, pool in self._pools.items():
            pool.assert_invariants()
            order = self._order(pool)
            assert pool.pool_id == pool_id and all(self._waiting.get(wait.seat) == pool_id for wait in order)
            assert not order or (pool.leases and not self._fits(pool, order[0].units)), "a queue head that fits is granted, never left waiting"
            epochs += [lease.epoch for lease in pool.leases.values()]
        assert len(self._waiting) == ledger["queued"] <= MAX_WAITERS and len(self._waiting) == sum(len(pool.queue) for pool in self._pools.values())
        assert len(set(epochs)) == len(epochs) == ledger["in_flight"] and all(1 <= epoch <= self._epoch for epoch in epochs), "each live lease has one epoch"
        assert set(self._waiting) <= set(self.seats) and set(self._backoff) <= set(self.seats)
        assert self._count["calls"] == self._count["invalid"] + self._count["deferred"] + ledger["offered"] and self._count["throttled"] == ledger["rejected"]

    def _grant(self, pool: ResourcePoolState, seat: str, units: int, priority: int, now: int) -> Lease:
        assert seat not in pool.leases and seat not in pool.queue and 1 <= units <= pool.capacity
        self._epoch += 1
        pool.leases[seat] = Lease(seat, pool.pool_id, units, priority, self._epoch, now)
        return pool.leases[seat]

    def _unqueue(self, seat: str, granted: bool) -> Wait:
        pool = self._pools[self._waiting.pop(seat)]
        self.gate.leave_queue(pool.pool_id, granted)
        return pool.queue.pop(seat)

    def _promote_all(self, now: int) -> list[View]:
        promoted: list[View] = []
        for pool in self._pools.values():
            for wait in self._order(pool):
                if not self._fits(pool, wait.units):
                    break
                self._unqueue(wait.seat, True)
                promoted.append(asdict(self._grant(pool, wait.seat, wait.units, wait.priority, now)))
        return promoted

    def _end_leases(self, seat: str, preempted: bool) -> list[View]:
        ended: list[View] = []
        for pool in self._pools.values():
            lease = pool.leases.pop(seat, None)
            if lease is not None:
                self.gate.lease_ended(preempted)
                ended.append(asdict(lease))
        return ended

    def _preempt(self, seat: str) -> list[View]:
        return self._end_leases(seat, True)

    def _cooldown(self, seat: str, now: int) -> tuple[int, str]:
        quarantine, backoff = self.tracker.cooldown_until(seat), self._backoff.get(seat, 0)
        if backoff <= now:
            self._backoff.pop(seat, None)
        return max(quarantine, backoff), "seat_quarantined" if quarantine > now else "seat_backing_off"

    def _admit(self, seat_id: Any, pool_id: Any, units: Any, priority: Any, now_tick: Any) -> View:
        now, seat, pool = self._advance(now_tick), self._seat(seat_id), self._pool(pool_id)
        want, rank = strict_int(units), strict_int(priority)
        if want is None or not 1 <= want <= pool.capacity:
            raise Reject(400, "invalid_units", limit=pool.capacity)
        if rank is None or not 0 <= rank <= MAX_PRIORITY:
            raise Reject(400, "invalid_priority", limit=MAX_PRIORITY)
        if seat in pool.leases:
            raise Reject(409, "duplicate_hold", pool_id=pool.pool_id, lease_epoch=pool.leases[seat].epoch)
        if seat in self._waiting:
            raise Reject(409, "duplicate_wait" if self._waiting[seat] == pool.pool_id else "seat_blocked", pool_id=self._waiting[seat])
        until, error = self._cooldown(seat, now)
        if now < until:
            raise Reject(429, error, retry_after_ticks=until - now)
        wait = Wait(seat, pool.pool_id, want, rank, self._seq + 1, now)
        direct = self._fits(pool, want) and all(self._rank(wait) < self._rank(other) for other in pool.queue.values())
        self.gate.admit(pool.pool_id, not direct, now)
        self._seq += 1
        if direct:
            return {"status": "granted", "lease": asdict(self._grant(pool, seat, want, rank, now)), "wait": None, "blockers": []}
        pool.queue[seat], self._waiting[seat] = wait, pool.pool_id
        return {"status": "queued", "lease": None, "wait": asdict(wait), "blockers": sorted(pool.leases)}

    def admit_or_wait(self, seat_id: Any, pool_id: Any, units: Any, priority: Any, now_tick: Any) -> View:
        self._count["calls"] += 1
        try:
            out = self._admit(seat_id, pool_id, units, priority, now_tick)
        except Reject as exc:
            error = exc.body["error"]
            assert (exc.status == 429) == (error in COOLDOWN_ERRORS or error in OVERLOAD_ERRORS)
            self._count["deferred" if error in COOLDOWN_ERRORS else "throttled" if error in OVERLOAD_ERRORS else "invalid"] += 1
            self._assert_invariants()
            raise
        assert (out["lease"] is None) == (out["status"] == "queued") == bool(out["blockers"])
        self._assert_invariants()
        return out

    def release(self, seat_id: Any, pool_id: Any, lease_epoch: Any, now_tick: Any) -> View:
        now, seat, pool = self._advance(now_tick), self._seat(seat_id), self._pool(pool_id)
        epoch, lease = strict_int(lease_epoch), pool.leases.get(seat)
        if epoch is None or epoch < 1:
            raise Reject(400, "invalid_lease_epoch")
        if lease is None or not self._epoch_matches(lease, epoch):
            self._count["stale_releases"] += 1
            raise Reject(409, "stale_lease_epoch" if epoch <= self._epoch else "unknown_lease_epoch", lease_epoch=epoch, active_epoch=None if lease is None else lease.epoch)
        del pool.leases[seat]
        self.gate.lease_ended(False)
        out = {"released": [asdict(lease)], "promoted": self._promote_all(now)}
        self._assert_invariants()
        return out

    def commit(self, seat_id: Any, now_tick: Any) -> View:
        now, seat = self._advance(now_tick), self._seat(seat_id)
        if seat in self._waiting:
            raise Reject(409, "seat_blocked", pool_id=self._waiting[seat])
        if not any(seat in pool.leases for pool in self._pools.values()):
            raise Reject(409, "nothing_to_commit", seat_id=seat)
        released = self._end_leases(seat, False)
        self.tracker.note_commit(seat)
        out = {"seat": seat, "released": released, "promoted": self._promote_all(now)}
        self._assert_invariants()
        return out

    def wait_edges(self) -> list[tuple[str, str]]:
        edges = sorted((seat, holder) for seat, pool_id in self._waiting.items() for holder in self._pools[pool_id].leases)
        assert len(edges) <= MAX_WAITERS * MAX_SEATS and all(seat != holder for seat, holder in edges), "the wait-for graph has no self-loop"
        return edges

    def stuck_seats(self) -> tuple[str, ...]:
        waiting = set(self._waiting)
        for _ in range(len(waiting)):
            ready: list[str] = []
            for pool in self._pools.values():
                queue = [wait for wait in self._order(pool) if wait.seat in waiting]
                if queue and queue[0].units <= pool.capacity - sum(lease.units for seat, lease in pool.leases.items() if seat in waiting):
                    ready.append(queue[0].seat)
            if not ready:
                break
            waiting.difference_update(ready)
        return tuple(sorted(waiting))

    def detect_deadlock_cycles(self) -> list[tuple[str, ...]]:
        stuck = set(self.stuck_seats())
        graph = {seat: sorted(stuck.intersection(self._pools[self._waiting[seat]].leases)) for seat in sorted(stuck)}
        cycles = find_cycles(graph)
        assert bool(cycles) == bool(stuck), "every deadlocked seat reaches a wait-for cycle of deadlocked seats"
        return cycles

    def _victim_rank(self, seat: str) -> Ranking:
        held = [pool.leases[seat] for pool in self._pools.values() if seat in pool.leases]
        wait = self._pools[self._waiting[seat]].queue[seat]
        assert held, "a seat on a wait-for cycle holds a lease"
        return max([wait.priority, *(lease.priority for lease in held)]), -min(lease.acquired_tick for lease in held), len(held), seat

    def _break_cycle(self, cycle: tuple[str, ...], now: int) -> View:
        ranking = sorted(self._victim_rank(seat) for seat in cycle)
        victim = self._pick_victim(ranking)
        assert victim in cycle and len(cycle) >= 2
        wait, preempted, retry = self._unqueue(victim, False), self._preempt(victim), now + self.backoff_ticks
        self._backoff[victim] = retry
        self._count["cycles_broken"] += 1
        quarantine = self.tracker.note_abort(victim, [seat for seat in cycle if seat != victim], now)
        return {
            "cycle": list(cycle), "victim": victim, "ranking": [[priority, -since, held, seat] for priority, since, held, seat in ranking], "cancelled_wait": asdict(wait),
            "preempted": preempted, "retry_tick": retry, "quarantine": quarantine, "promoted": self._promote_all(now),
        }

    def break_deadlocks(self, now_tick: Any) -> list[View]:
        now, breaks = self._advance(now_tick), list[View]()
        for _ in range(MAX_BREAKS):
            cycles = self.detect_deadlock_cycles()
            if not cycles:
                break
            breaks.append(self._break_cycle(cycles[0], now))
        assert not self.stuck_seats(), "no deadlock survives a break pass"
        self._assert_invariants()
        return breaks

    def metrics(self) -> dict[str, int]:
        return {**self.gate.ledger(), **{key: self._count[key] for key in COUNT_KEYS}, "quarantines": self.tracker.quarantines}

    def snapshot(self) -> View:
        pools = list(self._pools.values())
        leases = sorted((lease for pool in pools for lease in pool.leases.values()), key=lambda lease: lease.epoch)
        waits = sorted((wait for pool in pools for wait in pool.queue.values()), key=lambda wait: wait.seq)
        return {
            "tick": self._tick, "epoch": self._epoch, "pools": [pool.view(self._order(pool)) for pool in pools], "leases": [asdict(lease) for lease in leases],
            "waits": [asdict(wait) for wait in waits], "edges": [list(edge) for edge in self.wait_edges()], "metrics": self.metrics(),
            "backoff": {seat: self._backoff[seat] for seat in sorted(self._backoff) if self._backoff[seat] > self._tick},
            "livelock": self.tracker.view(self._tick), "gate": self.gate.view(),
        }

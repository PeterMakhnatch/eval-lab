from __future__ import annotations

import json
import math
import re
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from .codec import Reject, is_sha256_hex, json_safe, sha256_hex, strict_int

MAX_SEATS, MAX_POOLS, MAX_CAPACITY, MAX_WAITERS, MAX_REQUEST_POOLS = 64, 32, 1024, 64, 16
MAX_WINDOW, MAX_SESSIONS, MAX_TASKS, MAX_SEQ = 256, 64, 1024, 2**53
MAX_CLOCK_SEC, MAX_WAIT_SEC, MAX_TTL_SEC, MAX_DIGEST_DEPTH, MAX_DIGEST_NODES = 1e9, 3600.0, 86400.0, 16, 1 << 18
ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
VERDICTS = ("ok", "loop_detected", "escalate")
LOOP_KINDS = ("refusal_escalation", "ping_pong", "repeat")
SCHEDULER_METRICS = ("calls", "refused", "granted", "queued", "promoted", "timed_out", "cancelled_waits", "cancelled_grants", "released")
LEDGER_METRICS = ("calls", "refused", "acquired", "takeovers", "renewed", "no_progress", "completed", "released", "already_done")
View = dict[str, Any]
Entry = tuple[str, str, str, str, bool]
Item = tuple[str, int]


def _is_name(raw: Any) -> bool:
    return isinstance(raw, str) and ID_RE.fullmatch(raw) is not None


def _is_count(raw: Any, lo: int, hi: int) -> bool:
    return strict_int(raw) is not None and lo <= raw <= hi


def _name(raw: Any, error: str) -> str:
    if not _is_name(raw):
        raise Reject(400, error)
    return raw


def _count(raw: Any, lo: int, hi: int, error: str) -> int:
    if not _is_count(raw, lo, hi):
        raise Reject(400, error)
    return raw


def _number(raw: Any, lo: float, hi: float, error: str, *, open_lo: bool = False) -> float:
    finite = type(raw) is int or (type(raw) is float and math.isfinite(raw))
    value = round(float(raw), 6) if finite and lo <= raw <= hi else lo - 1
    if value < lo or (open_lo and value == lo):
        raise Reject(400, error)
    return value


def _roster(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or not 1 <= len(raw) <= MAX_SEATS:
        raise Reject(400, "invalid_seats")
    if not all(_is_name(seat) for seat in raw):
        raise Reject(400, "invalid_seat")
    if len(set(raw)) != len(raw):
        raise Reject(400, "duplicate_seat")
    return tuple(sorted(raw))


def _seat(raw: Any, roster: tuple[str, ...]) -> str:
    seat = _name(raw, "invalid_seat")
    if seat not in roster:
        raise Reject(404, "unknown_seat")
    return seat


def _pairs(raw: Any) -> list[tuple[Any, Any]]:
    if isinstance(raw, Mapping):
        pairs = list(raw.items())
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and all(isinstance(item, (tuple, list)) and len(item) == 2 for item in raw):
        pairs = [(item[0], item[1]) for item in raw]
    else:
        raise Reject(400, "invalid_request")
    if not 1 <= len(pairs) <= MAX_REQUEST_POOLS:
        raise Reject(400, "too_many_pools" if pairs else "empty_request")
    return pairs


def _ascending(items: Sequence[Item]) -> bool:
    return 1 <= len(items) <= MAX_REQUEST_POOLS and all(left[0] < right[0] for left, right in zip(items, items[1:], strict=False))


def _suffix_len(flags: Sequence[bool]) -> int:
    return next((index for index, flag in enumerate(reversed(flags)) if not flag), len(flags))


def snapshot_digest(snapshot: Mapping[str, Any]) -> str:
    try:
        return sha256_hex(json.dumps(json_safe(snapshot, MAX_DIGEST_DEPTH, MAX_DIGEST_NODES), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (ValueError, TypeError) as exc:
        raise Reject(400, "invalid_snapshot") from exc


class _Clocked:
    now: float
    metrics: dict[str, int]
    _ticked: bool

    def _assert_invariants(self) -> None:
        raise NotImplementedError

    @contextmanager
    def _metered(self) -> Iterator[None]:
        self.metrics["calls"] += 1
        self._ticked = False
        try:
            yield
        except Reject:
            self.metrics["refused"] += 1
            raise
        finally:
            if self._ticked:
                self._assert_invariants()

    def _clock(self, raw: Any) -> float:
        now = _number(raw, 0, MAX_CLOCK_SEC, "invalid_now")
        if now < self.now:
            raise Reject(409, "clock_regressed", now=self.now)
        self.now, self._ticked = now, True
        return now


@dataclass
class _Reservation:
    reservation_id: int
    seat: str
    items: tuple[Item, ...]
    status: str
    requested_at: float
    deadline: float
    granted_at: float | None

    def pool_keys(self) -> list[str]:
        return [key for key, _ in self.items]

    def view(self) -> View:
        return {"reservation_id": self.reservation_id, "seat": self.seat, "items": [[key, count] for key, count in self.items], "status": self.status, "requested_at": self.requested_at, "deadline": self.deadline, "granted_at": self.granted_at}


class PermitScheduler(_Clocked):
    def __init__(self, capacities: Mapping[str, int], seats: Sequence[str], *, max_waiters: int = 16, default_wait_timeout_sec: float = 30.0) -> None:
        if not isinstance(capacities, Mapping) or not 1 <= len(capacities) <= MAX_POOLS:
            raise Reject(400, "invalid_capacities")
        if not all(_is_name(key) for key in capacities):
            raise Reject(400, "invalid_pool_key")
        if not all(_is_count(value, 1, MAX_CAPACITY) for value in capacities.values()):
            raise Reject(400, "invalid_capacity")
        self.seats = _roster(seats)
        self.max_waiters = _count(max_waiters, 1, MAX_WAITERS, "invalid_max_waiters")
        self.default_wait_timeout_sec = _number(default_wait_timeout_sec, 0, MAX_WAIT_SEC, "invalid_wait_timeout")
        self.capacities: dict[str, int] = {key: capacities[key] for key in sorted(capacities)}
        self.used: dict[str, int] = dict.fromkeys(self.capacities, 0)
        self.now, self.next_reservation_id, self._ticked = 0.0, 1, False
        self.metrics: dict[str, int] = dict.fromkeys(SCHEDULER_METRICS, 0)
        self._live, self._queue, self._timeouts = dict[str, _Reservation](), list[_Reservation](), dict[str, _Reservation]()
        self._assert_invariants()

    def _canonical(self, items: Sequence[tuple[str, int]]) -> list[tuple[str, int]]:
        return [(key, count) for key, count in sorted(items, key=lambda item: item[0])]

    def _fits(self, pool_key: str, count: int) -> bool:
        return self.capacities[pool_key] - self.used[pool_key] >= count

    def _undo_order(self, taken: Sequence[tuple[str, int]]) -> list[tuple[str, int]]:
        return list(reversed(taken))

    def _conflicts(self, items: Sequence[tuple[str, int]], blocked: set[str]) -> bool:
        return any(key in blocked for key, _ in items)

    def _expired(self, deadline: float, now: float) -> bool:
        return deadline <= now

    def _queue_full(self) -> bool:
        return len(self._queue) >= self.max_waiters

    def _grants(self) -> list[_Reservation]:
        return sorted((res for res in self._live.values() if res.status == "granted"), key=lambda res: res.reservation_id)

    def _assert_invariants(self) -> None:
        grants, held = self._grants(), dict.fromkeys(self.capacities, 0)
        for res in grants:
            assert res.granted_at is not None and self._live[res.seat] is res
            for key, count in res.items:
                held[key] += count
        for key, capacity in self.capacities.items():
            assert 0 <= self.used[key] <= capacity and self.used[key] == held[key], "pool usage equals the permits held by grants"
        assert all(res.status == "queued" and res.granted_at is None and self._live.get(res.seat) is res for res in self._queue), "a queued seat holds nothing"
        assert len(self._live) == len(grants) + len(self._queue) <= len(self.seats) and set(self._live) <= set(self.seats), "one live reservation per seat"
        assert len(self._queue) <= self.max_waiters
        metric = self.metrics
        assert metric["granted"] + metric["promoted"] == metric["released"] + metric["cancelled_grants"] + len(grants)
        assert metric["queued"] == metric["promoted"] + metric["timed_out"] + metric["cancelled_waits"] + len(self._queue)
        ids = [res.reservation_id for res in self._live.values()]
        assert len(set(ids)) == len(ids) and all(1 <= rid < self.next_reservation_id for rid in ids)
        assert all(_ascending(res.items) for res in self._live.values()), "grants and queue items are canonical"
        assert all(res.status == "timed_out" and res.seat == seat for seat, res in self._timeouts.items())

    def _give_back(self, taken: Sequence[Item]) -> list[list[Any]]:
        rows: list[list[Any]] = []
        for key, count in self._undo_order(taken):
            assert 0 < count <= self.used[key]
            self.used[key] -= count
            rows.append(["undo", key, count])
        return rows

    def _attempt(self, items: Sequence[Item]) -> tuple[bool, list[list[Any]]]:
        assert 1 <= len(items) <= MAX_REQUEST_POOLS
        taken, trace = list[Item](), list[list[Any]]()
        for key, count in items:
            if not self._fits(key, count):
                return False, [*trace, ["short", key, count], *self._give_back(taken)]
            self.used[key] += count
            taken.append((key, count))
            trace.append(["take", key, count])
        return True, trace

    def _promote(self, now: float) -> list[View]:
        blocked, promoted, kept = set[str](), list[View](), list[_Reservation]()
        for res in self._queue:
            if not self._conflicts(res.items, blocked) and self._attempt(res.items)[0]:
                res.status, res.granted_at = "granted", now
                self.metrics["promoted"] += 1
                promoted.append(res.view())
                continue
            blocked.update(res.pool_keys())
            kept.append(res)
        self._queue = kept
        return promoted

    def _tick(self, now_raw: Any) -> tuple[float, list[View], list[View]]:
        now = self._clock(now_raw)
        timed_out, kept = list[View](), list[_Reservation]()
        for res in self._queue:
            if not self._expired(res.deadline, now):
                kept.append(res)
                continue
            res.status, self._timeouts[res.seat] = "timed_out", self._live.pop(res.seat)
            self.metrics["timed_out"] += 1
            timed_out.append(res.view())
        self._queue = kept
        return now, timed_out, self._promote(now)

    def _request(self, raw: Any) -> list[Item]:
        pairs = _pairs(raw)
        for key, count in pairs:
            if not _is_name(key):
                raise Reject(400, "invalid_pool_key")
            if not _is_count(count, 1, MAX_SEQ):
                raise Reject(400, "invalid_count")
        if len({key for key, _ in pairs}) != len(pairs):
            raise Reject(400, "duplicate_pool")
        items = self._canonical(pairs)
        for key, count in items:
            capacity = self.capacities.get(key)
            if capacity is None:
                raise Reject(404, "unknown_pool", pool_key=key)
            if count > capacity:
                raise Reject(409, "exceeds_capacity", pool_key=key, capacity=capacity)
        return items

    def acquire(self, seat: Any, request: Any, wait_timeout_sec: Any, now: Any) -> View:
        with self._metered():
            name, items = _seat(seat, self.seats), self._request(request)
            timeout = self.default_wait_timeout_sec if wait_timeout_sec is None else _number(wait_timeout_sec, 0, MAX_WAIT_SEC, "invalid_wait_timeout")
            at, timed_out, promoted = self._tick(now)
            busy = self._live.get(name)
            if busy is not None:
                refusal = Reject(409, "seat_busy", reservation_id=busy.reservation_id)
                refusal.body["status"] = busy.status
                raise refusal
            blocked = {key for waiter in self._queue for key in waiter.pool_keys()}
            granted, trace = (False, []) if self._conflicts(items, blocked) else self._attempt(items)
            if not granted and timeout == 0:
                raise Reject(408, "pool_wait_timeout", waited_sec=0.0, pools=[key for key, _ in items])
            if not granted and self._queue_full():
                raise Reject(429, "wait_queue_full", limit=self.max_waiters)
            res = _Reservation(self.next_reservation_id, name, tuple(items), "granted" if granted else "queued", at, round(at + timeout, 6), at if granted else None)
            self.next_reservation_id += 1
            self._live[name] = res
            self._queue += [] if granted else [res]
            self.metrics["granted" if granted else "queued"] += 1
            return {"status": res.status, "reservation": res.view(), "trace": trace, "timed_out": timed_out, "promoted": promoted}

    def _locate(self, seat_raw: Any, rid_raw: Any, now_raw: Any) -> tuple[_Reservation, list[View], list[View]]:
        seat, rid = _seat(seat_raw, self.seats), _count(rid_raw, 1, MAX_SEQ, "invalid_reservation_id")
        _, timed_out, promoted = self._tick(now_raw)
        live, last = self._live.get(seat), self._timeouts.get(seat)
        if live is not None and live.reservation_id == rid:
            return live, timed_out, promoted
        if last is not None and last.reservation_id == rid:
            raise Reject(408, "pool_wait_timeout", reservation_id=rid, waited_sec=round(last.deadline - last.requested_at, 6), pools=last.pool_keys())
        if rid < self.next_reservation_id:
            raise Reject(409, "stale_reservation", reservation_id=rid)
        raise Reject(404, "unknown_reservation", reservation_id=rid)

    def _finish(self, res: _Reservation, status: str, timed_out: list[View], promoted: list[View]) -> View:
        if res.status == "granted":
            trace, metric = self._give_back(res.items), "released" if status == "released" else "cancelled_grants"
        else:
            assert status == "cancelled" and res.status == "queued"
            self._queue = [waiter for waiter in self._queue if waiter is not res]
            trace, metric = [], "cancelled_waits"
        res.status = status
        del self._live[res.seat]
        self.metrics[metric] += 1
        return {"status": status, "reservation": res.view(), "trace": trace, "timed_out": timed_out, "promoted": promoted + self._promote(self.now)}

    def poll(self, seat: Any, reservation_id: Any, now: Any) -> View:
        with self._metered():
            res, timed_out, promoted = self._locate(seat, reservation_id, now)
            return {"status": res.status, "reservation": res.view(), "timed_out": timed_out, "promoted": promoted}

    def release(self, seat: Any, reservation_id: Any, now: Any) -> View:
        with self._metered():
            res, timed_out, promoted = self._locate(seat, reservation_id, now)
            if res.status == "queued":
                raise Reject(409, "not_granted", reservation_id=res.reservation_id)
            return self._finish(res, "released", timed_out, promoted)

    def cancel(self, seat: Any, reservation_id: Any, now: Any) -> View:
        with self._metered():
            res, timed_out, promoted = self._locate(seat, reservation_id, now)
            return self._finish(res, "cancelled", timed_out, promoted)

    def advance(self, now: Any) -> View:
        with self._metered():
            at, timed_out, promoted = self._tick(now)
            return {"now": at, "timed_out": timed_out, "promoted": promoted}

    def snapshot(self) -> View:
        grants = self._grants()
        holders = {key: {res.seat: count for res in grants for item, count in res.items if item == key} for key in self.capacities}
        pools = [{"pool_key": key, "capacity": cap, "used": self.used[key], "free": cap - self.used[key], "holders": dict(sorted(holders[key].items()))} for key, cap in self.capacities.items()]
        return {"now": self.now, "next_reservation_id": self.next_reservation_id, "max_waiters": self.max_waiters, "default_wait_timeout_sec": self.default_wait_timeout_sec, "seats": list(self.seats), "pools": pools,
                "grants": [res.view() for res in grants], "queue": [res.view() for res in self._queue], "timeouts": {seat: self._timeouts[seat].view() for seat in sorted(self._timeouts)}, "metrics": {name: self.metrics[name] for name in SCHEDULER_METRICS}}

    def digest(self) -> str:
        return snapshot_digest(self.snapshot())


@dataclass
class _Session:
    entries: deque[Entry]
    observed: int = 0
    detections: int = 0


class LivelockBreaker:
    def __init__(self, *, window: int = 32, repeat_threshold: int = 3, pingpong_threshold: int = 4, max_consecutive_refusals: int = 3, max_sessions: int = 16) -> None:
        self.window = _count(window, 2, MAX_WINDOW, "invalid_window")
        self.repeat_threshold = _count(repeat_threshold, 2, self.window, "invalid_repeat_threshold")
        self.pingpong_threshold = _count(pingpong_threshold, 2, self.window, "invalid_pingpong_threshold")
        self.max_consecutive_refusals = _count(max_consecutive_refusals, 1, self.window, "invalid_max_consecutive_refusals")
        self.max_sessions = _count(max_sessions, 1, MAX_SESSIONS, "invalid_max_sessions")
        self._sessions: dict[str, _Session] = {}
        self._assert_invariants()

    def _window(self) -> deque[Entry]:
        return deque(maxlen=self.window)

    def _stalled(self, entry_hash: str, current_hash: str) -> bool:
        return entry_hash == current_hash

    def _tail(self, entries: Sequence[Entry], current_hash: str) -> list[Entry]:
        ordered = list(entries)
        return ordered[len(ordered) - _suffix_len([self._stalled(entry[3], current_hash) for entry in ordered]):]

    def _repeat_count(self, mine: Sequence[Entry], action_kind: str, payload_sha256: str) -> int:
        return _suffix_len([(entry[1], entry[2]) == (action_kind, payload_sha256) for entry in mine])

    def _refusal_count(self, mine: Sequence[Entry]) -> int:
        return _suffix_len([entry[4] is True for entry in mine])

    def _pingpong(self, tail: Sequence[Entry]) -> tuple[int, list[str]]:
        if len(tail) < 2 or tail[-2][0] == tail[-1][0]:
            return 1, []
        first, second, size = tail[-1][0], tail[-2][0], len(tail)
        return _suffix_len([tail[index][0] == (first if (size - index) % 2 == 1 else second) for index in range(size)]), sorted([first, second])

    def _kinds(self, repeat_count: int, pingpong_count: int, refusal_count: int) -> list[str]:
        hits = (refusal_count >= self.max_consecutive_refusals, pingpong_count >= self.pingpong_threshold, repeat_count >= self.repeat_threshold)
        return [kind for kind, hit in zip(LOOP_KINDS, hits, strict=True) if hit]

    def _assert_invariants(self) -> None:
        assert len(self._sessions) <= self.max_sessions
        for name, state in self._sessions.items():
            assert _is_name(name) and state.entries.maxlen == self.window and len(state.entries) <= self.window, "the window is bounded"
            assert 0 <= state.detections <= state.observed and len(state.entries) <= state.observed

    def check(self, session: Any, seat: Any, action_kind: Any, payload_sha256: Any, world_state_hash: Any, refused: Any = False) -> tuple[str, str, str, str, bool]:
        name, seat_name, kind = _name(session, "invalid_session"), _name(seat, "invalid_seat"), _name(action_kind, "invalid_action_kind")
        for bad, error in ((not is_sha256_hex(payload_sha256), "invalid_payload_sha256"), (not is_sha256_hex(world_state_hash), "invalid_world_state_hash"), (type(refused) is not bool, "invalid_refused")):
            if bad:
                raise Reject(400, error)
        if name not in self._sessions and len(self._sessions) >= self.max_sessions:
            raise Reject(429, "session_table_full", limit=self.max_sessions)
        return seat_name, kind, payload_sha256, world_state_hash, refused

    def observe(self, session: Any, seat: Any, action_kind: Any, payload_sha256: Any, world_state_hash: Any, refused: Any = False) -> View:
        entry, name = self.check(session, seat, action_kind, payload_sha256, world_state_hash, refused), str(session)
        state = self._sessions.get(name) or self._sessions.setdefault(name, _Session(self._window()))
        state.entries.append(entry)
        tail = self._tail(state.entries, entry[3])
        mine = [item for item in tail if item[0] == entry[0]]
        repeat_count, refusal_count = self._repeat_count(mine, entry[1], entry[2]), self._refusal_count(mine)
        pingpong_count, pingpong_seats = self._pingpong(tail)
        kinds = self._kinds(repeat_count, pingpong_count, refusal_count)
        verdict = "escalate" if "refusal_escalation" in kinds else "loop_detected" if kinds else "ok"
        state.observed += 1
        state.detections += verdict != "ok"
        self._assert_invariants()
        return {"verdict": verdict, "kinds": kinds, "session": name, "seat": entry[0], "repeat_count": repeat_count, "pingpong_count": pingpong_count, "pingpong_seats": pingpong_seats,
                "refusal_count": refusal_count, "stalled_turns": len(tail), "world_state_hash": entry[3]}

    def snapshot(self) -> View:
        sessions = {name: {"observed": state.observed, "detections": state.detections, "entries": [list(entry) for entry in state.entries]} for name, state in sorted(self._sessions.items())}
        return {"window": self.window, "repeat_threshold": self.repeat_threshold, "pingpong_threshold": self.pingpong_threshold, "max_consecutive_refusals": self.max_consecutive_refusals, "max_sessions": self.max_sessions, "sessions": sessions}

    def digest(self) -> str:
        return snapshot_digest(self.snapshot())


class LeaseLedger(_Clocked):
    def __init__(self, seats: Sequence[str], *, max_tasks: int = 256, ttl_default_sec: float = 60.0, ttl_max_sec: float = 3600.0) -> None:
        self.seats = _roster(seats)
        self.max_tasks = _count(max_tasks, 1, MAX_TASKS, "invalid_max_tasks")
        self.ttl_max_sec = _number(ttl_max_sec, 0, MAX_TTL_SEC, "invalid_ttl", open_lo=True)
        self.ttl_default_sec = _number(ttl_default_sec, 0, self.ttl_max_sec, "invalid_ttl", open_lo=True)
        self.now, self.next_lease_id, self._ticked = 0.0, 1, False
        self.metrics: dict[str, int] = dict.fromkeys(LEDGER_METRICS, 0)
        self._leases, self._tombstones, self._high = dict[str, View](), dict[str, View](), dict[str, int]()
        self._assert_invariants()

    def _is_done(self, task_id: str) -> bool:
        return task_id in self._tombstones

    def _live(self, expires_at: float, now: float) -> bool:
        return now < expires_at

    def _fenced(self, lease_id: int, given: int) -> bool:
        return lease_id == given

    def _advances(self, progress_seq: int, seq: int | None) -> bool:
        return seq is not None and seq > progress_seq

    def _assert_invariants(self) -> None:
        assert len(self._high) <= self.max_tasks, "known tasks are bounded"
        assert not set(self._leases) & set(self._tombstones), "a task never has both a lease and a tombstone"
        assert set(self._leases) | set(self._tombstones) <= set(self._high)
        ids = [lease["lease_id"] for lease in self._leases.values()]
        assert len(set(ids)) == len(ids) and all(1 <= lid < self.next_lease_id for lid in ids), "lease ids are unique and issued"
        for task_id, lease in self._leases.items():
            assert lease["task_id"] == task_id and lease["holder"] in self.seats and 0 <= lease["progress_seq"] <= self._high[task_id] and lease["renewals"] >= 0
            assert lease["acquired_at"] <= lease["renewed_at"] <= self.now and lease["renewed_at"] <= lease["expires_at"]
        for task_id, tomb in self._tombstones.items():
            assert tomb["task_id"] == task_id and tomb["done_by"] in self.seats and tomb["done_seq"] <= self._high[task_id] and 1 <= tomb["lease_id"] < self.next_lease_id

    def _target(self, seat_raw: Any, task_raw: Any, lease_raw: Any) -> tuple[str, str, int]:
        seat, task_id = _seat(seat_raw, self.seats), _name(task_raw, "invalid_task_id")
        return seat, task_id, _count(lease_raw, 1, MAX_SEQ, "invalid_lease_id")

    def _refuse_done(self, task_id: str) -> None:
        if self._is_done(task_id):
            tomb = self._tombstones[task_id]
            self.metrics["already_done"] += 1
            raise Reject(409, "already_done", task_id=task_id, done_by=tomb["done_by"], done_seq=tomb["done_seq"], done_at=tomb["done_at"])

    def _held(self, seat: str, task_id: str, lease_id: int, *, live: bool) -> View:
        self._refuse_done(task_id)
        lease = self._leases.get(task_id)
        if lease is None:
            raise Reject(404, "unknown_lease", task_id=task_id)
        if lease["holder"] != seat:
            raise Reject(403, "not_lease_holder", task_id=task_id)
        if not self._fenced(lease["lease_id"], lease_id):
            raise Reject(409, "stale_lease", task_id=task_id)
        if live and not self._live(lease["expires_at"], self.now):
            raise Reject(409, "lease_expired", task_id=task_id, expires_at=lease["expires_at"])
        return lease

    def acquire(self, seat: Any, task_id: Any, ttl_sec: Any, world_state_seq: Any, now: Any) -> View:
        with self._metered():
            name, task = _seat(seat, self.seats), _name(task_id, "invalid_task_id")
            ttl = self.ttl_default_sec if ttl_sec is None else _number(ttl_sec, 0, self.ttl_max_sec, "invalid_ttl", open_lo=True)
            seq = _count(world_state_seq, 0, MAX_SEQ, "invalid_world_state_seq")
            at = self._clock(now)
            self._refuse_done(task)
            previous, high = self._leases.get(task), self._high.get(task)
            if previous is not None and self._live(previous["expires_at"], at):
                raise Reject(409, "lease_held", task_id=task, holder=previous["holder"], expires_at=previous["expires_at"])
            if high is not None and seq < high:
                raise Reject(409, "stale_world_state_seq", high_seq=high)
            if high is None and len(self._high) >= self.max_tasks:
                raise Reject(429, "task_table_full", limit=self.max_tasks)
            lease = {"task_id": task, "holder": name, "lease_id": self.next_lease_id, "ttl_sec": ttl, "acquired_at": at, "renewed_at": at, "expires_at": round(at + ttl, 6), "progress_seq": seq, "renewals": 0}
            self.next_lease_id += 1
            self._leases[task], self._high[task] = lease, seq
            self.metrics["acquired"] += 1
            self.metrics["takeovers"] += previous is not None
            return {"lease": dict(lease), "takeover": previous is not None, "previous_holder": None if previous is None else previous["holder"]}

    def renew(self, seat: Any, task_id: Any, lease_id: Any, world_state_seq: Any, now: Any) -> View:
        with self._metered():
            name, task, given = self._target(seat, task_id, lease_id)
            seq = None if world_state_seq is None else _count(world_state_seq, 0, MAX_SEQ, "invalid_world_state_seq")
            at = self._clock(now)
            lease = self._held(name, task, given, live=True)
            if not self._advances(lease["progress_seq"], seq):
                self.metrics["no_progress"] += 1
                raise Reject(409, "no_progress_renewal", task_id=task, progress_seq=lease["progress_seq"])
            assert seq is not None
            lease["progress_seq"] = self._high[task] = seq
            lease["renewed_at"], lease["expires_at"], lease["renewals"] = at, round(at + lease["ttl_sec"], 6), lease["renewals"] + 1
            self.metrics["renewed"] += 1
            return {"lease": dict(lease)}

    def complete(self, seat: Any, task_id: Any, lease_id: Any, world_state_seq: Any, now: Any) -> View:
        with self._metered():
            name, task, given = self._target(seat, task_id, lease_id)
            seq = _count(world_state_seq, 0, MAX_SEQ, "invalid_world_state_seq")
            at = self._clock(now)
            lease = self._held(name, task, given, live=True)
            if seq < lease["progress_seq"]:
                raise Reject(409, "stale_world_state_seq", high_seq=self._high[task])
            tomb = {"task_id": task, "done_by": name, "lease_id": lease["lease_id"], "done_at": at, "done_seq": seq}
            del self._leases[task]
            self._tombstones[task], self._high[task] = tomb, seq
            self.metrics["completed"] += 1
            return {"tombstone": dict(tomb)}

    def release(self, seat: Any, task_id: Any, lease_id: Any, now: Any) -> View:
        with self._metered():
            name, task, given = self._target(seat, task_id, lease_id)
            self._clock(now)
            lease = self._held(name, task, given, live=False)
            del self._leases[task]
            self.metrics["released"] += 1
            return {"released": dict(lease)}

    def snapshot(self) -> View:
        leases = [{**self._leases[task], "live": self._live(self._leases[task]["expires_at"], self.now)} for task in sorted(self._leases)]
        return {"now": self.now, "next_lease_id": self.next_lease_id, "max_tasks": self.max_tasks, "ttl_default_sec": self.ttl_default_sec, "ttl_max_sec": self.ttl_max_sec, "seats": list(self.seats), "leases": leases,
                "tombstones": [dict(self._tombstones[task]) for task in sorted(self._tombstones)], "high_seq": {task: self._high[task] for task in sorted(self._high)}, "metrics": {name: self.metrics[name] for name in LEDGER_METRICS}}

    def digest(self) -> str:
        return snapshot_digest(self.snapshot())


class PoolLockKit:
    def __init__(self, scheduler: PermitScheduler, breaker: LivelockBreaker, ledger: LeaseLedger) -> None:
        self.scheduler, self.breaker, self.ledger = scheduler, breaker, ledger
        self._assert_invariants()

    def _assert_invariants(self) -> None:
        assert isinstance(self.scheduler, PermitScheduler) and isinstance(self.breaker, LivelockBreaker) and isinstance(self.ledger, LeaseLedger)
        self.scheduler._assert_invariants()
        self.breaker._assert_invariants()
        self.ledger._assert_invariants()

    def guarded(self, session: Any, seat: Any, action_kind: Any, payload_sha256: Any, world_state_hash: Any, action: Callable[[], View]) -> View:
        entry = self.breaker.check(session, seat, action_kind, payload_sha256, world_state_hash, False)
        try:
            result, status, error = action(), 200, None
        except Reject as exc:
            result, status, error = None, exc.status, dict(exc.body)
        verdict = self.breaker.observe(session, entry[0], entry[1], entry[2], entry[3], error is not None)
        self._assert_invariants()
        return {"ok": error is None, "status": status, "result": result, "error": error, "verdict": verdict}

    def snapshot(self) -> View:
        return {"scheduler": self.scheduler.snapshot(), "breaker": self.breaker.snapshot(), "ledger": self.ledger.snapshot()}

    def digest(self) -> str:
        return snapshot_digest(self.snapshot())

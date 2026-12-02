from __future__ import annotations

import re
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from .codec import GENESIS_HASH, Reject, canonical_json, sha256_hex

MAX_SEATS, MAX_RESOURCES, MAX_LEDGER, MAX_DIGEST_HISTORY, MAX_IDLE_RENEWALS = 64, 1024, 4096, 16, 1024
MAX_TICK, MAX_TTL_TICKS, MAX_TOKEN, MAX_EPOCH = 2**53, 1_000_000, 2**53, 2**53
SEAT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
RESOURCE_RE = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
DIGEST_RE = re.compile(r"[A-Za-z0-9._:+/=-]{1,128}")
END_CAUSES = ("released", "expired", "epoch_bump", "partition_heal")
LEASE_STATES = ("active", *END_CAUSES)
LEDGER_KINDS = ("acquire", "renew", "release", "reclaim", "write_accept", "write_reject", "epoch_bump")
COUNT_KEYS = ("calls", "invalid", "refused", "stalled", "sweeps", "adopted_tokens", "adopted_epochs")
FENCE_STATUS = {"unknown_lease": 404, "stale_fencing_token": 409, "stale_epoch": 409, "seat_mismatch": 403, "lease_expired": 409}
View = dict[str, Any]


@dataclass(frozen=True)
class Lease:
    resource_id: str
    seat_id: str
    fencing_token: int
    epoch: int
    acquired_tick: int
    expires_tick: int
    digests: tuple[str, ...]
    renewals: int = 0
    idle_renewals: int = 0
    state: str = "active"

    def view(self) -> View:
        return {
            "resource_id": self.resource_id, "seat_id": self.seat_id, "fencing_token": self.fencing_token, "epoch": self.epoch, "acquired_tick": self.acquired_tick,
            "expires_tick": self.expires_tick, "progress_digest": self.digests[-1], "renewals": self.renewals, "idle_renewals": self.idle_renewals, "state": self.state,
        }


@dataclass
class ResourceState:
    resource_id: str
    high_water_token: int = 0
    lease: Lease | None = None

    @property
    def active(self) -> Lease | None:
        return self.lease if self.lease is not None and self.lease.state == "active" else None

    def view(self) -> View:
        return {"resource_id": self.resource_id, "high_water_token": self.high_water_token, "lease": None if self.lease is None else self.lease.view()}


def _config_int(raw: Any, lo: int, hi: int, name: str) -> int:
    if type(raw) is not int or not lo <= raw <= hi:
        raise ValueError(f"{name} must be an int in [{lo}, {hi}]")
    return raw


def _roster(seats: Any) -> tuple[str, ...]:
    if isinstance(seats, (str, bytes)) or not isinstance(seats, Sequence) or not 0 < len(seats) <= MAX_SEATS:
        raise ValueError(f"seats must be a sequence of 1 to {MAX_SEATS} seat ids")
    if not all(type(seat) is str and SEAT_RE.fullmatch(seat) for seat in seats) or len(set(seats)) != len(seats):
        raise ValueError("seat ids must be unique and match [A-Za-z0-9._-]{1,64}")
    return tuple(sorted(seats))


def _text(pattern: re.Pattern[str], error: str, raw: Any) -> str:
    if type(raw) is not str or pattern.fullmatch(raw) is None:
        raise Reject(400, error)
    return raw


def _number(lo: int, hi: int, error: str, raw: Any) -> int:
    if type(raw) is not int or not lo <= raw <= hi:
        raise Reject(400, error)
    return raw


def _remote_marks(raw: Any) -> tuple[int, dict[str, int]]:
    if type(raw) is not dict:
        raise Reject(400, "invalid_remote_snapshot", reason="not_an_object")
    epoch, rows = raw.get("coordinator_epoch"), raw.get("resources")
    if type(epoch) is not int or not 1 <= epoch < MAX_EPOCH:
        raise Reject(400, "invalid_remote_snapshot", reason="coordinator_epoch")
    if type(rows) is not list or len(rows) > MAX_RESOURCES:
        raise Reject(400, "invalid_remote_snapshot", reason="resources", limit=MAX_RESOURCES)
    marks: dict[str, int] = {}
    for row in rows:
        resource_id, high = (row.get("resource_id"), row.get("high_water_token")) if type(row) is dict else (None, None)
        known = type(resource_id) is str and RESOURCE_RE.fullmatch(resource_id) is not None and resource_id not in marks
        if not known or type(high) is not int or not 0 <= high < MAX_TOKEN:
            raise Reject(400, "invalid_remote_snapshot", reason="resource_row", index=len(marks))
        marks[resource_id] = high
    return epoch, marks


PARSERS: dict[str, Callable[[Any], Any]] = {
    "resource_id": partial(_text, RESOURCE_RE, "invalid_resource_id"), "seat_id": partial(_text, SEAT_RE, "invalid_seat_id"),
    "progress_digest": partial(_text, DIGEST_RE, "invalid_progress_digest"), "ttl_ticks": partial(_number, 1, MAX_TTL_TICKS, "invalid_ttl"),
    "fencing_token": partial(_number, 1, MAX_TOKEN, "invalid_fencing_token"), "epoch": partial(_number, 1, MAX_EPOCH, "invalid_epoch"), "remote": _remote_marks,
}


class FencingLeaseTable:
    def __init__(self, seats: Sequence[str], *, max_idle_renewals: int = 2, max_ttl_ticks: int = MAX_TTL_TICKS, max_resources: int = MAX_RESOURCES, ledger_limit: int = MAX_LEDGER) -> None:
        self.seats = _roster(seats)
        self.max_idle_renewals = _config_int(max_idle_renewals, 0, MAX_IDLE_RENEWALS, "max_idle_renewals")
        self.max_ttl_ticks = _config_int(max_ttl_ticks, 1, MAX_TTL_TICKS, "max_ttl_ticks")
        self.max_resources = _config_int(max_resources, 1, MAX_RESOURCES, "max_resources")
        self.ledger_limit = _config_int(ledger_limit, 1, MAX_LEDGER, "ledger_limit")
        self._epoch, self._tick, self._seq, self._head = 1, 0, 0, GENESIS_HASH
        self._resources: dict[str, ResourceState] = {}
        self._ledger: deque[View] = deque(maxlen=self.ledger_limit)
        self._counts: Counter[str] = Counter()
        self._skew: dict[str, tuple[int, int]] = dict.fromkeys(self.seats, (0, 0))

    @property
    def coordinator_epoch(self) -> int:
        return self._epoch

    def _assert_invariants(self) -> None:
        counts, active, marks = self._counts, 0, 0
        assert len(self._resources) <= self.max_resources and len(self._ledger) <= self.ledger_limit and len(self._skew) == len(self.seats)
        assert 1 <= self._epoch <= MAX_EPOCH and 0 <= self._tick <= MAX_TICK
        for resource_id, state in self._resources.items():
            lease, marks = state.lease, marks + state.high_water_token
            assert state.resource_id == resource_id and 0 <= state.high_water_token <= MAX_TOKEN
            if lease is None:
                continue
            live = lease.state == "active"
            active += live
            assert lease.resource_id == resource_id and lease.seat_id in self.seats and lease.state in LEASE_STATES
            assert lease.fencing_token == state.high_water_token, "the recorded lease always owns the high-water token"
            assert 1 <= lease.epoch <= self._epoch and lease.acquired_tick < lease.expires_tick and 1 <= len(lease.digests) <= MAX_DIGEST_HISTORY
            assert 0 <= lease.idle_renewals <= min(lease.renewals, self.max_idle_renewals), "idle renewals never pass the limit"
            assert not live or (lease.epoch == self._epoch and self._tick < lease.expires_tick), "an active lease is current-epoch and unexpired"
        kinds = sum(counts[kind] for kind in LEDGER_KINDS)
        assert marks == counts["acquire"] + counts["adopted_tokens"], "every token is issued once or adopted from a healed peer"
        assert counts["acquire"] == counts["release"] + counts["reclaim"] + active, "every lease ends exactly once"
        assert self._epoch == 1 + counts["epoch_bump"] + counts["adopted_epochs"] and self._seq == kinds >= len(self._ledger)
        assert counts["calls"] == counts["invalid"] + counts["refused"] + counts["sweeps"] + kinds - counts["reclaim"], "every call has exactly one outcome"

    def _record(self, kind: str, **fields: Any) -> None:
        assert kind in LEDGER_KINDS
        self._seq += 1
        entry: View = {"seq": self._seq, "kind": kind, "tick": self._tick, "epoch": self._epoch, **fields}
        self._head = sha256_hex((self._head + canonical_json(entry)).encode("utf-8"))
        self._ledger.append(entry)
        self._counts[kind] += 1

    def _refuse(self, status: int, error: str, **extra: Any) -> Reject:
        self._counts["refused"] += 1
        self._assert_invariants()
        return Reject(status, error, **extra)

    def _is_expired(self, lease: Lease, now: int) -> bool:
        return now >= lease.expires_tick

    def _is_progress(self, lease: Lease, digest: str) -> bool:
        return digest not in lease.digests

    def _next_token(self, state: ResourceState) -> int:
        token = state.high_water_token + 1
        assert state.high_water_token < token <= MAX_TOKEN, "a fencing token never repeats or resets"
        return token

    def _fence(self, state: ResourceState | None, seat: str, token: int, epoch: int) -> str | None:
        if state is None or token > state.high_water_token or epoch > self._epoch:
            return "unknown_lease"
        if token < state.high_water_token:
            return "stale_fencing_token"
        lease = state.lease
        if epoch < self._epoch or (lease is not None and lease.epoch < self._epoch):
            return "stale_epoch"
        if lease is None:
            return "unknown_lease"
        if lease.seat_id != seat:
            return "seat_mismatch"
        if lease.state == "active":
            return None
        return "unknown_lease" if lease.state == "released" else "lease_expired"

    def _end(self, state: ResourceState, cause: str) -> View:
        lease = state.active
        assert lease is not None and cause in END_CAUSES
        state.lease = ended = replace(lease, state=cause)
        kind = "release" if cause == "released" else "reclaim"
        self._record(kind, resource_id=lease.resource_id, seat_id=lease.seat_id, fencing_token=lease.fencing_token, lease_epoch=lease.epoch, cause=cause)
        return ended.view()

    def _sweep(self, now: int) -> list[View]:
        due = [state for state in self._resources.values() if state.active is not None and self._is_expired(state.active, now)]
        return [self._end(state, "expired") for state in due]

    def _enter(self, now_tick: Any, seat_clock_tick: Any = None, **raw: Any) -> View:
        self._counts["calls"] += 1
        try:
            args: View = {name: PARSERS[name](value) for name, value in raw.items()}
            seat = args.get("seat_id")
            if seat is not None and seat not in self.seats:
                raise Reject(404, "unknown_seat")
            now = _number(0, MAX_TICK, "invalid_tick", now_tick)
            clock = None if seat_clock_tick is None else _number(0, MAX_TICK, "invalid_seat_clock_tick", seat_clock_tick)
            if now < self._tick:
                raise Reject(409, "tick_regressed", tick=self._tick)
        except Reject:
            self._counts["invalid"] += 1
            raise
        self._tick = now
        if seat is not None and clock is not None:
            self._skew[seat] = (clock - now, max(abs(clock - now), self._skew[seat][1]))
        args["now"], args["reclaimed"] = now, self._sweep(now)
        return args

    def _held(self, args: View) -> tuple[ResourceState, Lease]:
        resource_id, token = args["resource_id"], args["fencing_token"]
        state = self._resources.get(resource_id)
        reason = self._fence(state, args["seat_id"], token, self._epoch)
        if reason is not None:
            high = 0 if state is None else state.high_water_token
            raise self._refuse(FENCE_STATUS[reason], reason, resource_id=resource_id, fencing_token=token, high_water_token=high, coordinator_epoch=self._epoch)
        assert state is not None and state.lease is not None
        return state, state.lease

    def acquire(self, resource_id: Any, seat_id: Any, ttl_ticks: Any, now_tick: Any, progress_digest: Any, seat_clock_tick: Any = None) -> View:
        args = self._enter(now_tick, seat_clock_tick, resource_id=resource_id, seat_id=seat_id, ttl_ticks=ttl_ticks, progress_digest=progress_digest)
        name, now = args["resource_id"], args["now"]
        state = self._resources.get(name)
        held = None if state is None else state.active
        if held is not None:
            raise self._refuse(409, "lease_held", resource_id=name, holder=held.seat_id, expires_tick=held.expires_tick, retry_after_ticks=held.expires_tick - now)
        if state is None and len(self._resources) >= self.max_resources:
            raise self._refuse(429, "resource_table_full", limit=self.max_resources)
        if state is not None and state.high_water_token >= MAX_TOKEN:
            raise self._refuse(409, "token_space_exhausted", resource_id=name)
        if state is None:
            state = self._resources[name] = ResourceState(name)
        token = self._next_token(state)
        lease = Lease(name, args["seat_id"], token, self._epoch, now, now + min(args["ttl_ticks"], self.max_ttl_ticks), (args["progress_digest"],))
        state.high_water_token, state.lease = token, lease
        self._record("acquire", resource_id=name, seat_id=lease.seat_id, fencing_token=token, lease_epoch=lease.epoch, expires_tick=lease.expires_tick)
        self._assert_invariants()
        return {"lease": lease.view(), "reclaimed": args["reclaimed"]}

    def renew(self, resource_id: Any, seat_id: Any, fencing_token: Any, ttl_ticks: Any, now_tick: Any, progress_digest: Any, seat_clock_tick: Any = None) -> View:
        args = self._enter(now_tick, seat_clock_tick, resource_id=resource_id, seat_id=seat_id, fencing_token=fencing_token, ttl_ticks=ttl_ticks, progress_digest=progress_digest)
        state, lease = self._held(args)
        digest = args["progress_digest"]
        progress = self._is_progress(lease, digest)
        idle = 0 if progress else lease.idle_renewals + 1
        if idle > self.max_idle_renewals:
            self._counts["stalled"] += 1
            raise self._refuse(409, "stalled_renewal_refused", resource_id=lease.resource_id, idle_renewals=lease.idle_renewals, max_idle_renewals=self.max_idle_renewals, expires_tick=lease.expires_tick)
        expires = max(lease.expires_tick, args["now"] + min(args["ttl_ticks"], self.max_ttl_ticks))
        digests = (*lease.digests, digest)[-MAX_DIGEST_HISTORY:] if progress else lease.digests
        state.lease = renewed = replace(lease, expires_tick=expires, digests=digests, renewals=lease.renewals + 1, idle_renewals=idle)
        self._record("renew", resource_id=lease.resource_id, seat_id=lease.seat_id, fencing_token=lease.fencing_token, progress=progress, idle_renewals=idle, expires_tick=expires)
        self._assert_invariants()
        return {"lease": renewed.view(), "progress": progress, "reclaimed": args["reclaimed"]}

    def release(self, resource_id: Any, seat_id: Any, fencing_token: Any, now_tick: Any, seat_clock_tick: Any = None) -> View:
        args = self._enter(now_tick, seat_clock_tick, resource_id=resource_id, seat_id=seat_id, fencing_token=fencing_token)
        ended = self._end(self._held(args)[0], "released")
        self._assert_invariants()
        return {"lease": ended, "reclaimed": args["reclaimed"]}

    def verify_write(self, resource_id: Any, seat_id: Any, fencing_token: Any, epoch: Any, now_tick: Any, seat_clock_tick: Any = None) -> View:
        args = self._enter(now_tick, seat_clock_tick, resource_id=resource_id, seat_id=seat_id, fencing_token=fencing_token, epoch=epoch)
        state = self._resources.get(args["resource_id"])
        reason = self._fence(state, args["seat_id"], args["fencing_token"], args["epoch"])
        proof: View = {
            "resource_id": args["resource_id"], "seat_id": args["seat_id"], "fencing_token": args["fencing_token"], "lease_epoch": args["epoch"],
            "high_water_token": 0 if state is None else state.high_water_token, "coordinator_epoch": self._epoch,
        }
        self._record("write_accept" if reason is None else "write_reject", reason=reason, **proof)
        self._assert_invariants()
        if reason is not None:
            raise Reject(FENCE_STATUS[reason], reason, **proof)
        return {"accepted": True, **proof, "reclaimed": args["reclaimed"]}

    def reclaim_expired(self, now_tick: Any) -> list[View]:
        args = self._enter(now_tick)
        self._counts["sweeps"] += 1
        self._assert_invariants()
        return args["reclaimed"]

    def _bump(self, to_epoch: int, cause: str, marks: Mapping[str, int], reclaimed: list[View]) -> View:
        before = self._epoch
        if before >= MAX_EPOCH:
            raise self._refuse(409, "epoch_space_exhausted", coordinator_epoch=before)
        assert before < to_epoch <= MAX_EPOCH and len(marks) <= MAX_RESOURCES
        fenced = [self._end(state, cause) for state in self._resources.values() if state.active is not None]
        adopted = 0
        for resource_id in sorted(marks):
            state = self._resources.setdefault(resource_id, ResourceState(resource_id))
            if marks[resource_id] > state.high_water_token:
                adopted += marks[resource_id] - state.high_water_token
                state.high_water_token, state.lease = marks[resource_id], None
        self._epoch = to_epoch
        self._counts["adopted_tokens"] += adopted
        self._counts["adopted_epochs"] += to_epoch - before - 1
        self._record("epoch_bump", from_epoch=before, to_epoch=to_epoch, cause=cause, fenced=len(fenced), adopted_tokens=adopted)
        self._assert_invariants()
        return {"coordinator_epoch": to_epoch, "previous_epoch": before, "fenced": fenced, "adopted_tokens": adopted, "reclaimed": reclaimed}

    def advance_epoch(self, expected_epoch: Any, now_tick: Any) -> View:
        args = self._enter(now_tick, epoch=expected_epoch)
        if args["epoch"] != self._epoch:
            raise self._refuse(409, "stale_epoch" if args["epoch"] < self._epoch else "unknown_epoch", coordinator_epoch=self._epoch)
        return self._bump(self._epoch + 1, "epoch_bump", {}, args["reclaimed"])

    def partition_heal(self, remote: Any, now_tick: Any) -> View:
        args = self._enter(now_tick, remote=remote)
        remote_epoch, marks = args["remote"]
        if len(self._resources) + sum(resource_id not in self._resources for resource_id in marks) > self.max_resources:
            raise self._refuse(429, "resource_table_full", limit=self.max_resources)
        return self._bump(max(self._epoch, remote_epoch) + 1, "partition_heal", marks, args["reclaimed"])

    def ledger(self) -> list[View]:
        return [dict(entry) for entry in self._ledger]

    def snapshot(self) -> View:
        metrics = {key: self._counts[key] for key in (*COUNT_KEYS, *LEDGER_KINDS)}
        metrics.update(active_leases=sum(state.active is not None for state in self._resources.values()), ledger_seq=self._seq, ledger_dropped=self._seq - len(self._ledger))
        return {
            "tick": self._tick, "coordinator_epoch": self._epoch, "resources": [self._resources[resource_id].view() for resource_id in sorted(self._resources)],
            "seats": {seat: {"skew_ticks": self._skew[seat][0], "max_abs_skew_ticks": self._skew[seat][1]} for seat in self.seats},
            "metrics": metrics, "ledger_head": self._head,
        }

    def digest(self) -> str:
        return sha256_hex(canonical_json(self.snapshot()).encode("utf-8"))

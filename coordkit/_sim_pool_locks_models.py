from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from . import pool_locks as pl
from ._sim_faults import SimRun
from .codec import Reject

Row = dict[str, Any]
Out = tuple[int, Any]
NAN, INF, MAX_SEQ, NAMES, POOLS, TASKS = float("nan"), float("inf"), 2**53, ("s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7"), ("Zq", "a.1", "a_2", "b-3", "m"), ("t0", "t1", "t2", "t3")
HEX, KINDS = tuple(hashlib.sha256(bytes([index])).hexdigest() for index in range(8)), ("refusal_escalation", "ping_pong", "repeat")
SCHED_METRICS = ("calls", "refused", "granted", "queued", "promoted", "timed_out", "cancelled_waits", "cancelled_grants", "released")
LEDGER_METRICS = ("calls", "refused", "acquired", "takeovers", "renewed", "no_progress", "completed", "released", "already_done")
WALK_VERBS, WALK_WEIGHTS, RIDS = ("acquire", "release", "cancel", "poll", "advance", "regress"), (10, 4, 2, 3, 1, 1), ("poll", "release", "cancel")
TIMEOUTS: tuple[Any, ...] = (None, None, 0, 0.0, 0.5, 1.0, 2.5, 4.0, 10.0, 60.0)
JUNK_NAMES: tuple[Any, ...] = ("", "a b", "x" * 65, "caf\u00e9", " s0", "s0\n", None, 7, b"s0", ["s0"])
JUNK_COUNTS: tuple[Any, ...] = (True, False, 1.0, "2", None, NAN, [2], -1)
JUNK_NUMS: tuple[Any, ...] = (NAN, INF, -INF, True, False, "1", None, b"1", [1.0], 10**70, -1)
JUNK_SHAS: tuple[Any, ...] = ("A" * 64, "a" * 63, "a" * 65, "g" * 64, None, b"a" * 64, 7, "")
BIG = {"window": 8, "repeat_threshold": 8, "pingpong_threshold": 8, "max_consecutive_refusals": 8, "max_sessions": 2}


@dataclass(frozen=True)
class Kit:
    scheduler: type[pl.PermitScheduler] = pl.PermitScheduler
    breaker: type[pl.LivelockBreaker] = pl.LivelockBreaker
    ledger: type[pl.LeaseLedger] = pl.LeaseLedger


Probe = Callable[[SimRun, random.Random, Kit], None]
Checker = Callable[["_Drive", str, str, tuple[Any, ...], Row, Out], None]
Case = tuple[str, Callable[[Kit], Any], Callable[[Any], Any], int, str | None]
REAL = Kit()


def _mutant(base: type, hook: str, body: Callable[..., Any]) -> Any:
    return type(f"Mutant{hook}", (base,), {hook: body, "_assert_invariants": lambda self: None})


def _copy(view: Row) -> Row:
    return {**view, "items": [list(pair) for pair in view["items"]]}


def _keys(view: Row) -> set[str]:
    return {pair[0] for pair in view["items"]}


def _bare(snap: Row) -> Row:
    return {key: value for key, value in snap.items() if key != "metrics"}


def _diff(got: Any, want: Any) -> str:
    if not (isinstance(got, dict) and isinstance(want, dict)):
        return f"got={got!r} want={want!r}"
    keys = [key for key in sorted({*got, *want}, key=str) if got.get(key) != want.get(key)]
    return f"keys={keys[:4]} got={[got.get(key) for key in keys[:2]]!r} want={[want.get(key) for key in keys[:2]]!r}"


class _SchedModel:
    def __init__(self, caps: dict[str, int], seats: Sequence[str], limit: int, default: float) -> None:
        self.caps, self.seats, self.limit, self.default, self.now, self.next_id = dict(caps), sorted(seats), limit, round(float(default), 6), 0.0, 1
        self.grants, self.queue, self.timeouts, self.m = dict[str, Row](), list[Row](), dict[str, Row](), Counter[str]()

    def free(self, key: str) -> int:
        return self.caps[key] - sum(count for view in self.grants.values() for pool, count in view["items"] if pool == key)

    def live(self, seat: str) -> Row | None:
        return self.grants.get(seat) or next((view for view in self.queue if view["seat"] == seat), None)

    def promote(self) -> list[Row]:
        blocked, out = set[str](), list[Row]()
        for view in list(self.queue):
            if _keys(view) & blocked or any(self.free(pool) < count for pool, count in view["items"]):
                blocked |= _keys(view)
                continue
            view.update(status="granted", granted_at=self.now)
            self.queue, self.grants[view["seat"]], self.m["promoted"] = [row for row in self.queue if row is not view], view, self.m["promoted"] + 1
            out.append(_copy(view))
        return out

    def dispatch(self, verb: str, args: tuple[Any, ...]) -> Out:
        items = sorted(tuple(pair) for pair in (args[1].items() if isinstance(args[1], dict) else args[1])) if verb == "acquire" else []
        over = [pool for pool, count in items if count > self.caps[pool]]
        if over:
            return 409, {"error": "exceeds_capacity", "pool_key": over[0], "capacity": self.caps[over[0]]}
        now = round(float(args[-1]), 6)
        if now < self.now:
            return 409, {"error": "clock_regressed", "now": self.now}
        self.now, gone, self.queue = now, [view for view in self.queue if view["deadline"] <= now], [view for view in self.queue if view["deadline"] > now]
        for view in gone:
            view["status"], self.timeouts[view["seat"]], self.m["timed_out"] = "timed_out", view, self.m["timed_out"] + 1
        timed_out, promoted = [_copy(view) for view in gone], self.promote()
        if verb == "advance":
            return 200, {"now": now, "timed_out": timed_out, "promoted": promoted}
        return self.acquire(args[0], items, args[2], timed_out, promoted) if verb == "acquire" else self.lookup(verb, args[0], args[1], timed_out, promoted)

    def acquire(self, seat: str, items: list[tuple[str, int]], timeout: Any, timed_out: list[Row], promoted: list[Row]) -> Out:
        live = self.live(seat)
        if live is not None:
            return 409, {"error": "seat_busy", "reservation_id": live["reservation_id"], "status": live["status"]}
        keys, trace, wait = [pool for pool, _ in items], list[list[Any]](), self.default if timeout is None else round(float(timeout), 6)
        if not any(set(keys) & _keys(view) for view in self.queue):
            short = next((index for index, (pool, count) in enumerate(items) if self.free(pool) < count), len(items))
            trace = [["take", pool, count] for pool, count in items[:short]]
            trace += [["short", *items[short]], *(["undo", pool, count] for pool, count in reversed(items[:short]))] if short < len(items) else []
        granted = bool(trace) and trace[-1][0] == "take"
        if not granted and wait == 0:
            return 408, {"error": "pool_wait_timeout", "waited_sec": 0.0, "pools": keys}
        if not granted and len(self.queue) >= self.limit:
            return 429, {"error": "wait_queue_full", "limit": self.limit}
        view = {"reservation_id": self.next_id, "seat": seat, "items": [list(pair) for pair in items], "status": "granted" if granted else "queued", "requested_at": self.now, "deadline": round(self.now + wait, 6), "granted_at": self.now if granted else None}
        self.next_id, self.m[view["status"]] = self.next_id + 1, self.m[view["status"]] + 1
        self.grants, self.queue = ({**self.grants, seat: view}, self.queue) if granted else (self.grants, [*self.queue, view])
        return 200, {"status": view["status"], "reservation": _copy(view), "trace": trace, "timed_out": timed_out, "promoted": promoted}

    def lookup(self, verb: str, seat: str, rid: int, timed_out: list[Row], promoted: list[Row]) -> Out:
        live, last = self.live(seat), self.timeouts.get(seat)
        if (live is None or live["reservation_id"] != rid) and last is not None and last["reservation_id"] == rid:
            return 408, {"error": "pool_wait_timeout", "reservation_id": rid, "waited_sec": round(last["deadline"] - last["requested_at"], 6), "pools": [pool for pool, _ in last["items"]]}
        if live is None or live["reservation_id"] != rid:
            return (409, {"error": "stale_reservation", "reservation_id": rid}) if rid < self.next_id else (404, {"error": "unknown_reservation", "reservation_id": rid})
        if verb == "poll" or (verb == "release" and live["status"] == "queued"):
            return (200, {"status": live["status"], "reservation": _copy(live), "timed_out": timed_out, "promoted": promoted}) if verb == "poll" else (409, {"error": "not_granted", "reservation_id": rid})
        queued = live["status"] == "queued"
        metric = "released" if verb == "release" else "cancelled_waits" if queued else "cancelled_grants"
        self.queue, self.grants = [view for view in self.queue if view is not live], {key: view for key, view in self.grants.items() if view is not live}
        live["status"], self.m[metric] = "released" if verb == "release" else "cancelled", self.m[metric] + 1
        trace = [] if queued else [["undo", pool, count] for pool, count in reversed(live["items"])]
        return 200, {"status": live["status"], "reservation": _copy(live), "trace": trace, "timed_out": timed_out, "promoted": promoted + self.promote()}

    def snapshot(self) -> Row:
        pools = [{"pool_key": key, "capacity": cap, "used": cap - self.free(key), "free": self.free(key), "holders": {view["seat"]: count for view in self.grants.values() for pool, count in view["items"] if pool == key}} for key, cap in sorted(self.caps.items())]
        grants = sorted(self.grants.values(), key=lambda view: view["reservation_id"])
        return {"now": self.now, "next_reservation_id": self.next_id, "max_waiters": self.limit, "default_wait_timeout_sec": self.default, "seats": self.seats, "pools": pools, "grants": grants, "queue": self.queue, "timeouts": self.timeouts, "metrics": {name: self.m[name] for name in SCHED_METRICS}}


def _breaker_reply(entries: list[list[Any]], cfg: dict[str, int]) -> Row:
    entry, tail = entries[-1], list[list[Any]]()
    for row in reversed(entries):
        if row[3] != entry[3]:
            break
        tail.insert(0, row)
    mine, x = [row for row in tail if row[0] == entry[0]], tail[-1][0]
    repeat = max(k for k in range(1, len(mine) + 1) if all(row[1:3] == entry[1:3] for row in mine[-k:]))
    refusal = max((k for k in range(1, len(mine) + 1) if all(row[4] is True for row in mine[-k:])), default=0)
    y = tail[-2][0] if len(tail) >= 2 and tail[-2][0] != x else None
    ping = 1 if y is None else max(k for k in range(2, len(tail) + 1) if all(tail[-j][0] == (x if j % 2 else y) for j in range(1, k + 1)))
    kinds = [kind for kind, hit in zip(KINDS, (refusal >= cfg["max_consecutive_refusals"], ping >= cfg["pingpong_threshold"], repeat >= cfg["repeat_threshold"]), strict=True) if hit]
    verdict = "escalate" if KINDS[0] in kinds else "loop_detected" if kinds else "ok"
    return {"verdict": verdict, "kinds": kinds, "seat": entry[0], "repeat_count": repeat, "pingpong_count": ping, "pingpong_seats": [] if y is None else sorted([x, y]), "refusal_count": refusal, "stalled_turns": len(tail), "world_state_hash": entry[3]}


class _BreakerModel:
    def __init__(self, cfg: dict[str, int]) -> None:
        self.cfg, self.sessions, self.m = cfg, dict[str, Row](), Counter[str]()

    def dispatch(self, verb: str, args: tuple[Any, ...]) -> Out:
        session, entry = args[0], list(args[1:])
        if session not in self.sessions and len(self.sessions) >= self.cfg["max_sessions"]:
            return 429, {"error": "session_table_full", "limit": self.cfg["max_sessions"]}
        row = self.sessions.setdefault(session, {"observed": 0, "detections": 0, "entries": []})
        row["entries"] = [*row["entries"], entry][-self.cfg["window"]:]
        reply = {**_breaker_reply(row["entries"], self.cfg), "session": session}
        row["observed"], row["detections"] = row["observed"] + 1, row["detections"] + int(reply["verdict"] != "ok")
        return 200, reply

    def snapshot(self) -> Row:
        return {**self.cfg, "sessions": self.sessions}


class _LedgerModel:
    def __init__(self, seats: Sequence[str], max_tasks: int, default: float, ttl_max: float) -> None:
        self.seats, self.max_tasks, self.default, self.ttl_max, self.now, self.next_id = sorted(seats), max_tasks, default, ttl_max, 0.0, 1
        self.leases, self.tombs, self.high, self.m = dict[str, Row](), dict[str, Row](), dict[str, int](), Counter[str]()

    def dispatch(self, verb: str, args: tuple[Any, ...]) -> Out:
        seat, task, now = args[0], args[1], round(float(args[-1]), 6)
        if now < self.now:
            return 409, {"error": "clock_regressed", "now": self.now}
        self.now, lease, tomb = now, self.leases.get(task), self.tombs.get(task)
        if tomb is not None:
            self.m["already_done"] += 1
            return 409, {"error": "already_done", "task_id": task, "done_by": tomb["done_by"], "done_seq": tomb["done_seq"], "done_at": tomb["done_at"]}
        if verb == "acquire":
            return self.acquire(seat, task, args[2], args[3], lease)
        problem = (404, "unknown_lease") if lease is None else (403, "not_lease_holder") if lease["holder"] != seat else (409, "stale_lease") if lease["lease_id"] != args[2] else None
        if problem is not None or lease is None:
            return (problem or (0, ""))[0], {"error": (problem or (0, ""))[1], "task_id": task}
        if verb == "release":
            self.leases, self.m["released"] = {key: view for key, view in self.leases.items() if key != task}, self.m["released"] + 1
            return 200, {"released": dict(lease)}
        if now >= lease["expires_at"]:
            return 409, {"error": "lease_expired", "task_id": task, "expires_at": lease["expires_at"]}
        return self.finish(verb, seat, task, args[3], lease)

    def acquire(self, seat: str, task: str, ttl: Any, seq: int, lease: Row | None) -> Out:
        if lease is not None and self.now < lease["expires_at"]:
            return 409, {"error": "lease_held", "task_id": task, "holder": lease["holder"], "expires_at": lease["expires_at"]}
        if task in self.high and seq < self.high[task]:
            return 409, {"error": "stale_world_state_seq", "high_seq": self.high[task]}
        if task not in self.high and len(self.high) >= self.max_tasks:
            return 429, {"error": "task_table_full", "limit": self.max_tasks}
        span = self.default if ttl is None else round(float(ttl), 6)
        view = {"task_id": task, "holder": seat, "lease_id": self.next_id, "ttl_sec": span, "acquired_at": self.now, "renewed_at": self.now, "expires_at": round(self.now + span, 6), "progress_seq": seq, "renewals": 0}
        self.next_id, self.leases[task], self.high[task] = self.next_id + 1, view, seq
        self.m["acquired"], self.m["takeovers"] = self.m["acquired"] + 1, self.m["takeovers"] + int(lease is not None)
        return 200, {"lease": dict(view), "takeover": lease is not None, "previous_holder": None if lease is None else lease["holder"]}

    def finish(self, verb: str, seat: str, task: str, seq: Any, lease: Row) -> Out:
        if verb == "renew" and (seq is None or seq <= lease["progress_seq"]):
            self.m["no_progress"] += 1
            return 409, {"error": "no_progress_renewal", "task_id": task, "progress_seq": lease["progress_seq"]}
        if verb == "renew":
            lease.update(progress_seq=seq, renewed_at=self.now, expires_at=round(self.now + lease["ttl_sec"], 6), renewals=lease["renewals"] + 1)
            self.high[task], self.m["renewed"] = seq, self.m["renewed"] + 1
            return 200, {"lease": dict(lease)}
        if seq < lease["progress_seq"]:
            return 409, {"error": "stale_world_state_seq", "high_seq": self.high[task]}
        self.tombs[task] = {"task_id": task, "done_by": seat, "lease_id": lease["lease_id"], "done_at": self.now, "done_seq": seq}
        self.leases, self.high[task], self.m["completed"] = {key: view for key, view in self.leases.items() if key != task}, seq, self.m["completed"] + 1
        return 200, {"tombstone": dict(self.tombs[task])}

    def snapshot(self) -> Row:
        leases = [dict(view, live=self.now < view["expires_at"]) for _, view in sorted(self.leases.items())]
        return {"now": self.now, "next_lease_id": self.next_id, "max_tasks": self.max_tasks, "ttl_default_sec": self.default, "ttl_max_sec": self.ttl_max, "seats": self.seats, "leases": leases, "tombstones": [view for _, view in sorted(self.tombs.items())], "high_seq": dict(self.high), "metrics": {name: self.m[name] for name in LEDGER_METRICS}}


class _Drive:
    def __init__(self, run: SimRun, name: str, obj: Any, model: Any, checker: Checker, limit: int) -> None:
        self.run, self.name, self.obj, self.model, self.checker, self.limit, self.trail = run, name, obj, model, checker, limit, list[str]()
        self.snap = obj.snapshot()
        run.require(f"{name}.init", "snapshot_matches_oracle", self.snap == model.snapshot(), _diff(self.snap, model.snapshot()))

    def call(self, phase: str, verb: str, *args: Any) -> Out:
        step, before, want = f"{self.name}.{phase}", self.snap, self.model.dispatch(verb, args)
        self.model.m.update(calls=1, refused=int(want[0] != 200))
        try:
            got: Out = (200, getattr(self.obj, verb)(*args))
        except Reject as exc:
            got = (exc.status, exc.body)
        self.snap, expected, run = self.obj.snapshot(), self.model.snapshot(), self.run
        run.require(step, "reply_matches_oracle", got == want, f"{verb}{args!r} {_diff(got[1], want[1]) if got[0] == want[0] else (got, want)}")
        run.require(step, "snapshot_matches_oracle", self.snap == expected, f"{verb}{args!r} {_diff(self.snap, expected)}")
        counts = (before["metrics"]["calls"] + 1, before["metrics"]["refused"] + int(got[0] != 200)) if "metrics" in before else None
        run.require(step, "calls_and_refusals_counted", counts is None or (self.snap["metrics"]["calls"], self.snap["metrics"]["refused"]) == counts, str(self.snap.get("metrics")))
        if got[0] == 400 or (got[0] != 200 and (got[1].get("error") == "clock_regressed" or counts is None)):
            run.require(step, "early_refusal_changes_nothing", _bare(before) == _bare(self.snap), _diff(_bare(self.snap), _bare(before)))
        self.checker(self, step, verb, args, before, got)
        self.trail.append(json.dumps([verb, args, *got], sort_keys=True, default=repr))
        return got

    def digest(self) -> list[Any]:
        return [self.name, hashlib.sha256("\n".join(self.trail).encode("utf-8")).hexdigest(), len(self.trail), self.snap.get("metrics")]


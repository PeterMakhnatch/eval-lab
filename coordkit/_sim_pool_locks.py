from __future__ import annotations

import hashlib
import itertools
import json
import random
from collections import Counter, deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import pool_locks as pl
from ._sim_faults import Scenario, SimRun
from ._sim_pool_locks_models import (
    BIG,
    HEX,
    INF,
    JUNK_COUNTS,
    JUNK_NAMES,
    JUNK_NUMS,
    JUNK_SHAS,
    KINDS,
    MAX_SEQ,
    NAMES,
    NAN,
    POOLS,
    REAL,
    RIDS,
    TASKS,
    TIMEOUTS,
    WALK_VERBS,
    WALK_WEIGHTS,
    Case,
    Kit,
    Out,
    Probe,
    Row,
    _bare,
    _BreakerModel,
    _diff,
    _Drive,
    _keys,
    _LedgerModel,
    _mutant,
    _SchedModel,
)
from .codec import Reject


def _first_runnable(pools: list[Row], queue: list[Row]) -> Row | None:
    free, blocked = {row["pool_key"]: row["free"] for row in pools}, set[str]()
    for view in queue:
        if not _keys(view) & blocked and all(free.get(pool, -1) >= count for pool, count in view["items"]):
            return view
        blocked |= _keys(view)
    return None


def _sched_checks(drive: _Drive, step: str, verb: str, args: tuple[Any, ...], before: Row, got: Out) -> None:
    run, after, (status, body) = drive.run, drive.snap, got
    pools, grants, queue, m = after["pools"], after["grants"], after["queue"], after["metrics"]
    per = {(view["seat"], pool): count for view in grants for pool, count in view["items"]}
    holding = {(seat, row["pool_key"]): count for row in pools for seat, count in row["holders"].items() if count}
    run.require(step, "pool_used_within_capacity", all(0 <= row["used"] <= row["capacity"] and row["free"] == row["capacity"] - row["used"] for row in pools), str(pools)[:300])
    run.require(step, "used_equals_sum_of_grants", all(row["used"] == sum(count for (_, pool), count in per.items() if pool == row["pool_key"]) for row in pools), str(pools)[:300])
    run.require(step, "no_leaked_permits", holding == per and sum(row["used"] for row in pools) == sum(per.values()), f"holding={holding} grants={per}")
    waiting, runnable = [view["seat"] for view in queue], _first_runnable(pools, queue)
    run.require(step, "waiter_holds_nothing", len(set(waiting)) == len(waiting) and not set(waiting) & ({seat for seat, _ in holding} | {view["seat"] for view in grants}), str(waiting))
    run.require(step, "queue_bounded", len(queue) <= drive.limit, f"queue={len(queue)} limit={drive.limit}")
    run.require(step, "no_expired_waiter_queued", all(view["deadline"] > after["now"] for view in queue), str(queue)[:300])
    run.require(step, "no_lost_wakeup", runnable is None, str(runnable))
    ids, accepted = [view["reservation_id"] for view in (*grants, *queue)], verb == "acquire" and status == 200
    fresh = len(set(ids)) == len(ids) and all(0 < rid < after["next_reservation_id"] for rid in ids) and after["next_reservation_id"] - before["next_reservation_id"] == int(accepted)
    run.require(step, "reservation_ids_fresh_and_increasing", fresh and (not accepted or body["reservation"]["reservation_id"] == before["next_reservation_id"]), f"ids={ids} next={after['next_reservation_id']}")
    identities = m["granted"] + m["promoted"] == m["released"] + m["cancelled_grants"] + len(grants) and m["queued"] == m["promoted"] + m["timed_out"] + m["cancelled_waits"] + len(queue)
    run.require(step, "ledger_identities_hold", identities, str(m))
    if status == 200:
        _sched_reply_checks(drive, step, verb, before, body)
        return
    kept = {view["reservation_id"] for view in before["grants"]} <= {view["reservation_id"] for view in grants} and {view["reservation_id"] for view in queue} <= {view["reservation_id"] for view in before["queue"]}
    same = all(m[name] == before["metrics"][name] for name in ("granted", "queued", "released", "cancelled_waits", "cancelled_grants")) and after["next_reservation_id"] == before["next_reservation_id"]
    run.require(step, "refusal_changes_only_time_effects", kept and same, _diff(after, before))
    if verb == "acquire" and status in (408, 429):
        run.require(step, "refused_attempt_holds_nothing", all(args[0] not in row["holders"] for row in pools) and all(view["seat"] != args[0] for view in grants), str(pools)[:300])


def _sched_reply_checks(drive: _Drive, step: str, verb: str, before: Row, body: Row) -> None:
    run, rest, trace, view = drive.run, drive.snap["queue"], body.get("trace", []), body.get("reservation")
    ops = [row[0] for row in trace]
    takes, undos = [row[1:] for row in trace if row[0] == "take"], [row[1:] for row in trace if row[0] == "undo"]
    run.require(step, "takes_in_ascending_pool_order", all(a[0] < b[0] for a, b in itertools.pairwise(takes)), str(trace))
    shape = ops == ["take"] * len(takes) + ["short"] * ops.count("short") + ["undo"] * len(undos) and ops.count("short") <= 1
    was_grant = view is not None and any(row["reservation_id"] == view["reservation_id"] for row in (*before["grants"], *body.get("promoted", [])))
    want = (takes[::-1] if "short" in ops else []) if verb == "acquire" else [list(pair) for pair in view["items"]][::-1] if verb in ("release", "cancel") and was_grant and view else []
    run.require(step, "undo_rows_exact_reverse", shape and undos == want, f"trace={trace} want_undo={want}")
    views = [*body.get("promoted", []), *body.get("timed_out", []), *([view] if view else [])]
    run.require(step, "views_canonical", all(all(a[0] < b[0] for a, b in itertools.pairwise(row["items"])) for row in views), str(views)[:300])
    granted = [*body.get("promoted", []), *([view] if verb == "acquire" and view and view["status"] == "granted" else [])]
    barging = [(row["reservation_id"], wait["reservation_id"]) for row in granted for wait in rest if wait["reservation_id"] < row["reservation_id"] and _keys(row) & _keys(wait)]
    run.require(step, "no_barging_past_conflicting_waiter", not barging, str(barging))


def _sched_drive(run: SimRun, name: str, kit: Kit, caps: dict[str, int], seats: Sequence[str], limit: int, default: float = 30.0) -> _Drive:
    return _Drive(run, name, kit.scheduler(caps, seats, max_waiters=limit, default_wait_timeout_sec=default), _SchedModel(caps, seats, limit, default), _sched_checks, limit)


def _drain(drive: _Drive, phase: str, now: float) -> None:
    step, owed, got = f"{drive.name}.{phase}", {view["reservation_id"] for view in drive.snap["queue"]}, set[int]()
    for _ in range(2 * len(NAMES) + 2):
        if not drive.snap["grants"]:
            break
        for view in list(drive.snap["grants"]):
            status, body = drive.call(phase, "release", view["seat"], view["reservation_id"], now)
            got |= {row["reservation_id"] for row in body["promoted"]} if status == 200 else set()
    snap = drive.snap
    drive.run.require(step, "drain_grants_every_waiter", owed <= got, f"owed={sorted(owed)} got={sorted(got)}")
    drive.run.require(step, "final_drain_leaves_nothing", not snap["grants"] and not snap["queue"] and all(row["used"] == 0 and not row["holders"] for row in snap["pools"]), _diff(snap, {}))
    drive.run.note(drive.digest())


def _request(rng: random.Random, caps: dict[str, int], over: bool) -> Any:
    pairs = [(pool, rng.randint(1, caps[pool])) for pool in rng.sample(sorted(caps), rng.randint(1, len(caps)))]
    pairs[-1] = (pairs[-1][0], caps[pairs[-1][0]] + 1) if over else pairs[-1]
    shape = rng.randrange(4)
    return Counter(dict(pairs)) if shape == 0 else dict(pairs) if shape == 1 else pairs if shape == 2 else [list(pair) for pair in pairs]


def _sched_walk(run: SimRun, seed: int, kit: Kit) -> list[Any]:
    rng = random.Random(seed)
    caps, seats = {pool: rng.randint(1, 4) for pool in rng.sample(POOLS, rng.randint(1, 4))}, rng.sample(NAMES, rng.randint(2, 6))
    drive, now = _sched_drive(run, "sched_walk", kit, caps, seats, rng.randint(1, 5), rng.choice((5.0, 30.0))), 0.0
    for _ in range(rng.randint(110, 150)):
        deadlines = [view["deadline"] for view in drive.snap["queue"]]
        now = max(now, round(min(deadlines) - rng.choice((0.001, 0.0)), 6)) if deadlines and rng.random() < 0.2 else round(now + rng.choice((0.0, 0.0, 0.25, 1.0, 2.5, 6.0)), 6)
        verb, seat = rng.choices(WALK_VERBS, weights=WALK_WEIGHTS)[0], rng.choice(seats)
        live, last = [view["reservation_id"] for view in (*drive.snap["grants"], *drive.snap["queue"]) if view["seat"] == seat], drive.snap["timeouts"].get(seat)
        rid = rng.choice([*live * 6, *([last["reservation_id"]] if last else []), rng.randint(1, drive.snap["next_reservation_id"] + 1)])
        if verb == "acquire":
            drive.call(verb, verb, seat, _request(rng, caps, rng.random() < 0.05), rng.choice(TIMEOUTS), now)
        elif verb in ("advance", "regress"):
            drive.call(verb, "advance", now) if verb == "advance" else drive.call(verb, "poll", seat, rid, max(0.0, round(drive.snap["now"] - 0.5, 6)))
        else:
            drive.call(verb, verb, seat, rid, now)
    _drain(drive, "drain", now)
    return drive.digest()


def _replay(run: SimRun, rng: random.Random, kit: Kit) -> None:
    first, again = (_sched_walk(run, seed, kit) for seed in [rng.getrandbits(64)] * 2)
    run.require("sched_walk.replay", "same_seed_same_digest", first == again, f"first={first[:3]} again={again[:3]}")


def _shapes(run: SimRun, rng: random.Random, kit: Kit) -> None:
    (a, b), (one, two, three) = rng.sample(POOLS, 2), rng.sample(NAMES, 3)
    caps = {a: rng.randint(1, 3), b: rng.randint(1, 3)}
    drive = _sched_drive(run, "abba", kit, caps, [one, two, three], 2, 60.0)
    drive.call("ab", "acquire", one, {a: caps[a], b: 1}, None, 0.0), drive.call("ba", "acquire", two, [(b, caps[b]), (a, 1)], None, 0.0), drive.call("ab2", "acquire", three, [[a, 1], [b, 1]], None, 0.0)
    run.require("abba.queue", "abba_waiters_hold_nothing", [view["seat"] for view in drive.snap["queue"]] == [two, three], str(drive.snap["queue"])[:300])
    _drain(drive, "drain", 0.5)
    for size in (2, 3, 4):
        pools, seats = rng.sample(POOLS, size), rng.sample(NAMES, size + 1)
        caps = {pool: rng.randint(1, 3) for pool in pools}
        drive = _sched_drive(run, f"ring{size}", kit, caps, seats, size, 60.0)
        drive.call("hog", "acquire", seats[0], sorted(caps.items(), reverse=True), None, 0.0)
        for index, seat in enumerate(seats[1:]):
            left, right = pools[index], pools[(index + 1) % size]
            drive.call("ring", "acquire", seat, {right: rng.randint(1, caps[right]), left: rng.randint(1, caps[left])}, None, 0.5)
        run.require(f"ring{size}.ring", "saturated_ring_all_queued", len(drive.snap["queue"]) == size, str(drive.snap["queue"])[:300])
        _drain(drive, "drain", 1.0)


def _barging(run: SimRun, rng: random.Random, kit: Kit) -> None:
    pool, (a, b, wait, late) = rng.choice(POOLS), rng.sample(NAMES, 4)
    drive = _sched_drive(run, "barging", kit, {pool: 2}, [a, b, wait, late], 2)
    drive.call("hold", "acquire", a, {pool: 1}, None, 0.0), drive.call("hold", "acquire", b, [(pool, 1)], None, 0.0), drive.call("wait", "acquire", wait, {pool: 2}, None, 0.0), drive.call("free", "release", a, 1, 1.0)
    out = drive.call("late", "acquire", late, {pool: 1}, None, 1.0)
    run.require("barging.late", "late_seat_queues_behind_conflicting_waiter", out[0] == 200 and out[1]["status"] == "queued" and out[1]["trace"] == [], str(out)[:300])
    _drain(drive, "drain", 1.0)


def _saturation(run: SimRun, rng: random.Random, kit: Kit) -> None:
    (pool, side), cap, limit, span = rng.sample(POOLS, 2), rng.randint(2, 3), rng.randint(2, 4), rng.choice((0.5, 1.25, 3.0))
    seats, deadline = list(NAMES[:limit + 3]), round(1.0 + span, 6)
    hog, waiters, late, eager = seats[0], seats[1:limit + 1], seats[limit + 1], seats[limit + 2]
    drive = _sched_drive(run, "saturation", kit, {pool: cap, side: 2}, seats, limit)
    drive.call("hog", "acquire", hog, {pool: cap}, None, 0.0)
    for index, seat in enumerate(waiters):
        drive.call("fill", "acquire", seat, {pool: rng.randint(1, cap)}, span * (index + 1), 1.0)
    full, zero = drive.call("full", "acquire", late, {pool: 1}, None, 1.0), drive.call("zero", "acquire", eager, {side: 1, pool: 1}, 0, 1.0)
    run.require("saturation.full", "full_queue_refused_with_429", full == (429, {"error": "wait_queue_full", "limit": limit}), str(full))
    run.require("saturation.zero", "zero_timeout_refused_with_408", zero == (408, {"error": "pool_wait_timeout", "waited_sec": 0.0, "pools": sorted((pool, side))}), str(zero))
    early, timed = drive.call("edge", "poll", waiters[0], 2, round(deadline - 0.001, 6)), drive.call("edge", "poll", waiters[0], 2, deadline)
    run.require("saturation.edge", "deadline_minus_epsilon_still_queued", early[0] == 200 and early[1]["status"] == "queued", str(early)[:300])
    run.require("saturation.edge", "wait_times_out_exactly_at_deadline", timed == (408, {"error": "pool_wait_timeout", "reservation_id": 2, "waited_sec": round(deadline - 1.0, 6), "pools": [pool]}), str(timed)[:300])
    refill = drive.call("refill", "acquire", late, {pool: 1}, None, deadline)
    run.require("saturation.refill", "timeout_frees_queue_slot", refill[0] == 200 and refill[1]["status"] == "queued", str(refill)[:300])
    _drain(drive, "drain", deadline)
    _barging(run, rng, kit)


def _breaker_checks(drive: _Drive, step: str, verb: str, args: tuple[Any, ...], before: Row, got: Out) -> None:
    sessions, (status, body) = drive.snap["sessions"], got
    drive.run.require(step, "window_bounded", all(len(row["entries"]) <= drive.limit for row in sessions.values()), str({name: len(row["entries"]) for name, row in sessions.items()}))
    kinds = body.get("kinds", []) if status == 200 else []
    ordered = status != 200 or (kinds == [kind for kind in KINDS if kind in kinds] and body["verdict"] == ("escalate" if KINDS[0] in kinds else "loop_detected" if kinds else "ok"))
    drive.run.require(step, "verdict_follows_kinds", ordered and (status != 200 or body["repeat_count"] >= 1 <= body["stalled_turns"]), str(body))


def _breaker_drive(run: SimRun, name: str, kit: Kit, cfg: dict[str, int]) -> _Drive:
    return _Drive(run, name, kit.breaker(**cfg), _BreakerModel(dict(cfg)), _breaker_checks, cfg["window"])


def _verdicts(drive: _Drive, rows: Sequence[tuple[str, str, str, bool]], key: str = "verdict") -> list[Any]:
    return [drive.call("directed", "observe", "x", seat, "act", payload, world, refused)[1].get(key) for seat, payload, world, refused in rows]


def _breaker_directed(run: SimRun, rng: random.Random, kit: Kit) -> None:
    (a, b), (h, g), limit, refusals, sessions = rng.sample(NAMES, 2), rng.sample(HEX[:4], 2), rng.randint(2, 5), rng.randint(1, 4), rng.randint(1, 3)
    got = _verdicts(_breaker_drive(run, "repeat", kit, BIG | {"repeat_threshold": limit}), [(a, HEX[5], h, False)] * limit)
    run.require("breaker.repeat", "repeat_detected_exactly_at_threshold", got == ["ok"] * (limit - 1) + ["loop_detected"], str(got))
    got = _verdicts(_breaker_drive(run, "pingpong", kit, BIG | {"pingpong_threshold": limit}), [((a, b)[turn % 2], HEX[5], h, False) for turn in range(limit)])
    run.require("breaker.pingpong", "pingpong_detected_exactly_at_threshold", got == ["ok"] * (limit - 1) + ["loop_detected"], str(got))
    got = _verdicts(_breaker_drive(run, "refusals", kit, BIG | {"max_consecutive_refusals": refusals}), [(a, HEX[turn], h, True) for turn in range(refusals)])
    run.require("breaker.refusals", "refusal_escalates_exactly_at_limit", got == ["ok"] * (refusals - 1) + ["escalate"], str(got))
    drive, rows = _breaker_drive(run, "reset", kit, BIG), [(a, HEX[5], h, True), (b, HEX[5], h, True), (a, HEX[5], h, True), (b, HEX[5], g, True), (a, HEX[5], h, True)]
    counts = [tuple(reply.get(key) for key in ("repeat_count", "pingpong_count", "refusal_count", "stalled_turns")) for reply in _verdicts(drive, rows, "session") and [json.loads(line)[-1] for line in drive.trail]]
    run.require("breaker.reset", "hash_change_resets_streaks", counts == [(1, 1, 1, 1), (1, 2, 1, 2), (2, 3, 2, 3), (1, 1, 1, 1), (1, 1, 1, 1)], str(counts))
    drive = _breaker_drive(run, "sessions", kit, BIG | {"max_sessions": sessions})
    codes = [drive.call("sessions", "observe", f"q{index}", a, "act", HEX[5], h, False)[0] for index in [*range(sessions + 1), 0]]
    run.require("breaker.sessions", "session_table_bounded", codes == [200] * sessions + [429, 200], str(codes))
    drive = _breaker_drive(run, "window", kit, {"window": 3, "repeat_threshold": 3, "pingpong_threshold": 3, "max_consecutive_refusals": 3, "max_sessions": 1})
    _verdicts(drive, [(a, HEX[turn], h, False) for turn in range(6)])
    entries = drive.obj.snapshot()["sessions"]["x"]["entries"]
    run.require("breaker.window", "window_bounded", [row[2] for row in entries] == list(HEX[3:6]), str(entries)[:300])


def _breaker_probe(run: SimRun, rng: random.Random, kit: Kit) -> None:
    _breaker_directed(run, rng, kit)
    window = rng.randint(2, 6)
    cfg = {"window": window, "repeat_threshold": rng.randint(2, window), "pingpong_threshold": rng.randint(2, window), "max_consecutive_refusals": rng.randint(1, window), "max_sessions": rng.randint(1, 3)}
    drive, seats, sessions, world = _breaker_drive(run, "breaker_walk", kit, cfg), rng.sample(NAMES, 3), rng.sample(("x", "y", "z", "w"), cfg["max_sessions"] + 1), HEX[0]
    for _ in range(rng.randint(80, 120)):
        world = rng.choice(HEX[:3]) if rng.random() < 0.15 else world
        drive.call("walk", "observe", rng.choice(sessions), rng.choice(seats), rng.choice(("act", "renew")), rng.choice(HEX[3:5]), world, rng.random() < 0.4)
    run.note(drive.digest())


def _ledger_checks(drive: _Drive, step: str, verb: str, args: tuple[Any, ...], before: Row, got: Out) -> None:
    run, after, (status, body), task = drive.run, drive.snap, got, args[1]
    error, now, acquired, grew = None if status == 200 else body.get("error"), after["now"], verb == "acquire" and status == 200, after["next_lease_id"] - before["next_lease_id"]
    old, new = (next((view for view in snap["leases"] if view["task_id"] == task), None) for snap in (before, after))
    run.require(step, "tombstone_is_permanent", (task not in {view["task_id"] for view in before["tombstones"]} or error == "already_done") and all(view in after["tombstones"] for view in before["tombstones"]), f"error={error}")
    run.require(step, "lease_and_tombstone_exclusive", not {view["task_id"] for view in after["leases"]} & {view["task_id"] for view in after["tombstones"]}, str(after["tombstones"])[:300])
    run.require(step, "live_flag_matches_clock", all(view["live"] == (now < view["expires_at"]) for view in after["leases"]), str(after["leases"])[:300])
    run.require(step, "lease_ids_fresh", grew == int(acquired) and (not acquired or body["lease"]["lease_id"] == before["next_lease_id"]), f"grew={grew}")
    run.require(step, "live_lease_never_taken_over", not acquired or old is None or old["expires_at"] <= now, f"old={old} now={now}")
    run.require(step, "expired_lease_can_be_taken_over", error != "lease_held" or (old is not None and now < old["expires_at"]), f"old={old} now={now}")
    run.require(step, "fencing_rejects_stale_lease_id", verb == "acquire" or status != 200 or (old is not None and old["lease_id"] == args[2] and old["holder"] == args[0]), f"old={old} args={args}")
    if verb == "renew":
        moved = status != 200 or (old is not None and type(args[3]) is int and type(old["progress_seq"]) is int and args[3] > old["progress_seq"])
        kept = error != "no_progress_renewal" or (new is not None and old is not None and new["expires_at"] == old["expires_at"])
        run.require(step, "renew_requires_progress", moved and kept, f"old={old} new={new} args={args}")


def _ledger_drive(run: SimRun, name: str, kit: Kit, seats: Sequence[str], max_tasks: int) -> _Drive:
    return _Drive(run, name, kit.ledger(seats, max_tasks=max_tasks, ttl_default_sec=2.0, ttl_max_sec=10.0), _LedgerModel(seats, max_tasks, 2.0, 10.0), _ledger_checks, max_tasks)


def _lease_directed(run: SimRun, rng: random.Random, kit: Kit) -> None:
    (a, b, c), ttl = rng.sample(NAMES, 3), rng.choice((0.5, 1.0, 2.5))
    drive = _ledger_drive(run, "lease_edges", kit, [a, b, c], 2)
    drive.call("grant", "acquire", a, "t0", ttl, 1, 0.0)
    beats = [drive.call("beat", "renew", a, "t0", 1, seq, 0.25)[1].get("error") for seq in (1, 0, None)]
    run.require("lease_edges.beat", "heartbeat_refused_as_no_progress", beats == ["no_progress_renewal"] * 3, str(beats))
    held, take = drive.call("early", "acquire", b, "t0", None, 1, round(ttl - 0.001, 6)), drive.call("expiry", "acquire", b, "t0", None, 1, ttl)
    run.require("lease_edges.expiry", "takeover_exactly_at_expiry", held[1].get("error") == "lease_held" and take[0] == 200 and take[1].get("takeover") is True and take[1].get("previous_holder") == a, f"{held} {take}"[:300])
    fenced = [drive.call("fence", verb, seat, "t0", lid, *rest, ttl)[1].get("error") for verb, seat, lid, rest in (("renew", b, 1, (5,)), ("release", a, 1, ()), ("complete", c, 2, (5,)))]
    run.require("lease_edges.fence", "stale_holder_and_lease_id_refused", fenced == ["stale_lease", "not_lease_holder", "not_lease_holder"], str(fenced))
    table = [drive.call("table", "acquire", c, task, None, 0, ttl)[0] for task in ("t1", "t2")]
    run.require("lease_edges.table", "task_table_bounded", table == [200, 429], str(table))
    drive.call("done", "complete", b, "t0", 2, 3, ttl)
    storm = list[Any]()
    for index, (verb, seat) in enumerate(itertools.product(("acquire", "renew", "complete", "release"), (a, b, c))):
        rest = (None, 4) if verb == "acquire" else (2,) if verb == "release" else (2, 4)
        storm.append(drive.call("storm", verb, seat, "t0", *rest, round(ttl + 86400.0 * (index + 1), 6))[1].get("error"))
    run.require("lease_edges.storm", "no_rediscovery_after_done", storm == ["already_done"] * 12, str(storm))


def _lease_probe(run: SimRun, rng: random.Random, kit: Kit) -> None:
    _lease_directed(run, rng, kit)
    seats, tasks = rng.sample(NAMES, 3), list(TASKS[:rng.randint(3, 4)])
    drive, now = _ledger_drive(run, "lease_walk", kit, seats, rng.choice((len(tasks) - 1, len(tasks)))), 0.0
    for _ in range(rng.randint(100, 140)):
        leases = drive.snap["leases"]
        now = max(now, round(rng.choice(leases)["expires_at"] + rng.choice((-0.001, 0.0, 0.0, 0.001)), 6)) if leases and rng.random() < 0.3 else round(now + rng.choice((0.0, 0.25, 0.5, 1.5)), 6)
        verb, seat, task = rng.choice(("acquire", "acquire", "renew", "renew", "complete", "release")), rng.choice(seats), rng.choice(tasks)
        lease, seq = next((view for view in leases if view["task_id"] == task), None), max(0, drive.snap["high_seq"].get(task, 0) + rng.choice((-1, 0, 0, 1, 2)))
        lid, seat = (lease["lease_id"], lease["holder"]) if lease and rng.random() < 0.7 else (rng.randint(1, drive.snap["next_lease_id"]), seat)
        rest = (rng.choice((None, 0.5, 1.0, 2.5)), seq) if verb == "acquire" else (lid,) if verb == "release" else (lid, None if verb == "renew" and rng.random() < 0.2 else seq)
        drive.call("walk", verb, seat, task, *rest, now)
    run.note(drive.digest())


def _fx_sched(kit: Kit) -> Any:
    obj = kit.scheduler({"p0": 2, "p1": 1}, ["s0", "s1", "s2", "s3"], max_waiters=1, default_wait_timeout_sec=5.0)
    obj.acquire("s0", {"p0": 2}, None, 1.0), obj.acquire("s1", {"p0": 1}, None, 1.0)
    return obj


def _fx_breaker(kit: Kit) -> Any:
    obj = kit.breaker(window=4, repeat_threshold=2, pingpong_threshold=2, max_consecutive_refusals=1, max_sessions=1)
    obj.observe("x", "s0", "act", HEX[0], HEX[1], False)
    return obj


def _fx_ledger(kit: Kit) -> Any:
    obj = kit.ledger(["s0", "s1"], max_tasks=1, ttl_default_sec=5.0, ttl_max_sec=10.0)
    obj.acquire("s0", "t0", None, 1, 1.0)
    return obj


def _fx_kit(kit: Kit) -> Any:
    return kit


def _family(label: str, build: Callable[[Kit], Any], act: Callable[[Any, Any], Any], values: Sequence[Any], status: int, error: str | None) -> list[Case]:
    return [(f"{label}.{index}", build, lambda obj, value=value: act(obj, value), status, error) for index, value in enumerate(values)]


def _sched_cases() -> list[Case]:
    S, K, names, f, many = _fx_sched, _fx_kit, JUNK_NAMES, _family, {f"q{index:02d}": 1 for index in range(17)}
    return [
        *f("sched.capacities", K, lambda k, v: k.scheduler(v, ["s0"]), ([], {}, "p", None, 3, {f"q{index}": 1 for index in range(33)}), 400, "invalid_capacities"), *f("sched.pool_key", K, lambda k, v: k.scheduler({v: 1}, ["s0"]), names[:-1], 400, "invalid_pool_key"),
        *f("sched.capacity", K, lambda k, v: k.scheduler({"p": v}, ["s0"]), (*JUNK_COUNTS, 0, 1025), 400, "invalid_capacity"), *f("sched.seat_item", K, lambda k, v: k.scheduler({"p": 1}, ["s0", v]), names, 400, "invalid_seat"),
        *f("sched.seats", K, lambda k, v: k.scheduler({"p": 1}, v), ("s0", b"s0", [], None, {"s0"}, {"s0": 1}, [f"s{index}" for index in range(65)]), 400, "invalid_seats"),
        *f("sched.seat_dup", K, lambda k, v: k.scheduler({"p": 1}, v), (["s0", "s0"], ("s1", "s0", "s1")), 400, "duplicate_seat"), *f("sched.seat_pass", K, lambda k, v: k.scheduler({"p": 1}, v), (["s0", "s0", 7],), 400, "invalid_seat"),
        *f("sched.max_waiters", K, lambda k, v: k.scheduler({"p": 1}, ["s0"], max_waiters=v), (*JUNK_COUNTS, 0, 65), 400, "invalid_max_waiters"), *f("sched.default_wait", K, lambda k, v: k.scheduler({"p": 1}, ["s0"], default_wait_timeout_sec=v), (*JUNK_NUMS, 3600.5), 400, "invalid_wait_timeout"),
        *f("acq.seat", S, lambda o, v: o.acquire(v, {"p1": 1}, None, 1.0), names, 400, "invalid_seat"), *f("acq.unknown_seat", S, lambda o, v: o.acquire(v, {"p1": 1}, None, 1.0), ("s9", "S0"), 404, "unknown_seat"),
        *f("acq.request", S, lambda o, v: o.acquire("s2", v, None, 1.0), (None, "p0", b"p0", 5, 1.5, [("p0",)], [("p0", 1, 2)], ["ab"], [{"p0": 1}], {("p0", 1)}), 400, "invalid_request"),
        *f("acq.empty", S, lambda o, v: o.acquire("s2", v, None, 1.0), ({}, [], ()), 400, "empty_request"), *f("acq.too_many", S, lambda o, v: o.acquire("s2", v, None, 1.0), (many, list(many.items())), 400, "too_many_pools"),
        *f("acq.pool_key", S, lambda o, v: o.acquire("s2", [(v, 1)], None, 1.0), names, 400, "invalid_pool_key"), *f("acq.count", S, lambda o, v: o.acquire("s2", [("p1", v)], None, 1.0), (*JUNK_COUNTS, 0, MAX_SEQ + 1), 400, "invalid_count"),
        *f("acq.duplicate", S, lambda o, v: o.acquire("s2", v, None, 1.0), ([("p1", 1), ("p1", 1)], [["p0", 1], ["p1", 1], ["p0", 2]]), 400, "duplicate_pool"), *f("acq.unknown_pool", S, lambda o, v: o.acquire("s2", v, None, 1.0), ({"zz": 1}, {"p1": 1, "zz": 1}), 404, "unknown_pool"),
        *f("acq.exceeds", S, lambda o, v: o.acquire("s2", v, None, 1.0), ({"p1": 2}, {"zz": 1, "p1": 2}, {"p0": MAX_SEQ}), 409, "exceeds_capacity"), *f("acq.order", S, lambda o, v: o.acquire("s2", v, None, 1.0), ([("p1", 0), ("p1", 1)], [("p1", 1), (7, 1)]), 400, None),
        *f("acq.timeout", S, lambda o, v: o.acquire("s2", {"p1": 1}, v, 1.0), (*(value for value in JUNK_NUMS if value is not None), 3600.5), 400, "invalid_wait_timeout"), *f("acq.now", S, lambda o, v: o.acquire("s2", {"p1": 1}, None, v), (*JUNK_NUMS, 1e9 + 1), 400, "invalid_now"),
        *f("acq.regress", S, lambda o, v: o.acquire("s2", {"p1": 1}, None, v), (0.5, 0.9999994), 409, "clock_regressed"), *f("acq.busy", S, lambda o, v: o.acquire(v, {"p1": 1}, None, 1.0), ("s0", "s1"), 409, "seat_busy"),
        *f("acq.full", S, lambda o, v: o.acquire("s2", v, None, 1.0), ({"p0": 1}, {"p0": 1, "p1": 1}), 429, "wait_queue_full"), *f("acq.zero", S, lambda o, v: o.acquire("s2", {"p0": 1}, v, 1.0), (0, 0.0, 1e-07), 408, "pool_wait_timeout"),
        *f("rid", S, lambda o, v: getattr(o, v[0])("s0", v[1], 1.0), [(verb, rid) for verb in RIDS for rid in (0, -1, True, 1.0, "1", None, MAX_SEQ + 1)], 400, "invalid_reservation_id"),
        *f("rid.seat", S, lambda o, v: getattr(o, v[0])(v[1], 1, 1.0), [(verb, seat) for verb in RIDS for seat in names[:4]], 400, "invalid_seat"), *f("rid.now", S, lambda o, v: getattr(o, v[0])("s0", 1, v[1]), [(verb, now) for verb in RIDS for now in (NAN, -1, "1")], 400, "invalid_now"),
        *f("rid.stale", S, lambda o, v: getattr(o, v)("s0", 2, 1.0), RIDS, 409, "stale_reservation"), *f("rid.unknown", S, lambda o, v: getattr(o, v)("s0", MAX_SEQ, 1.0), RIDS, 404, "unknown_reservation"),
        *f("rid.not_granted", S, lambda o, v: o.release(v, 2, 1.0), ("s1",), 409, "not_granted"), *f("rid.unknown_seat", S, lambda o, v: getattr(o, v)("s9", 1, 1.0), RIDS, 404, "unknown_seat"),
        *f("advance.now", S, lambda o, v: o.advance(v), (*JUNK_NUMS, 1e9 + 0.5), 400, "invalid_now"), *f("advance.regress", S, lambda o, v: o.advance(v), (0.999, 0, 0.0), 409, "clock_regressed"),
        *f("ok.sched", K, lambda k, v: k.scheduler(v[0], v[1], max_waiters=v[2], default_wait_timeout_sec=v[3]), (({f"q{index:02d}": 1024 for index in range(32)}, [f"s{index}" for index in range(64)], 64, 3600.0), ({"p": 1}, ["x" * 64], 1, 0)), 200, None),
        *f("ok.acq", S, lambda o, v: o.acquire("s2", {"p1": 1}, v[0], v[1]), ((3600.0, 1e9), (0, 1.0), (None, 1), (0.0, 1.0), (None, 0.9999996)), 200, None), *f("ok.wide", K, lambda k, v: k.scheduler(v, ["s0"]).acquire("s0", list(reversed(v.items())), None, 0), ({f"q{index:02d}": 1 for index in range(16)},), 200, None),
        *f("ok.rid", S, lambda o, v: getattr(o, v[0])(v[1], v[2], 1.0), (("poll", "s1", 2), ("cancel", "s1", 2), ("release", "s0", 1), ("cancel", "s0", 1)), 200, None),
    ]


def _other_cases() -> list[Case]:
    B, L, K, names, f, w, lease = _fx_breaker, _fx_ledger, _fx_kit, JUNK_NAMES, _family, (HEX[0], HEX[1]), ("renew", "complete", "release")
    return [
        *f("brk.window", K, lambda k, v: k.breaker(window=v), (*JUNK_COUNTS, 1, 257), 400, "invalid_window"), *f("brk.repeat", K, lambda k, v: k.breaker(window=4, repeat_threshold=v), (True, 2.0, None, 1, 5), 400, "invalid_repeat_threshold"),
        *f("brk.pingpong", K, lambda k, v: k.breaker(window=4, pingpong_threshold=v), (True, 2.0, "3", 1, 5), 400, "invalid_pingpong_threshold"), *f("brk.refusals", K, lambda k, v: k.breaker(window=4, max_consecutive_refusals=v), (False, 1.0, None, 0, 5), 400, "invalid_max_consecutive_refusals"),
        *f("brk.sessions", K, lambda k, v: k.breaker(max_sessions=v), (True, 0, 65, "4", 2.0), 400, "invalid_max_sessions"), *f("obs.session", B, lambda o, v: o.observe(v, "s0", "act", *w, False), names, 400, "invalid_session"),
        *f("obs.seat", B, lambda o, v: o.observe("x", v, "act", *w, False), names, 400, "invalid_seat"), *f("obs.kind", B, lambda o, v: o.observe("x", "s0", v, *w, False), names, 400, "invalid_action_kind"),
        *f("obs.payload", B, lambda o, v: o.observe("x", "s0", "act", v, HEX[1], False), JUNK_SHAS, 400, "invalid_payload_sha256"), *f("obs.world", B, lambda o, v: o.check("x", "s0", "act", HEX[0], v, False), JUNK_SHAS, 400, "invalid_world_state_hash"),
        *f("obs.refused", B, lambda o, v: o.observe("x", "s0", "act", *w, v), (1, 0, "True", None, 1.0), 400, "invalid_refused"), *f("obs.full", B, lambda o, v: getattr(o, v)("y", "s0", "act", *w, False), ("observe", "check"), 429, "session_table_full"),
        *f("led.seats", K, lambda k, v: k.ledger(v), ("s0", [], None, b"s0"), 400, "invalid_seats"), *f("led.seat_item", K, lambda k, v: k.ledger(["s0", v]), names[:3], 400, "invalid_seat"), *f("led.seat_dup", K, lambda k, v: k.ledger(v), (["s1", "s1"],), 400, "duplicate_seat"),
        *f("led.max_tasks", K, lambda k, v: k.ledger(["s0"], max_tasks=v), (True, 0, 1025, 2.0, None), 400, "invalid_max_tasks"), *f("led.ttl_max", K, lambda k, v: k.ledger(["s0"], ttl_max_sec=v), (0, 0.0, -1, 86400.5, NAN, INF, True, "60", 4e-07), 400, "invalid_ttl"),
        *f("led.ttl_default", K, lambda k, v: k.ledger(["s0"], ttl_default_sec=v, ttl_max_sec=30.0), (0, 30.5, NAN, False, None, 1e-09), 400, "invalid_ttl"), *f("led.acq.seat", L, lambda o, v: o.acquire(v, "t0", None, 1, 1.0), names, 400, "invalid_seat"),
        *f("led.acq.unknown_seat", L, lambda o, v: o.acquire(v, "t0", None, 1, 1.0), ("s9",), 404, "unknown_seat"), *f("led.acq.task", L, lambda o, v: o.acquire("s1", v, None, 1, 1.0), names, 400, "invalid_task_id"),
        *f("led.acq.ttl", L, lambda o, v: o.acquire("s1", "t0", v, 1, 1.0), (0, 0.0, -1, 10.5, NAN, INF, True, "5", b"5", [5], 4e-07), 400, "invalid_ttl"), *f("led.acq.seq", L, lambda o, v: o.acquire("s1", "t0", None, v, 1.0), (-1, 1.0, True, None, "1", MAX_SEQ + 1, NAN), 400, "invalid_world_state_seq"),
        *f("led.acq.now", L, lambda o, v: o.acquire("s1", "t0", None, 1, v), JUNK_NUMS, 400, "invalid_now"), *f("led.acq.regress", L, lambda o, v: o.acquire("s1", "t0", None, 1, v), (0.5,), 409, "clock_regressed"),
        *f("led.acq.held", L, lambda o, v: o.acquire(v, "t0", None, 1, 1.0), ("s0", "s1"), 409, "lease_held"), *f("led.acq.full", L, lambda o, v: o.acquire("s1", v, None, 1, 1.0), ("t1",), 429, "task_table_full"),
        *f("led.lease_id", L, lambda o, v: getattr(o, v[0])("s0", "t0", v[1], *((2,) if v[0] != "release" else ()), 1.0), [(verb, lid) for verb in lease for lid in (0, -1, True, 1.0, "1", None, MAX_SEQ + 1)], 400, "invalid_lease_id"),
        *f("led.seq", L, lambda o, v: getattr(o, v[0])("s0", "t0", 1, v[1], 1.0), [*(("renew", seq) for seq in (-1, 2.0, True, "2", MAX_SEQ + 1)), ("complete", None), ("complete", -1)], 400, "invalid_world_state_seq"),
        *f("led.no_progress", L, lambda o, v: o.renew("s0", "t0", 1, v, 1.0), (None, 0, 1), 409, "no_progress_renewal"), *f("led.not_holder", L, lambda o, v: getattr(o, v)("s1", "t0", 1, *((2,) if v != "release" else ()), 1.0), lease, 403, "not_lease_holder"),
        *f("led.stale_lease", L, lambda o, v: getattr(o, v)("s0", "t0", 2, *((2,) if v != "release" else ()), 1.0), lease, 409, "stale_lease"), *f("led.unknown_lease", L, lambda o, v: getattr(o, v)("s0", "t9", 1, *((2,) if v != "release" else ()), 1.0), lease, 404, "unknown_lease"),
        *f("led.stale_seq", L, lambda o, v: o.complete("s0", "t0", 1, v, 1.0), (0,), 409, "stale_world_state_seq"), *f("ok.obs", B, lambda o, v: getattr(o, v)("x", "x" * 64, "a" * 64, HEX[2], HEX[3], True), ("observe", "check"), 200, None),
        *f("ok.brk", K, lambda k, v: k.breaker(window=v[0], repeat_threshold=v[0], pingpong_threshold=v[0], max_consecutive_refusals=v[1], max_sessions=v[2]), ((256, 256, 64), (2, 1, 1)), 200, None),
        *f("ok.led", K, lambda k, v: k.ledger(v[0], max_tasks=v[1], ttl_default_sec=v[2], ttl_max_sec=v[2]), (([f"s{index}" for index in range(64)], 1024, 86400.0), (["s0"], 1, 1e-06)), 200, None),
        *f("ok.led.calls", L, lambda o, v: getattr(o, v[0])("s0", "t0", 1, *v[1:]), (("renew", MAX_SEQ, 5.999999), ("complete", 1, 1.0), ("release", 1e9)), 200, None),
        *f("ok.led.acquire", K, lambda k, v: k.ledger(["s0"], ttl_default_sec=10.0, ttl_max_sec=10.0).acquire("s0", "x" * 64, v, MAX_SEQ, 1e9), (10.0, None, 1e-06, 10**0), 200, None),
    ]


def _hostile(run: SimRun, rng: random.Random, kit: Kit) -> None:
    cases, results = [*_sched_cases(), *_other_cases()], list[list[Any]]()
    rng.shuffle(cases)
    for label, build, act, status, error in cases:
        obj = build(kit)
        before = None if build is _fx_kit else obj.snapshot()
        try:
            got: tuple[int, Any] = (200, act(obj) and None)
        except Reject as exc:
            got = (exc.status, exc.body.get("error"))
        except Exception as exc:
            got = (-1, repr(exc))
        want = (status, error) if error is not None or status == 200 else (status, "invalid_count" if "0" in label else "invalid_pool_key")
        results.append([label, *got])
        run.require(f"hostile.{label}", "exact_error_and_status", got == want, f"got={got} want={want}")
        if before is not None and want[1] is not None:
            after = obj.snapshot()
            counted = "metrics" not in before or (after["metrics"]["calls"], after["metrics"]["refused"]) == (before["metrics"]["calls"] + 1, before["metrics"]["refused"] + 1)
            run.require(f"hostile.{label}", "refusal_leaves_state_outside_metrics", _bare(after) == _bare(before) and counted, _diff(_bare(after), _bare(before)))
    run.require("hostile", "hostile_case_count_at_least_100", len(results) >= 100 and len({row[0] for row in results}) == len(results), f"executed={len(results)}")
    run.note(["pool_locks_hostile", len(results), hashlib.sha256(json.dumps(sorted(results), default=repr).encode("utf-8")).hexdigest()])


def _order_twins(run: SimRun, rng: random.Random, kit: Kit) -> None:
    pools, seats, twins = rng.sample(POOLS, 3), rng.sample(NAMES, 3), list[Any]()
    caps, request = {pool: rng.randint(1, 3) for pool in pools}, [(pool, 1) for pool in pools]
    for flip in (False, True):
        sched, ledger = kit.scheduler({pool: caps[pool] for pool in (pools[::-1] if flip else pools)}, seats[::-1] if flip else seats), kit.ledger(seats[::-1] if flip else seats)
        sched.acquire(seats[0], dict(request[::-1]) if flip else Counter(dict(request)), None, 1.0), sched.acquire(seats[1], request if flip else [list(pair) for pair in request[::-1]], None, 1.0), ledger.acquire(seats[2], "t0", None, 1, 1.0)
        twins.append([sched, ledger])
    same = all(a.digest() == b.digest() and a.snapshot() == b.snapshot() for a, b in zip(*twins, strict=True))
    run.require("digest.order", "digest_independent_of_insertion_order", same, str([obj.digest() for pair in twins for obj in pair]))
    objs = [*twins[0], kit.breaker()]
    plain = [hashlib.sha256(json.dumps(obj.snapshot(), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest() for obj in objs]
    run.require("digest.order", "digest_is_snapshot_digest", all(obj.digest() == pl.snapshot_digest(obj.snapshot()) == want for obj, want in zip(objs, plain, strict=True)), str(plain))
    bad: tuple[Any, ...] = ({"x": NAN}, {"x": [INF]}, {"x": {"y": -INF}}, {"x": object()}, {7: 1}, {"x": b"1"})
    for index, snap in enumerate(bad):
        try:
            got: Any = pl.snapshot_digest(snap)
        except Reject as exc:
            got = (exc.status, exc.body)
        run.require(f"digest.invalid.{index}", "invalid_snapshot_refused", got == (400, {"error": "invalid_snapshot"}), str(got))
    run.note(["pool_locks_digest", plain])


def _guarded(run: SimRun, rng: random.Random, kit: Kit) -> None:
    _order_twins(run, rng, kit)
    (a, b), limit, ran = rng.sample(NAMES, 2), rng.randint(1, 4), list[int]()
    sched, ledger = kit.scheduler({"p": 1}, [a, b]), kit.ledger([a, b])
    guard = pl.PoolLockKit(sched, kit.breaker(window=8, repeat_threshold=8, pingpong_threshold=8, max_consecutive_refusals=limit, max_sessions=4), ledger)
    lease = sched.acquire(b, {"p": 1}, None, 0.0) and ledger.acquire(a, "t0", None, 1, 0.0)["lease"]["lease_id"]
    storms = [("beat", "renew", HEX[2], lambda: ledger.renew(a, "t0", lease, None, 1.0), 409, "no_progress_renewal"), ("pool", "acquire", HEX[3], lambda: sched.acquire(a, {"p": 1}, 0, 1.0), 408, "pool_wait_timeout")]
    for session, kind, payload, action, status, error in storms:
        replies = [guard.guarded(session, a, kind, payload, HEX[0], action) for _ in range(limit)]
        shaped = all(reply["ok"] is False and reply["status"] == status and reply["result"] is None and reply["error"].get("error") == error for reply in replies)
        run.require(f"guarded.{session}", "refusal_storm_escalates_at_exact_turn", shaped and [reply["verdict"]["verdict"] for reply in replies] == ["ok"] * (limit - 1) + ["escalate"], str(replies[-1])[:300])
    try:
        bad: Any = guard.guarded("pool", a, "acquire", "XYZ", HEX[0], lambda: ran.append(1) or sched.snapshot())
    except Reject as exc:
        bad = exc.body.get("error")
    run.require("guarded.malformed", "malformed_observation_never_runs_action", not ran and bad == "invalid_payload_sha256", f"ran={ran} bad={bad}")
    clear = guard.guarded("pool", a, "acquire", HEX[3], HEX[1], lambda: sched.acquire(a, {"p": 1}, 0, 1.0))["verdict"]
    run.require("guarded.progress", "new_world_hash_clears_streak", (clear["verdict"], clear["refusal_count"], clear["stalled_turns"]) == ("escalate" if limit == 1 else "ok", 1, 1), str(clear))
    done = guard.guarded("pool", b, "release", HEX[4], HEX[1], lambda: sched.release(b, 1, 1.0))
    run.require("guarded.ok", "successful_action_passes_through", done["ok"] is True and done["status"] == 200 and done["error"] is None and done["result"]["status"] == "released", str(done)[:300])
    run.require("guarded.digest", "kit_digest_is_snapshot_digest", guard.digest() == pl.snapshot_digest(guard.snapshot()) and sorted(guard.snapshot()) == ["breaker", "ledger", "scheduler"], guard.digest())
    run.note(["pool_locks_guarded", guard.digest()])


S, B, L = pl.PermitScheduler, pl.LivelockBreaker, pl.LeaseLedger
MUTANTS: tuple[tuple[str, Kit, Probe, str], ...] = (
    ("unsorted_acquisition", Kit(scheduler=_mutant(S, "_canonical", lambda self, items: list(items))), _shapes, "takes_in_ascending_pool_order"), ("forward_rollback", Kit(scheduler=_mutant(S, "_undo_order", lambda self, taken: list(taken))), _shapes, "undo_rows_exact_reverse"),
    ("leaky_rollback", Kit(scheduler=_mutant(S, "_undo_order", lambda self, taken: list(reversed(taken))[:-1])), _shapes, "no_leaked_permits"), ("over_allocate", Kit(scheduler=_mutant(S, "_fits", lambda self, pool_key, count: True)), _shapes, "pool_used_within_capacity"),
    ("never_expire", Kit(scheduler=_mutant(S, "_expired", lambda self, deadline, now: False)), _saturation, "wait_times_out_exactly_at_deadline"), ("barging", Kit(scheduler=_mutant(S, "_conflicts", lambda self, items, blocked: False)), _saturation, "no_barging_past_conflicting_waiter"),
    ("unbounded_queue", Kit(scheduler=_mutant(S, "_queue_full", lambda self: False)), _saturation, "queue_bounded"), ("lost_wakeup", Kit(scheduler=_mutant(S, "_promote", lambda self, now: [])), _saturation, "no_lost_wakeup"),
    ("ignore_hash_change", Kit(breaker=_mutant(B, "_stalled", lambda self, entry_hash, current_hash: True)), _breaker_probe, "hash_change_resets_streaks"), ("pingpong_blind", Kit(breaker=_mutant(B, "_pingpong", lambda self, tail: (1, []))), _breaker_probe, "pingpong_detected_exactly_at_threshold"),
    ("repeat_off_by_one", Kit(breaker=_mutant(B, "_kinds", lambda self, repeat, ping, refusal: B._kinds(self, repeat - 1, ping, refusal))), _breaker_probe, "repeat_detected_exactly_at_threshold"),
    ("refusals_never_escalate", Kit(breaker=_mutant(B, "_refusal_count", lambda self, mine: 0)), _breaker_probe, "refusal_escalates_exactly_at_limit"), ("unbounded_window", Kit(breaker=_mutant(B, "_window", lambda self: deque())), _breaker_probe, "window_bounded"),
    ("heartbeat_renew", Kit(ledger=_mutant(L, "_advances", lambda self, progress_seq, seq: seq is not None)), _lease_probe, "renew_requires_progress"), ("tombstone_ignored", Kit(ledger=_mutant(L, "_is_done", lambda self, task_id: False)), _lease_probe, "tombstone_is_permanent"),
    ("expired_lease_live", Kit(ledger=_mutant(L, "_live", lambda self, expires_at, now: True)), _lease_probe, "expired_lease_can_be_taken_over"), ("stale_lease_id", Kit(ledger=_mutant(L, "_fenced", lambda self, lease_id, given: True)), _lease_probe, "fencing_rejects_stale_lease_id"),
    ("live_lease_taken_over", Kit(ledger=_mutant(L, "_live", lambda self, expires_at, now: False)), _lease_probe, "live_lease_never_taken_over"),
)


def _mutants(run: SimRun, rng: random.Random, root: Path) -> None:
    run.require("pool_locks_mutants", "mutant_table_size", len({name for name, *_ in MUTANTS}) == len(MUTANTS) >= 12, str(len(MUTANTS)))
    for name, kit, probe, target in MUTANTS:
        scratch, seed = SimRun(run.seed), rng.getrandbits(64)
        try:
            probe(scratch, random.Random(seed), kit)
        except Exception as exc:
            scratch.require(name, "no_unhandled_exception", False, repr(exc))
        hits = sorted({violation.invariant for violation in scratch.violations})
        run.require(f"pool_locks_mutants.{name}", "mutant_caught_by_target_invariant", target in hits, f"target={target} hits={hits}")
        run.note(["pool_locks_mutant", name, target in hits])


POOL_LOCK_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("pool_locks_sched_walk", lambda run, rng, root: _replay(run, rng, REAL)), ("pool_locks_shapes", lambda run, rng, root: _shapes(run, rng, REAL)),
    ("pool_locks_saturation", lambda run, rng, root: _saturation(run, rng, REAL)), ("pool_locks_breaker", lambda run, rng, root: _breaker_probe(run, rng, REAL)),
    ("pool_locks_leases", lambda run, rng, root: _lease_probe(run, rng, REAL)), ("pool_locks_hostile", lambda run, rng, root: _hostile(run, rng, REAL)),
    ("pool_locks_digests", lambda run, rng, root: _guarded(run, rng, REAL)), ("pool_locks_mutants", _mutants),
)

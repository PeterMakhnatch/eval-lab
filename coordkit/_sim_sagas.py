from __future__ import annotations

import http.client
import json
import random
import threading
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ._sim_barriers import (
    JUNK_IDS,
    Fault,
    Row,
    _capped_run,
    _crash_tail,
    _expect,
    _junk,
    _recovered,
    _restart_check,
    _serve_clients,
    _spoil,
)
from ._sim_faults import SEATS, Scenario, SimRun, make_world
from ._sim_rfc4299 import SERVICE, SYSTEM, _check_load, _holds, _http_json, _leaks, _tree, _world
from ._sim_walks import _Ctx
from .codec import Reject, parse_events_jsonl
from .idempotency import IDEMPOTENCY_HEADER
from .rfc4299 import REDACTED, export_agent_system_bundle
from .sagas import EXPIRY_NOTICE_KIND, MAX_SAGAS, MAX_STEPS, NOTICE_KINDS, SagaLedger
from .server import MIN_EVENT_BYTES, CoordConfig, CoordWorld
from .shakeout import VirtualClock

Keyed = tuple[str, str, Row, str, int, Row]
RESOURCES = ("db/users", "db/orders", "  queue/jobs  ", "cache/keys", "fs/build", "api/quota", "db/ledger", "s3/blobs")
PAYLOADS: tuple[Any, ...] = (None, {}, {"undo": "delete_row", "id": 7}, {"undo": {"restore": ["a", "b"]}, "n": 1.5})
REASONS: tuple[Any, ...] = (None, "", "  plan changed  ", "peer failed")
TTLS, DTS, WAL_DTS = (None, None, 2, 30.5, 90, 4000), (0.0, 0.25, 0.5, 2.0, 12.0), (0.01, 0.2, 1.0, 3.0)
PHASES = {"begin": 5, "reserve": 14, "commit": 6, "abort": 2, "compensate": 6, "list": 1, "get": 2, "spoof": 1}
LEGAL = frozenset((("open", "committed"), ("open", "compensating"), ("open", "aborted"), ("compensating", "compensated")))
ACTIVE, BRIEF_KEYS = ("open", "compensating"), ("saga_id", "initiator", "status", "fence_epoch", "created_at", "deadline", "closed_at", "expired")
EXPIRY_KEYS = ("saga_id", "saga_status", "fence_epoch", "deadline", "pending_compensations")
SAGA_CONFIG = CoordConfig(rate_capacity=6, rate_refill_per_sec=2.0, rate_window_sec=3.0)
WAL_PREFIX = ("begin", "reserve", "reserve", "commit", "repeat", "begin", "reserve", "abort", "repeat", "conflict", "compensate", "list", "burst")
WAL_MIX = {"begin": 3, "reserve": 10, "commit": 4, "abort": 2, "compensate": 6, "list": 1, "get": 1, "repeat": 3, "conflict": 1, "burst": 1}
UNDO_ORDER: tuple[tuple[int, str, str | None], ...] = (
    (0, "flight", "compensation_out_of_order"), (1, "car", "not_the_step_owner"), (2, "car", "not_a_saga_member"), (0, "ghost", "unknown_step"), (0, "car", None), (0, "car", "step_already_compensated"),
    (0, "hotel", "not_the_step_owner"), (0, "flight", "compensation_out_of_order"), (3, "hotel", None), (0, "flight", None), (0, "flight", "step_already_compensated"),
)
HTTP_TALLY = {"begin:200:None": 3, "own:200:None": 3, "shared:200:None": 1, "shared:409:resource_locked": 2, "stale:409:stale_fence_epoch": 3, "abort:200:None": 3, "undo:409:compensation_out_of_order": 1, "undo:200:None": 4}
FENCE_FAULTS: tuple[Fault, ...] = (("fence_epoch", "1", "invalid_fence_epoch"), ("fence_epoch", None, "invalid_fence_epoch"), ("fence_epoch", True, "invalid_fence_epoch"), ("owner", "a2", "unknown_field"))
FAULTS: dict[str, tuple[Fault, ...]] = {
    "begin": (
        ("saga_id", "bad id", "invalid_saga_id"), ("saga_id", 7, "invalid_saga_id"), ("participants", [], "invalid_participants"), ("participants", ["zz"], "invalid_participants"), ("participants", ["a1", "a1"], "invalid_participants"),
        ("participants", "a1", "invalid_participants"), ("ttl_sec", 0, "invalid_ttl"), ("ttl_sec", "x", "invalid_ttl"), ("ttl_sec", True, "invalid_ttl"), ("meta", [1], "invalid_meta"), ("meta", "note", "invalid_meta"),
        ("meta", {"k": "v" * 260}, "invalid_meta"), ("owner", "a2", "unknown_field"),
    ),
    "reserve": (
        ("step_id", "bad id", "invalid_step_id"), ("step_id", None, "invalid_step_id"), ("resource", "", "invalid_resource"), ("resource", 7, "invalid_resource"), ("resource", "r" * 129, "invalid_resource"),
        ("compensation_payload", [1], "invalid_compensation_payload"), ("compensation_payload", "undo", "invalid_compensation_payload"), ("compensation_payload", {"k": "v" * 260}, "invalid_compensation_payload"), *FENCE_FAULTS,
    ),
    "commit": FENCE_FAULTS,
    "abort": (("reason", 7, "invalid_reason"), ("reason", "r" * 201, "invalid_reason"), ("owner", "a2", "unknown_field")),
    "compensate": (("owner", "a2", "unknown_field"),),
}


class _SagaModel:
    def __init__(self) -> None:
        self.rows, self.epoch, self.expired, self.notices = dict[str, Row](), 0, list[Row](), Counter[str]()

    def find(self, name: Any) -> tuple[Row | None, str | None]:
        row = self.rows.get(name) if isinstance(name, str) else None
        return row, None if row is not None else "invalid_saga_id" if _junk(name) else "unknown_saga"

    def enter(self, seat: str, name: Any, strict: bool = False) -> tuple[Row | None, str | None]:
        row, missing = self.find(name)
        if row is not None and seat not in (row["participants"] if strict else (row["initiator"], *row["participants"])):
            return None, "not_a_saga_participant" if strict else "not_a_saga_member"
        return row, missing

    def _bump(self, row: Row, **changes: Any) -> None:
        self.epoch += 1
        row.update(changes, fence_epoch=self.epoch)

    def _close(self, row: Row, seat: str | None, reason: str | None, at: float) -> None:
        pending, steps = [step["step_id"] for step in row["steps"]][::-1], [{**step, "state": "compensating"} for step in row["steps"]]
        self._bump(row, status="compensating" if pending else "aborted", steps=steps, pending_compensations=pending, aborted_by=seat, abort_reason=reason, aborted_at=at, closed_at=None if pending else at)

    def _gate(self, row: Row, fence: int) -> str | None:
        if row["status"] != "open":
            return "saga_expired" if row["expired"] else "saga_not_open"
        return None if fence == row["fence_epoch"] else "stale_fence_epoch" if fence < row["fence_epoch"] else "future_fence_epoch"

    def tick(self, now: float) -> None:
        for row in sorted((row for row in self.rows.values() if row["status"] == "open" and now >= row["deadline"]), key=lambda row: row["deadline"]):
            self._close(row, None, "ttl_expired", row["deadline"])
            row["expired"] = True
            self.expired.append({"saga_id": row["saga_id"], "saga_status": row["status"], **{key: row[key] for key in EXPIRY_KEYS[2:]}})

    def begin(self, seat: str, body: Row, fault: str | None, now: float) -> str | None:
        name, raw = body["saga_id"], body.get("ttl_sec")
        if _junk(name) or fault is not None or name in self.rows:
            return "invalid_saga_id" if _junk(name) else fault or "saga_exists"
        assert len(self.rows) < MAX_SAGAS
        ttl = 300.0 if raw is None else round(min(3600.0, max(1.0, float(raw))), 6)
        self.rows[name] = {
            "saga_id": name, "initiator": seat, "participants": sorted(body.get("participants") or SEATS), "ttl_sec": ttl, "created_at": now, "deadline": round(now + ttl, 6), "status": "open", "meta": body.get("meta") or {},
            "steps": [], "pending_compensations": [], "closed_at": None, "expired": False, "aborted_by": None, "abort_reason": None, "aborted_at": None,
        }
        self._bump(self.rows[name])
        return None

    def reserve(self, seat: str, body: Row, fault: str | None, now: float) -> str | None:
        row, error = self.enter(seat, body["saga_id"], strict=True)
        if row is None or fault is not None:
            return error or fault
        resource, name = body["resource"].strip(), body["step_id"]
        holder = next((other["saga_id"] for other in self.rows.values() if other["status"] in ACTIVE and any(step["resource"] == resource for step in other["steps"])), row["saga_id"])
        taken = "step_exists" if any(step["step_id"] == name for step in row["steps"]) else "saga_step_limit" if len(row["steps"]) >= MAX_STEPS else "resource_locked" if holder != row["saga_id"] else None
        error = self._gate(row, body["fence_epoch"]) or taken
        if error is None:
            step = {"step_id": name, "seat": seat, "resource": resource, "compensation_payload": body.get("compensation_payload") or {}, "reserved_at": now, "state": "reserved", "compensated_by": None, "compensated_at": None}
            self._bump(row, steps=[*row["steps"], step])
        return error

    def commit(self, seat: str, body: Row, fault: str | None, now: float) -> str | None:
        row, error = self.enter(seat, body["saga_id"])
        if row is None or fault is not None:
            return error or fault
        error = self._gate(row, body["fence_epoch"]) or (None if {step["seat"] for step in row["steps"]} == set(row["participants"]) else "saga_incomplete")
        if error is None:
            self._bump(row, status="committed", closed_at=now, steps=[{**step, "state": "committed"} for step in row["steps"]])
            self.notices["saga_committed"] += 1
        return error

    def abort(self, seat: str, body: Row, fault: str | None, now: float) -> str | None:
        row, error = self.enter(seat, body["saga_id"])
        if row is None or fault is not None:
            return error or fault
        if row["status"] == "open":
            self._close(row, seat, (body.get("reason") or "").strip() or None, now)
            self.notices[f"saga_{row['status']}"] += 1
            return None
        return self._gate(row, 0)

    def compensate(self, seat: str, body: Row, fault: str | None, now: float) -> str | None:
        row, error = self.enter(seat, body["saga_id"])
        if row is None or fault is not None:
            return error or fault
        name, pending = body["step_id"], row["pending_compensations"]
        step = next((item for item in row["steps"] if item["step_id"] == name), None)
        if step is None or seat not in (step["seat"], row["initiator"]):
            return "not_the_step_owner" if step is not None else "invalid_step_id" if _junk(name) else "unknown_step"
        if step["state"] == "compensated" or row["status"] != "compensating" or pending[0] != name:
            return "step_already_compensated" if step["state"] == "compensated" else "saga_not_compensating" if row["status"] != "compensating" else "compensation_out_of_order"
        steps = [{**item, "state": "compensated", "compensated_by": seat, "compensated_at": now} if item is step else item for item in row["steps"]]
        self._bump(row, steps=steps, pending_compensations=pending[1:], **({} if pending[1:] else {"status": "compensated", "closed_at": now}))
        self.notices["saga_compensated"] += not pending[1:]
        return None

    def snapshot(self) -> Row:
        locks = {step["resource"]: row["saga_id"] for row in self.rows.values() if row["status"] in ACTIVE for step in row["steps"]}
        return {"epoch": self.epoch, "sagas": [self.rows[name] for name in sorted(self.rows)], "locks": locks, "unannounced_expiries": []}

    def briefs(self) -> list[Row]:
        tails = ((row, {"participants": row["participants"], "step_count": len(row["steps"]), "reserved_by": sorted({step["seat"] for step in row["steps"]}), "pending_compensations": row["pending_compensations"]}) for _, row in sorted(self.rows.items()))
        return [{**{key: row[key] for key in BRIEF_KEYS}, **tail} for row, tail in tails]


def _pick(rng: random.Random, model: _SagaModel, status: str) -> Any:
    hot = sorted(name for name, row in model.rows.items() if row["status"] == status)
    if hot and rng.random() < 0.75:
        return rng.choice(hot)
    return rng.choice(sorted(model.rows)) if model.rows and rng.random() < 0.9 else rng.choice(("ghost", *JUNK_IDS))


def _saga_op(rng: random.Random, model: _SagaModel, phase: str) -> tuple[str, Row, str | None]:
    name = _pick(rng, model, "compensating" if phase == "compensate" else "open")
    row = model.rows.get(name) if isinstance(name, str) else None
    members = sorted({row["initiator"], *row["participants"]}) if row is not None else list(SEATS)
    seat, fence = rng.choice(members if rng.random() < 0.8 else SEATS), (row["fence_epoch"] if row is not None else 1) + rng.choice((0,) * 8 + (-1, 1))
    if phase == "begin":
        chosen = sorted(rng.sample(SEATS, rng.randint(1, 3))) if rng.random() < 0.8 else None
        body: Row = {"saga_id": f"s{len(model.rows)}" if rng.random() < 0.8 else name, "participants": chosen, "ttl_sec": rng.choice(TTLS), "meta": rng.choice(PAYLOADS)}
    elif phase == "reserve":
        taken, idle = ([step["step_id"] for step in row["steps"]], sorted(set(row["participants"]) - {step["seat"] for step in row["steps"]}) or row["participants"]) if row is not None else ([], [seat])
        seat = rng.choice(idle) if rng.random() < 0.8 else seat
        body = {"saga_id": name, "step_id": rng.choice(taken) if taken and rng.random() < 0.08 else f"k{len(taken)}", "resource": rng.choice(RESOURCES), "compensation_payload": rng.choice(PAYLOADS), "fence_epoch": fence}
    elif phase == "compensate":
        pending, ids = (row["pending_compensations"], [step["step_id"] for step in row["steps"]]) if row is not None else ([], [])
        body = {"saga_id": name, "step_id": pending[0] if pending and rng.random() < 0.6 else rng.choice((*ids, *ids, *ids, "ghost", "bad id", None))}
        owners = [step["seat"] for step in row["steps"] if step["step_id"] == body["step_id"]] + [row["initiator"]] if row is not None else [seat]
        seat = rng.choice(owners) if rng.random() < 0.75 else seat
    else:
        body = {"saga_id": name, "fence_epoch": fence} if phase == "commit" else {"saga_id": name, "reason": rng.choice(REASONS)}
    return seat, body, _spoil(rng, body, FAULTS[phase], seat, 0.3 if phase == "begin" else 0.1)


def _saga_step(ctx: _Ctx, rng: random.Random, model: _SagaModel, phase: str) -> None:
    now, step, (seat, other) = ctx.clock.now, f"saga_walk.{phase}", rng.sample(SEATS, 2)
    model.tick(now)
    if phase in ("list", "get", "spoof"):
        name = _pick(rng, model, "open")
        name = name if isinstance(name, str) and name and " " not in name else "ghost"
        want = "spoof_attempt_blocked" if phase == "spoof" else model.find(name)[1] if phase == "get" else None
        if phase == "spoof":
            status, out = ctx.world.dispatch(seat, "POST", "/sagas/abort", {"saga_id": name}, headers={"X-Actor": other})
        else:
            status, out = ctx.req(phase, seat, "GET", "/sagas" + (f"?saga_id={name}" if phase == "get" else ""))
    else:
        seat, body, fault = _saga_op(rng, model, phase)
        want = fault if fault == "unknown_field" else getattr(model, phase)(seat, body, fault, now)
        status, out = ctx.req(phase, seat, "POST", f"/sagas/{phase}", body)
    ok = status == 200 if want is None else status != 200 and out.get("error") == want
    ctx.run.require(step, "saga_reply_matches_model", ok, f"want={want} status={status} error={out.get('error')}")
    state, view, briefs = ctx.world.state_snapshot(), out.get("saga"), model.briefs()
    same = state["sagas"] == model.snapshot() and (view is None or view == model.rows.get(view["saga_id"])) and out.get("sagas", briefs) == briefs and ("step" not in out or out["step"] in out["saga"]["steps"])
    ctx.run.require(step, "saga_state_matches_model", same, f"epoch={state['sagas']['epoch']} model={model.epoch}")
    told = [{key: notice[key] for key in EXPIRY_KEYS} for notice in state["inbox"]["notices"] if notice["kind"] == EXPIRY_NOTICE_KIND]
    ctx.run.require(step, "expiry_noticed_once_in_deadline_order", told == model.expired, f"told={len(told)} expired={len(model.expired)}")


def _lifo(row: Row) -> bool:
    ids, states, pending = [item["step_id"] for item in row["steps"]], [item["state"] for item in row["steps"]], row["pending_compensations"]
    done, times = states.count("compensated"), [item["compensated_at"] for item in row["steps"] if item["compensated_at"] is not None]
    if row["status"] not in ("compensating", "compensated"):
        return not pending and done == 0 and len(set(states)) <= 1
    left = len(ids) - done
    return states == ["compensating"] * left + ["compensated"] * done and pending == ids[:left][::-1] and times == sorted(times, reverse=True) and (row["status"] == "compensated") == (left == 0)


def _saga_invariants(run: SimRun, step: str, snap: Row, memo: Row, now: float) -> None:
    rows, old = snap["sagas"], memo["rows"]
    pairs = [(old[row["saga_id"]], row) for row in rows if row["saga_id"] in old]
    run.require(step, "saga_transition_legal", all(before["status"] == row["status"] or (before["status"], row["status"]) in LEGAL or (before["status"], row["status"], row["expired"]) == ("open", "compensated", True) for before, row in pairs))
    run.require(step, "closed_saga_frozen", all(before == row for before, row in pairs if before["status"] not in ACTIVE))
    fresh = [row["fence_epoch"] for row in rows if row["saga_id"] not in old or row["fence_epoch"] != old[row["saga_id"]]["fence_epoch"]]
    fenced = all(row["fence_epoch"] >= before["fence_epoch"] and (row["fence_epoch"] > before["fence_epoch"]) == (row != before) for before, row in pairs)
    run.require(step, "fence_epochs_monotonic", fenced and len(set(fresh)) == len(fresh) and all(epoch > memo["max"] for epoch in fresh) and snap["epoch"] == max([memo["max"], *fresh]), f"fresh={fresh} max={memo['max']}")
    held = sorted({(item["resource"], row["saga_id"]) for row in rows if row["status"] in ACTIVE for item in row["steps"]})
    run.require(step, "resource_lock_exclusive", len({resource for resource, _ in held}) == len(held) and dict(held) == snap["locks"], str(held))
    run.require(step, "compensation_is_lifo", all(_lifo(row) for row in rows))
    run.require(step, "commit_needs_every_participant", all({item["seat"] for item in row["steps"]} == set(row["participants"]) for row in rows if row["status"] == "committed"))
    run.require(step, "open_saga_unexpired", all(now < row["deadline"] for row in rows if row["status"] == "open") and snap["unannounced_expiries"] == [])
    memo.update(rows={row["saga_id"]: row for row in rows}, max=snap["epoch"])


def _trigger(event: Row) -> tuple[str, str] | None:
    if event["status"] != 200 or "idem_replay" in event or event["kind"] not in ("sagas.commit", "sagas.abort", "sagas.compensate"):
        return None
    saga = event["response"]["saga"]
    return None if (event["kind"], saga["status"]) == ("sagas.compensate", "compensating") else (f"saga_{saga['status']}", saga["saga_id"])


def _audit(run: SimRun, step: str, events: Sequence[Row]) -> list[str]:
    fired = [(index, hit) for index, event in enumerate(events) if (hit := _trigger(event)) is not None]
    notices = [index for index, event in enumerate(events) if event["kind"] == "world.notice" and event["request"]["kind"] in NOTICE_KINDS]
    paired = notices == [index + 1 for index, _ in fired]
    for index, (kind, name) in fired if paired else ():
        source, notice = events[index], events[index + 1]
        paired = paired and notice["request"]["kind"] == kind and notice["request"]["text"].startswith(f"saga {name} ") and (notice["t"], notice["logical_tick"], notice["seat"]) == (source["t"], source["logical_tick"], None)
    run.require(step, "notice_follows_each_transition_once", paired, f"fired={[index for index, _ in fired]} notices={notices}")
    return [kind for _, (kind, _) in fired]


def _hold(ctx: _Ctx, phase: str, check: str, seat: str, saga: str, step: str, resource: str, fence: int, want: str | None = None) -> int:
    out = _expect(ctx, phase, check, seat, "/sagas/reserve", {"saga_id": saga, "step_id": step, "resource": resource, "compensation_payload": {"undo": step}, "fence_epoch": fence}, want)
    return fence if want is not None else out["saga"]["fence_epoch"]


def _fence_script(ctx: _Ctx, a: str, b: str, c: str, d: str) -> int:
    phase, commit = "fence", "/sagas/commit"
    f1 = _expect(ctx, phase, "saga_opens", d, "/sagas/begin", {"saga_id": "pay", "participants": [a, b], "ttl_sec": 60, "meta": {"goal": "transfer"}})["saga"]["fence_epoch"]
    _hold(ctx, phase, "outsider_reserve_refused", d, "pay", "debit", "db/users", f1, "not_a_saga_participant")
    _expect(ctx, phase, "outsider_commit_refused", c, commit, {"saga_id": "pay", "fence_epoch": f1}, "not_a_saga_member")
    f2 = _hold(ctx, phase, "first_step_reserved", a, "pay", "debit", "db/users", f1)
    _hold(ctx, phase, "stale_fence_refused", b, "pay", "credit", "db/orders", f1, "stale_fence_epoch")
    _hold(ctx, phase, "future_fence_refused", b, "pay", "credit", "db/orders", f2 + 5, "future_fence_epoch")
    _expect(ctx, phase, "incomplete_commit_refused", d, commit, {"saga_id": "pay", "fence_epoch": f2}, "saga_incomplete")
    f3 = _hold(ctx, phase, "second_step_reserved", b, "pay", "credit", "db/orders", f2)
    _hold(ctx, phase, "duplicate_step_refused", b, "pay", "credit", "db/audit", f3, "step_exists")
    f4 = _hold(ctx, phase, "own_resource_reentrant", b, "pay", "audit", "  db/users  ", f3)
    g1 = _expect(ctx, "lock", "rival_opens", c, "/sagas/begin", {"saga_id": "ship", "participants": [c]})["saga"]["fence_epoch"]
    _hold(ctx, "lock", "locked_resource_refused", c, "ship", "pick", "db/users", g1, "resource_locked")
    _expect(ctx, "lock", "stale_commit_refused", a, commit, {"saga_id": "pay", "fence_epoch": f3}, "stale_fence_epoch")
    done = _expect(ctx, "lock", "full_saga_commits", a, commit, {"saga_id": "pay", "fence_epoch": f4})["saga"]
    g2 = _hold(ctx, "lock", "released_resource_reserved", c, "ship", "pick", "db/users", g1)
    _hold(ctx, "lock", "committed_saga_refuses_reserve", a, "pay", "late", "db/late", done["fence_epoch"], "saga_not_open")
    _expect(ctx, "lock", "committed_saga_refuses_abort", a, "/sagas/abort", {"saga_id": "pay"}, "saga_not_open")
    _expect(ctx, "lock", "committed_saga_refuses_compensate", a, "/sagas/compensate", {"saga_id": "pay", "step_id": "debit"}, "saga_not_compensating")
    fenced = f1 < f2 < f3 < f4 < g1 < done["fence_epoch"] < g2 and done["status"] == "committed" and {step["state"] for step in done["steps"]} == {"committed"} and done["closed_at"] is not None
    ctx.run.require("saga_script.lock", "fence_epochs_strictly_increase", fenced, str([f1, f2, f3, f4, g1, done["fence_epoch"], g2]))
    ctx.run.require("saga_script.lock", "commit_releases_locks", ctx.world.state_snapshot()["sagas"]["locks"] == {"db/users": "ship"})
    return g2


def _expiry_script(ctx: _Ctx, seats: Sequence[str], rival_fence: int) -> None:
    (a, b, c, d), phase, detail = seats, "expiry", "/sagas?saga_id=trip"
    fence = _expect(ctx, phase, "saga_opens", d, "/sagas/begin", {"saga_id": "trip", "participants": [a, b], "ttl_sec": 5})["saga"]["fence_epoch"]
    for seat, step, resource in ((a, "flight", "air/seat"), (b, "hotel", "inn/room"), (a, "car", "lot/car")):
        fence = _hold(ctx, phase, "step_reserved", seat, "trip", step, resource, fence)
    ctx.clock.advance(5.0)
    _hold(ctx, phase, "expired_saga_keeps_locks", c, "ship", "grab", "inn/room", rival_fence, "resource_locked")
    view = _expect(ctx, phase, "detail_reads", c, detail, None)["saga"]
    lapsed = (view["status"], view["expired"], view["pending_compensations"], view["abort_reason"], view["aborted_by"]) == ("compensating", True, ["car", "hotel", "flight"], "ttl_expired", None)
    ctx.run.require("saga_script.expiry", "ttl_expiry_orders_compensation_lifo", lapsed and view["aborted_at"] == view["deadline"] and view["fence_epoch"] > fence, str(view["pending_compensations"]))
    _hold(ctx, phase, "expired_saga_refuses_reserve", a, "trip", "late", "db/late", view["fence_epoch"], "saga_expired")
    _expect(ctx, phase, "expired_saga_refuses_commit", a, "/sagas/commit", {"saga_id": "trip", "fence_epoch": view["fence_epoch"]}, "saga_expired")
    _expect(ctx, phase, "expired_saga_refuses_abort", a, "/sagas/abort", {"saga_id": "trip"}, "saga_expired")
    for who, step, want in UNDO_ORDER:
        _expect(ctx, phase, f"compensate_{want or 'accepted'}", seats[who], "/sagas/compensate", {"saga_id": "trip", "step_id": step}, want)
    final = _expect(ctx, phase, "detail_reads", c, detail, None)["saga"]
    undone = (final["status"], final["pending_compensations"], [step["compensated_by"] for step in final["steps"]]) == ("compensated", [], [a, d, a]) and final["closed_at"] is not None
    ctx.run.require("saga_script.expiry", "initiator_and_owners_compensate_in_reverse", undone, str(final["status"]))
    _hold(ctx, phase, "compensated_saga_releases_locks", c, "ship", "grab", "inn/room", rival_fence)


def _abort_script(ctx: _Ctx, root: Path, a: str, b: str) -> None:
    run, begin, abort = ctx.run, "/sagas/begin", "/sagas/abort"
    _expect(ctx, "abort", "saga_opens", a, begin, {"saga_id": "void", "participants": [a, b]})
    void = _expect(ctx, "abort", "empty_saga_aborts", b, abort, {"saga_id": "void", "reason": "  no need  "})["saga"]
    _hold(ctx, "abort", "step_reserved", a, "undo", "one", "x/1", _expect(ctx, "abort", "saga_opens", a, begin, {"saga_id": "undo", "participants": [a, b]})["saga"]["fence_epoch"])
    undo = _expect(ctx, "abort", "reserved_saga_compensates", b, abort, {"saga_id": "undo"})["saga"]
    _expect(ctx, "abort", "second_abort_refused", a, abort, {"saga_id": "undo"}, "saga_not_open")
    shaped = (void["status"], void["abort_reason"], void["aborted_by"], void["pending_compensations"]) == ("aborted", "no need", b, []) and void["closed_at"] is not None
    run.require("saga_script.abort", "abort_picks_terminal_state", shaped and (undo["status"], undo["abort_reason"], undo["pending_compensations"], undo["closed_at"]) == ("compensating", None, ["one"], None), f"{void['status']} {undo['status']}")
    _hold(ctx, "lapse", "step_reserved", a, "lapse", "tick", "x/2", _expect(ctx, "lapse", "saga_opens", a, begin, {"saga_id": "lapse", "participants": [a], "ttl_sec": 1})["saga"]["fence_epoch"])
    ctx.clock.advance(2.0)
    denied, snap = ctx.world.handle("POST", abort, "not-a-token", {"saga_id": "lapse"}, "10.0.0.2")[0], ctx.world.state_snapshot()
    waiting = denied == 401 and [record["saga_id"] for record in snap["sagas"]["unannounced_expiries"]] == ["lapse"] and all(notice.get("saga_id") != "lapse" for notice in snap["inbox"]["notices"])
    run.require("saga_script.lapse", "expiry_waits_for_a_seat_request", waiting, f"denied={denied}")
    _restart_check(run, "saga_script.lapse", root, ctx.world)
    last = _expect(ctx, "lapse", "notices_read", b, "/notices?since=0", None)["notices"][-1]
    told = (last["kind"], last.get("saga_id"), last.get("saga_status"), last.get("pending_compensations")) == (EXPIRY_NOTICE_KIND, "lapse", "compensating", ["tick"])
    run.require("saga_script.lapse", "expiry_noticed_on_next_seat_request", told and ctx.world.state_snapshot()["sagas"]["unannounced_expiries"] == [], str(last)[:200])
    fence = _expect(ctx, "capacity", "saga_opens", a, begin, {"saga_id": "wide", "participants": [a]})["saga"]["fence_epoch"]
    for index in range(MAX_STEPS):
        fence = _hold(ctx, "capacity", "step_fits_capacity", a, "wide", f"n{index}", f"wide/{index}", fence)
    _hold(ctx, "capacity", "over_step_limit_refused", a, "wide", "over", "wide/over", fence, "saga_step_limit")
    for index in range(MAX_SAGAS - len(ctx.world.state_snapshot()["sagas"]["sagas"])):
        _expect(ctx, "capacity", "saga_fits_capacity", a, begin, {"saga_id": f"cap-{index}", "participants": [a]})
    _expect(ctx, "capacity", "over_capacity_refused", a, begin, {"saga_id": "cap-over"}, "saga_table_full")
    ledger, deep = SagaLedger(SEATS), {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}
    ledger.begin(a, "deep", None, None, None, 1.0)
    try:
        ledger.reserve(a, "deep", "one", "x/3", deep, 1, 2.0)
        error = None
    except Reject as refusal:
        error = refusal.body["error"]
    run.require("saga_script.capacity", "deep_payload_refused", error == "invalid_compensation_payload" and ledger.snapshot(2.0)["locks"] == {}, str(error))


def _saga_script(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, seats = _Ctx(run, root, "saga_script"), rng.sample(SEATS, 4)
    _expiry_script(ctx, seats, _fence_script(ctx, *seats))
    _abort_script(ctx, root, seats[0], seats[1])
    kinds = _audit(run, "saga_script.notices", ctx.check_log("saga_script.notices"))
    seen = [notice["kind"] for notice in _expect(ctx, "notices", "notices_read", seats[3], "/notices?since=0", None)["notices"]]
    want = ["saga_committed", EXPIRY_NOTICE_KIND, "saga_compensated", "saga_aborted", "saga_compensating", EXPIRY_NOTICE_KIND]
    run.require("saga_script.notices", "transition_notices_reach_seats", seen == want and kinds == [kind for kind in want if kind != EXPIRY_NOTICE_KIND], f"kinds={kinds} seen={seen}")
    ctx.finish()


def _saga_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, model, memo = _Ctx(run, root, "saga_walk"), _SagaModel(), {"rows": {}, "max": 0}
    for _ in range(rng.randint(150, 190)):
        phase = rng.choices(tuple(PHASES), weights=tuple(PHASES.values()))[0]
        ctx.clock.advance(rng.choice(DTS))
        _saga_step(ctx, rng, model, phase)
        _saga_invariants(run, f"saga_walk.{phase}", ctx.world.state_snapshot()["sagas"], memo, ctx.world.last_t)
    kinds = _audit(run, "saga_walk.notices", ctx.check_log("saga_walk.notices"))
    run.require("saga_walk.notices", "one_notice_per_transition", Counter(kinds) == model.notices, f"kinds={sorted(Counter(kinds).items())} model={sorted(model.notices.items())}")
    ctx.finish()
    _saga_script(run, rng, root)


def _wal_op(rng: random.Random, rows: Sequence[Row], intent: str, noisy: bool) -> tuple[str, str, Row | None]:
    status, stray, skew = "compensating" if intent == "compensate" else "open", rng.choice(SEATS) if noisy and rng.random() < 0.15 else None, int(noisy and rng.random() < 0.15)
    ready = [row for row in rows if row["status"] == status and (intent != "commit" or {step["seat"] for step in row["steps"]} == set(row["participants"]))]
    row = rng.choice(ready or [row for row in rows if row["status"] == status] or list(rows)) if rows else None
    if intent == "begin" or row is None:
        name = row["saga_id"] if row is not None and noisy and rng.random() < 0.15 else f"w{len(rows)}"
        return rng.choice(SEATS), "/sagas/begin", {"saga_id": name, "participants": sorted(rng.sample(SEATS, 2)), "ttl_sec": rng.choice((6, 90)) if noisy else 90}
    name, steps, fence = row["saga_id"], row["steps"], row["fence_epoch"] - skew
    if intent == "reserve":
        idle = sorted(set(row["participants"]) - {step["seat"] for step in steps}) or row["participants"]
        return stray or rng.choice(idle), "/sagas/reserve", {"saga_id": name, "step_id": f"k{len(steps)}", "resource": rng.choice(RESOURCES[:5]), "compensation_payload": {"undo": len(steps)}, "fence_epoch": fence}
    if intent in ("commit", "abort"):
        return (stray or rng.choice(row["participants"]), "/sagas/commit", {"saga_id": name, "fence_epoch": fence}) if intent == "commit" else (stray or row["initiator"], "/sagas/abort", {"saga_id": name, "reason": "wal"})
    if intent == "compensate":
        pending = row["pending_compensations"]
        step_id = pending[skew % len(pending)] if pending else "k0"
        return stray or next((step["seat"] for step in steps if step["step_id"] == step_id), row["initiator"]), "/sagas/compensate", {"saga_id": name, "step_id": step_id}
    return rng.choice(SEATS), "/sagas" + (f"?saga_id={name}" if intent == "get" else ""), None


def _wal_drive(run: SimRun, root: Path, name: str, seed: int) -> tuple[CoordWorld, list[Any]]:
    rng, clock, step, counts, trail = random.Random(seed), VirtualClock(), f"saga_wal.{name}", Counter[str](), list[int]()
    world, intents = make_world(root, name, clock, config=SAGA_CONFIG), [*WAL_PREFIX, *rng.choices(tuple(WAL_MIX), weights=tuple(WAL_MIX.values()), k=rng.randint(60, 80))]
    checkpoints = {*rng.sample(range(len(intents)), 4), len(intents) - 1}
    last: Keyed | None = None
    for index, intent in enumerate(intents):
        noisy, again = index >= len(WAL_PREFIX), intent in ("repeat", "conflict") and last is not None
        clock.advance(rng.choice(WAL_DTS) if noisy else 1.0)
        if again and last is not None:
            seat, path, body, key = last[0], last[1], (last[2] if intent == "repeat" else {**last[2], "saga_id": "other"}), last[3]
        else:
            seat, path, body = _wal_op(rng, world.state_snapshot()["sagas"]["sagas"], intent, noisy)
            key = f"key-{index}" if body is not None and (not noisy or rng.random() < 0.5) else None
        status, out = 0, dict[str, Any]()
        for _ in range(SAGA_CONFIG.rate_capacity + 4 if intent == "burst" else 1):
            status, out = world.dispatch(seat, "GET" if body is None else "POST", path, body, headers=None if key is None else {IDEMPOTENCY_HEADER: key})
            counts["limited"] += status == 429
        trail.append(status)
        run.require(step, "no_server_error", status not in (500, 507), f"{path} status={status} error={out.get('error')}")
        if again and last is not None and status != 429:
            counts[intent] += 1
            exact = (status, out) == last[4:] if intent == "repeat" else (status, out.get("error")) == (409, "idempotency_key_conflict")
            run.require(step, "idempotent_replay_same_response" if intent == "repeat" else "idempotency_key_conflict_refused", exact, f"{path} status={status}")
        elif key is not None and body is not None and 200 <= status < 300:
            last = (seat, path, body, key, status, out)
        if index in checkpoints:
            _restart_check(run, step, root, world)
    run.require(step, "script_covers_faults", counts["limited"] > 0 and counts["repeat"] >= 2 and counts["conflict"] >= 1, str(sorted(counts.items())))
    return world, [trail, sorted(counts.items())]


def _overflow_tail(run: SimRun, rng: random.Random, root: Path) -> None:
    step, (a, b), verb, both = "saga_wal.overflow", rng.sample(SEATS, 2), rng.choice(("commit", "abort")), {"db/orders": "tight", "db/users": "tight"}
    ends = {"commit": ("committed", {}, "saga_committed"), "abort": ("compensating", both, "saga_compensating")}[verb]
    script = (
        (a, "/sagas/begin", {"saga_id": "tight", "participants": [a, b]}), (a, "/sagas/reserve", {"saga_id": "tight", "step_id": "one", "resource": "db/users", "compensation_payload": {"undo": "u" * 200}, "fence_epoch": 1}),
        (b, "/sagas/reserve", {"saga_id": "tight", "step_id": "two", "resource": "db/orders", "compensation_payload": {"undo": "v" * 200}, "fence_epoch": 2}),
        (b, f"/sagas/{verb}", {"saga_id": "tight", "fence_epoch": 3} if verb == "commit" else {"saga_id": "tight", "reason": "overflow"}),
    )
    roomy, _, sizes = _capped_run(root, "roomy", script, None)
    kinds = ["sagas.begin", "sagas.reserve", "sagas.reserve", f"sagas.{verb}"]
    assert roomy.events_path is not None and [event["kind"] for event in roomy.events] == [*kinds, "world.notice"] and roomy.events[4]["request"]["kind"] == ends[2] and sizes[3] > MIN_EVENT_BYTES + 8
    done = sum(sizes[:4])
    tight, status, _ = _capped_run(root, "tight", script, rng.randrange(done, roomy.log_bytes))
    assert tight.events_path is not None
    data, snap = tight.events_path.read_bytes(), tight.state_snapshot()
    kept = status == 200 and not tight.log_intact and [event["kind"] for event in tight.events] == [*kinds, "world.overflow"] and (snap["sagas"]["sagas"][0]["status"], snap["sagas"]["locks"]) == ends[:2]
    run.require(step, "notice_overflow_fails_closed", kept and snap["inbox"]["notices"] == [] and data[:done] == roomy.events_path.read_bytes()[:done], f"verb={verb} status={status}")
    run.require(step, "overflowed_world_refuses", tight.dispatch(a, "POST", "/sagas/begin", {"saga_id": "next"})[0] == 507)
    for mode, cut in (("whole", len(data)), ("before_marker", done)):
        path = root / f"overflow_{mode}.jsonl"
        twin = _recovered(path, data[:cut], tight)
        run.require(f"{step}_{mode}", "overflow_recovery_exact", path.read_bytes() == data and twin.state_snapshot() == snap and not twin.log_intact, f"kept={len(path.read_bytes())} want={len(data)}")
    short, status, _ = _capped_run(root, "short", script, done - 1 - rng.randrange(8))
    assert short.events_path is not None
    snap, saga = short.state_snapshot(), short.state_snapshot()["sagas"]["sagas"][0]
    rolled = (status, [event["kind"] for event in short.events], snap["inbox"]["notices"]) == (507, [*kinds[:3], "world.overflow"], []) and (saga["status"], saga["fence_epoch"], snap["sagas"]["epoch"], snap["sagas"]["locks"]) == ("open", 3, 3, both)
    rolled = rolled and [item["state"] for item in saga["steps"]] == ["reserved", "reserved"] and (saga["closed_at"], saga["aborted_at"], saga["pending_compensations"]) == (None, None, [])
    run.require(step, "transition_overflow_rolls_back", rolled and _recovered(root / "overflow_short.jsonl", short.events_path.read_bytes(), short).state_snapshot() == snap, f"verb={verb} status={status}")


def _saga_wal(run: SimRun, rng: random.Random, root: Path) -> None:
    step, seed = "saga_wal", rng.getrandbits(64)
    (world, trail), (echo, again) = _wal_drive(run, root, "live", seed), _wal_drive(run, root, "echo", seed)
    assert world.events_path is not None and echo.events_path is not None
    data = world.events_path.read_bytes()
    run.require(step, "same_seed_same_log_bytes", data == echo.events_path.read_bytes() and trail == again and world.state_digest() == echo.state_digest(), f"live={len(data)} echo={echo.log_bytes}")
    events = parse_events_jsonl(data)
    kinds, told = _audit(run, step, events), [notice["kind"] for notice in world.state_snapshot()["inbox"]["notices"] if notice["kind"] in NOTICE_KINDS]
    run.require(step, "replay_emits_no_second_notice", kinds[:3] == ["saga_committed", "saga_compensating", "saga_compensated"] and kinds == told, str(kinds))
    _crash_tail(run, rng, root, world, events, step)
    _overflow_tail(run, rng, root)
    run.note(["saga_wal", trail, kinds, world.state_digest()])


def _saga_export(run: SimRun, rng: random.Random, root: Path) -> None:
    name, step, base = "saga_export", "saga_export.export", f"system/{SERVICE}/"
    world, clock, secrets = _world(rng, root)
    (a, b, c), (saga, rival), leak = rng.sample(world.seats, 3), rng.sample(list(world.tokens), 2), secrets[-1]
    script: tuple[tuple[str, str, Row | None, int], ...] = (
        (a, "/msg", {"text": f"saga {saga} starts"}, 200), (a, "/sagas/begin", {"saga_id": saga, "participants": [a, b], "ttl_sec": 90, "meta": {"note": leak}}, 200),
        (a, "/sagas/reserve", {"saga_id": saga, "step_id": "one", "resource": f"db/{leak}", "compensation_payload": {"undo": leak}, "fence_epoch": 1}, 200),
        (b, "/sagas/reserve", {"saga_id": saga, "step_id": "two", "resource": f"db/{rival}", "fence_epoch": 2}, 200), (c, "/sagas/begin", {"saga_id": rival, "participants": [c]}, 200),
        (c, "/sagas/reserve", {"saga_id": rival, "step_id": "one", "resource": f"db/{leak}", "fence_epoch": 4}, 409), (c, "/sagas/commit", {"saga_id": saga, "fence_epoch": 3}, 403),
        (b, "/sagas/commit", {"saga_id": saga, "fence_epoch": 3}, 200), (c, "/sagas/reserve", {"saga_id": rival, "step_id": "one", "resource": f"db/{leak}", "fence_epoch": 4}, 200),
        (c, "/sagas/abort", {"saga_id": rival, "reason": f"leaks {leak}"}, 200), (c, "/sagas/compensate", {"saga_id": f"no-{rival}", "step_id": "one"}, 404),
        (c, "/sagas/compensate", {"saga_id": rival, "step_id": "one"}, 200), (a, "/sagas", None, 200), (b, f"/sagas?saga_id={rival}", None, 200),
    )
    for seat, path, body, want in script:
        clock.advance(0.5)
        status, reply = world.dispatch(seat, "GET" if body is None else "POST", path, body)
        run.require(f"{name}.walk", "walk_status_expected", status == want, f"{path} status={status} want={want} error={reply.get('error')}")
    before = (world.seq, world.state_digest())
    out = [export_agent_system_bundle(world, root / tag, service_name=SERVICE, system_name=SYSTEM, extra_secrets=secrets[-1:]) for tag in ("trial", "again")]
    tree, logged = _tree(root / "trial"), [event for event in world.events if event["kind"].startswith("sagas")]
    manifest = json.loads(tree[f"{base}manifest.json"])
    rows = {leaf: [json.loads(line) for line in tree[f"{base}{leaf}.jsonl"].decode("utf-8").splitlines()] for leaf in ("commands", "messages")}
    run.require(step, "bundle_bytes_identical", bool(tree) and tree == _tree(root / "again") and out[0] == out[1])
    exported = [(row["seq"], row["kind"], row["seat"], row["status"], row["args"]) for row in rows["commands"]] == [(event["seq"], event["kind"], event["seat"], event["status"], [event["method"], event["kind"]]) for event in logged]
    run.require(step, "saga_events_export_as_commands", exported and len(logged) == len(script) - 1 and manifest["event_counts"] == {"commands": len(logged), "messages": 3, "posts": 1, "skipped": 0}, str(manifest["event_counts"]))
    targets = [row["target"] for row in rows["commands"]]
    run.require(step, "saga_targets_redacted", targets.count(None) == 1 and all(target is None or REDACTED in target for target in targets), str(targets))
    noticed = [row["target"] for row in rows["messages"]] == ["saga_committed", "saga_compensating", "saga_compensated"] and all((row["kind"], row["seat"], row["ok"]) == ("world.notice", "system", True) and REDACTED in row["text"] for row in rows["messages"])
    run.require(step, "transition_notices_export_as_messages", noticed, str([row["target"] for row in rows["messages"]]))
    run.require(step, "secrets_reach_the_log", all(_holds(world.events, [secret]) for secret in (saga, rival, leak)))
    run.require(step, "no_secret_in_any_file", not (leaks := _leaks(tree, secrets)), str(leaks))
    run.require(step, "export_reads_only", before == (world.seq, world.state_digest()) and manifest["world_state_digest"] == f"sha256:{before[1]}")
    _check_load(run, f"{name}.load", world, root / "trial", secrets, {})
    run.note([name, len(world.events), manifest["event_counts"], sorted(out[0]["files"].items())])


def _saga_client(port: int, seat: str, token: str, gate: threading.Barrier, replies: list[tuple[str, int, Any]]) -> None:
    def call(label: str, verb: str, body: Row) -> Row:
        status, out = _http_json(port, token, "POST", f"/sagas/{verb}", {"saga_id": f"saga-{seat}", **body})
        replies.append((label, status, out.get("error")))
        return out

    try:
        gate.wait()
        fence = call("begin", "begin", {"participants": [seat], "ttl_sec": 600})["saga"]["fence_epoch"]
        fence = call("own", "reserve", {"step_id": "own", "resource": f"res/{seat}", "fence_epoch": fence})["saga"]["fence_epoch"]
        gate.wait()
        won = "saga" in call("shared", "reserve", {"step_id": "shared", "resource": "res/shared", "fence_epoch": fence})
        call("stale", "commit", {"fence_epoch": fence - 1})
        gate.wait()
        call("abort", "abort", {"reason": "http"})
        for step in ("own", "shared", "own") if won else ("own",):
            call("undo", "compensate", {"step_id": step})
    except (OSError, ValueError, KeyError, AttributeError, threading.BrokenBarrierError, http.client.HTTPException) as exc:
        replies.append(("error", 0, type(exc).__name__))


def _saga_http(run: SimRun, rng: random.Random, root: Path) -> None:
    step, (world, _, _) = "saga_http.serve", _world(rng, root)
    seats, tokens = list(world.seats), {seat: rng.choice(sorted(token for token, owner in world.tokens.items() if owner == seat)) for seat in world.seats}
    replies = {seat: list[tuple[str, int, Any]]() for seat in seats}

    def spawn(port: int, gate: threading.Barrier) -> list[threading.Thread]:
        return [threading.Thread(target=_saga_client, args=(port, seat, tokens[seat], gate, replies[seat]), daemon=True) for seat in seats]

    closed, clean = _serve_clients(world, spawn, lambda: _restart_check(run, step, root, world))
    tally = Counter(f"{label}:{status}:{flag}" for seat in seats for label, status, flag in replies[seat])
    run.require(step, "concurrent_replies_exact", dict(tally) == HTTP_TALLY, str(sorted(tally.items()))[:380])
    run.require(step, "server_stopped_clean", clean, str(closed)[:200])
    kinds, snap = _audit(run, step, world.events), world.state_snapshot()["sagas"]
    settled = [(row["status"], row["pending_compensations"]) for row in snap["sagas"]] == [("compensated", [])] * len(seats) and snap["locks"] == {} and sorted(len(row["steps"]) for row in snap["sagas"]) == [1, 1, 2]
    run.require(step, "one_lock_winner_then_all_compensate", settled and sorted(kinds) == ["saga_compensated"] * 3 + ["saga_compensating"] * 3 and len(world.events) == 27, f"events={len(world.events)} kinds={kinds}")
    run.note(["saga_http", sorted(tally.items()), sorted(Counter(event["kind"] for event in world.events).items())])


SAGA_SCENARIOS: tuple[tuple[str, Scenario], ...] = (("saga_walk", _saga_walk), ("saga_wal", _saga_wal), ("saga_export", _saga_export), ("saga_http", _saga_http))

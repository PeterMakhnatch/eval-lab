from __future__ import annotations

import http.client
import json
import random
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ._sim_faults import SEATS, Scenario, SimRun, make_world
from ._sim_rfc4299 import (
    HTTP_TIMEOUT_SEC,
    SERVICE,
    SYSTEM,
    _check_load,
    _holds,
    _leaks,
    _sha,
    _tree,
    _world,
)
from ._sim_walks import _Ctx, _monotonic
from .barriers import MAX_BARRIERS, MAX_REVIEWS, NOTICE_KINDS
from .codec import parse_events_jsonl
from .idempotency import IDEMPOTENCY_HEADER
from .rfc4299 import REDACTED, export_agent_system_bundle
from .server import MIN_EVENT_BYTES, CoordConfig, CoordWorld, close_world, make_server
from .shakeout import VirtualClock

Fault = tuple[str, Any, str]
Op = tuple[float, str, str, dict[str, Any] | None, str | None]
Row = dict[str, Any]
BARRIER_IDS, REVIEW_IDS = tuple(f"b{index}" for index in range(12)), tuple(f"r{index}" for index in range(5))
JUNK_IDS: tuple[Any, ...] = ("bad id", "", "x" * 65, 7, None)
TTLS, DTS, WAL_DTS, SELF = (None, 1, 5, 30.5, 4000), (0.0, 0.25, 0.5, 2.0, 12.0), (0.01, 0.2, 1.0, 3.0), "<self>"
GATE_CONFIG = CoordConfig(rate_capacity=6, rate_refill_per_sec=2.0, rate_window_sec=3.0)
GATE_PATHS = ("/barriers/create", "/barriers/arrive", "/barriers/arrive", "/reviews/open", "/reviews/vote", "/reviews/vote", "/reviews/revise", "/barriers", "/reviews")
CREATE_FAULTS: tuple[Fault, ...] = (
    ("barrier_id", "bad id", "invalid_barrier_id"), ("barrier_id", 7, "invalid_barrier_id"), ("barrier_id", "x" * 65, "invalid_barrier_id"),
    ("required_seats", [], "invalid_required_seats"), ("required_seats", ["zz"], "invalid_required_seats"), ("required_seats", ["a1", "a1"], "invalid_required_seats"), ("required_seats", "a1", "invalid_required_seats"),
    ("quorum", 0, "invalid_quorum"), ("quorum", 9, "invalid_quorum"), ("quorum", "2", "invalid_quorum"), ("quorum", True, "invalid_quorum"),
    ("ttl_sec", 0, "invalid_ttl"), ("ttl_sec", -3, "invalid_ttl"), ("ttl_sec", "x", "invalid_ttl"), ("ttl_sec", True, "invalid_ttl"), ("actor", "a2", "unknown_field"),
)
OPEN_FAULTS: tuple[Fault, ...] = (
    ("review_id", "bad id", "invalid_review_id"), ("review_id", None, "invalid_review_id"), ("artifact_id", "", "invalid_artifact_id"), ("artifact_id", 7, "invalid_artifact_id"), ("artifact_id", "x" * 257, "invalid_artifact_id"),
    ("digest", "has space", "invalid_digest"), ("digest", 5, "invalid_digest"), ("digest", "d" * 129, "invalid_digest"),
    ("eligible_reviewers", [], "invalid_eligible_reviewers"), ("eligible_reviewers", ["zz"], "invalid_eligible_reviewers"), ("eligible_reviewers", "a1", "invalid_eligible_reviewers"), ("eligible_reviewers", SELF, "self_approval_forbidden"),
    ("min_approvals", 0, "invalid_min_approvals"), ("min_approvals", 9, "invalid_min_approvals"), ("min_approvals", "1", "invalid_min_approvals"), ("min_approvals", True, "invalid_min_approvals"), ("author", "a2", "unknown_field"),
)
VOTE_FAULTS: tuple[Fault, ...] = (
    ("decision", "lgtm", "invalid_decision"), ("decision", None, "invalid_decision"), ("decision", ["approve"], "invalid_decision"), ("revision", "1", "invalid_revision"), ("revision", None, "invalid_revision"),
    ("revision", True, "invalid_revision"), ("note", 7, "invalid_note"), ("note", "n" * 501, "invalid_note"), ("reviewer", "a2", "unknown_field"),
)
REVISE_FAULTS: tuple[Fault, ...] = (("digest", "has space", "invalid_digest"), ("digest", 5, "invalid_digest"), ("digest", "d" * 129, "invalid_digest"), ("author", "a2", "unknown_field"))


def _junk(name: Any) -> bool:
    return not isinstance(name, str) or not name or " " in name or len(name) > 64


def _ballot(review: Any, decision: str, revision: int, note: str | None = None) -> Row:
    return {"review_id": review, "decision": decision, "revision": revision} | ({} if note is None else {"note": note})


def _spoil(rng: random.Random, body: Row, faults: tuple[Fault, ...], seat: str, rate: float = 0.3) -> str | None:
    if rng.random() >= rate:
        return None
    field, value, error = rng.choice(faults)
    body[field] = [seat, next(other for other in SEATS if other != seat)] if value == SELF else value
    return error


def _expect(ctx: _Ctx, phase: str, check: str, seat: str, path: str, body: Any, want: str | None = None, **flags: Any) -> Row:
    status, out = ctx.req(phase, seat, "GET" if body is None else "POST", path, body)
    ok = status == 200 and all(out.get(key) == value for key, value in flags.items()) if want is None else status != 200 and out.get("error") == want
    ctx.run.require(f"{ctx.name}.{phase}", check, ok, f"want={want} status={status} error={out.get('error')} flags={[out.get(key) for key in flags]}")
    return out


def _trigger(event: Row) -> tuple[str, str] | None:
    out = event["response"]
    if event["status"] != 200 or "idem_replay" in event:
        return None
    if event["kind"] == "barriers.arrive" and out["released_now"]:
        return "barrier_released", out["barrier"]["barrier_id"]
    if event["kind"] == "reviews.vote" and out["status_changed"] and out["review"]["status"] != "pending":
        return f"review_{out['review']['status']}", out["review"]["review_id"]
    return None


def _audit_notices(run: SimRun, step: str, events: Sequence[Row]) -> list[str]:
    fired = [(index, hit) for index, event in enumerate(events) if (hit := _trigger(event)) is not None]
    notices = [index for index, event in enumerate(events) if event["kind"] == "world.notice" and event["request"]["kind"] in NOTICE_KINDS]
    paired = notices == [index + 1 for index, _ in fired]
    for index, (kind, name) in fired if paired else ():
        source, notice = events[index], events[index + 1]
        paired = paired and notice["request"]["kind"] == kind and f" {name} " in notice["request"]["text"] and (notice["t"], notice["logical_tick"], notice["seat"]) == (source["t"], source["logical_tick"], None)
    run.require(step, "notice_follows_each_transition_once", paired, f"fired={[index for index, _ in fired]} notices={notices}")
    return [kind for _, (kind, _) in fired]


class _BarrierModel:
    def __init__(self) -> None:
        self.rows, self.epoch = dict[str, Row](), 0

    def tick(self, now: float) -> None:
        for row in self.rows.values():
            row["state"] = "expired" if row["state"] == "open" and now >= row["expires_at"] else row["state"]

    def create(self, seat: str, body: Row, now: float) -> str | None:
        name, required, raw = body["barrier_id"], sorted(body.get("required_seats") or SEATS), body.get("ttl_sec")
        if name in self.rows:
            return "barrier_exists"
        self.epoch, ttl = self.epoch + 1, 300.0 if raw is None else round(min(3600.0, max(1.0, float(raw))), 6)
        self.rows[name] = {
            "barrier_id": name, "creator": seat, "required_seats": required, "quorum": body.get("quorum") or len(required), "ttl_sec": ttl, "created_at": now,
            "expires_at": round(now + ttl, 6), "state": "open", "epoch": self.epoch, "arrived": [], "release_epoch": None, "released_at": None,
        }
        return None

    def arrive(self, seat: str, name: Any, now: float) -> tuple[str | None, dict[str, bool]]:
        row = self.rows.get(name) if isinstance(name, str) else None
        if row is None:
            return ("invalid_barrier_id" if _junk(name) else "unknown_barrier"), {}
        if seat not in row["required_seats"] or row["state"] == "expired":
            return ("barrier_expired" if seat in row["required_seats"] else "not_a_barrier_member"), {}
        flags = {"already_arrived": seat in row["arrived"], "released_now": False}
        row["arrived"] = sorted({*row["arrived"], seat})
        if row["state"] == "open" and len(row["arrived"]) >= row["quorum"]:
            self.epoch, flags["released_now"] = self.epoch + 1, True
            row.update(state="released", release_epoch=self.epoch, released_at=now)
        return None, flags

    def snapshot(self) -> Row:
        return {"epoch": self.epoch, "barriers": [dict(self.rows[name]) for name in sorted(self.rows)]}


def _barrier_step(ctx: _Ctx, rng: random.Random, model: _BarrierModel, phase: str) -> None:
    (seat, other), step, now, flags = rng.sample(SEATS, 2), f"barrier_walk.{phase}", ctx.clock.now, dict[str, bool]()
    model.tick(now)
    want: str | None = None
    if phase == "create":
        required = sorted(rng.sample(SEATS, rng.randint(1, len(SEATS)))) if rng.random() < 0.7 else None
        body: Row = {"barrier_id": rng.choice(BARRIER_IDS), "required_seats": required, "quorum": rng.choice((None, rng.randint(1, len(required or SEATS)))), "ttl_sec": rng.choice(TTLS)}
        want = _spoil(rng, body, CREATE_FAULTS, seat) or model.create(seat, body, now)
        status, out = ctx.req(phase, seat, "POST", "/barriers/create", body)
    elif phase == "arrive":
        name = rng.choice(sorted(model.rows)) if model.rows and rng.random() < 0.8 else rng.choice((*BARRIER_IDS, "ghost", *JUNK_IDS))
        want, flags = model.arrive(seat, name, now)
        status, out = ctx.req(phase, seat, "POST", "/barriers/arrive", {"barrier_id": name})
    elif phase == "spoof":
        want, by_header = "spoof_attempt_blocked", rng.random() < 0.5
        forged = {"barrier_id": rng.choice(BARRIER_IDS)} | ({} if by_header else {rng.choice(("seat", "from", "sender")): other})
        status, out = ctx.world.dispatch(seat, "POST", "/barriers/arrive", forged, headers={"X-Actor": other} if by_header else None)
    else:
        status, out = ctx.req(phase, seat, "GET", "/barriers")
    ok = status == 200 and all(out.get(key) == value for key, value in flags.items()) if want is None else status != 200 and out.get("error") == want
    ctx.run.require(step, "barrier_reply_matches_model", ok, f"want={want} status={status} error={out.get('error')}")
    snap, view = ctx.world.state_snapshot()["barriers"], out.get("barrier")
    same = snap == model.snapshot() and out.get("barriers", snap["barriers"]) == snap["barriers"] and (view is None or view == model.rows.get(view["barrier_id"]))
    ctx.run.require(step, "barrier_state_matches_model", same, f"epoch={snap['epoch']} model={model.epoch}")


def _barrier_invariants(run: SimRun, step: str, rows: Sequence[Row], memo: Row, states: dict[str, str]) -> None:
    run.require(step, "barrier_transition_legal", all(states.get(row["barrier_id"], "open") in ("open", row["state"]) for row in rows), str(states))
    shape = all((row["state"] == "released") == (row["release_epoch"] is not None) == (len(row["arrived"]) >= row["quorum"]) and set(row["arrived"]) <= set(row["required_seats"]) for row in rows)
    run.require(step, "barrier_release_needs_quorum", shape and all(row["release_epoch"] is None or row["release_epoch"] > row["epoch"] for row in rows))
    _monotonic(run, step, "barrier_epochs_monotonic", memo, [epoch for row in rows for epoch in (row["epoch"], row["release_epoch"]) if epoch is not None])
    states.update({row["barrier_id"]: row["state"] for row in rows})


def _barrier_script(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, (a, b, c, d), arrive, make = _Ctx(run, root, "barrier_script"), rng.sample(SEATS, 4), "/barriers/arrive", "/barriers/create"
    made = _expect(ctx, "quorum", "barrier_opens", d, make, {"barrier_id": "p1", "required_seats": [a, b, c], "quorum": 2})["barrier"]
    _expect(ctx, "quorum", "non_member_refused", d, arrive, {"barrier_id": "p1"}, "not_a_barrier_member")
    _expect(ctx, "quorum", "first_arrival_waits", a, arrive, {"barrier_id": "p1"}, already_arrived=False, released_now=False)
    again = _expect(ctx, "quorum", "duplicate_arrival_idempotent", a, arrive, {"barrier_id": "p1"}, already_arrived=True, released_now=False)["barrier"]
    first = _expect(ctx, "quorum", "quorum_releases", b, arrive, {"barrier_id": "p1"}, already_arrived=False, released_now=True)["barrier"]
    late = _expect(ctx, "quorum", "late_arrival_passes", c, arrive, {"barrier_id": "p1"}, already_arrived=False, released_now=False)["barrier"]
    fenced = again["arrived"] == [a] and first["state"] == "released" and first["release_epoch"] > made["epoch"] and late["release_epoch"] == first["release_epoch"] and late["arrived"] == sorted((a, b, c))
    run.require("barrier_script.quorum", "release_epoch_fenced", fenced, f"first={first['release_epoch']} late={late['release_epoch']}")
    _expect(ctx, "expiry", "barrier_opens", a, make, {"barrier_id": "p2", "required_seats": [a, b], "ttl_sec": 5})
    _expect(ctx, "expiry", "arrival_before_deadline", a, arrive, {"barrier_id": "p2"}, released_now=False)
    ctx.clock.advance(5.0)
    for seat in (b, a):
        _expect(ctx, "expiry", "expired_barrier_fails_closed", seat, arrive, {"barrier_id": "p2"}, "barrier_expired")
    _expect(ctx, "race", "barrier_opens", c, make, {"barrier_id": "p3"})
    flags = [_expect(ctx, "race", "race_arrival_accepted", seat, arrive, {"barrier_id": "p3"})["released_now"] for seat in rng.sample(SEATS, len(SEATS)) for _ in range(2)]
    run.require("barrier_script.race", "only_last_arrival_releases", flags == [False] * 6 + [True, False], str(flags))
    rows = {row["barrier_id"]: row for row in _expect(ctx, "race", "list_reads", d, "/barriers", None)["barriers"]}
    ordered = rows["p3"]["release_epoch"] > rows["p3"]["epoch"] > rows["p1"]["release_epoch"] > rows["p1"]["epoch"] and (rows["p2"]["state"], rows["p2"]["release_epoch"], rows["p2"]["arrived"]) == ("expired", None, [a])
    run.require("barrier_script.race", "release_epochs_strictly_increase", ordered, str([(row["epoch"], row["release_epoch"]) for row in rows.values()]))
    before = ctx.world.state_snapshot()["barriers"]
    status, out = ctx.world.dispatch(a, "POST", arrive, {"barrier_id": "p2"}, headers={"X-Actor": b})
    unauthorized = ctx.world.handle("POST", arrive, "not-a-token", {"barrier_id": "p3"}, "10.0.0.2")[0]
    _expect(ctx, "spoof", "actor_field_refused", a, arrive, {"barrier_id": "p3", "actor": b}, "unknown_field")
    refused = (status, out.get("error"), unauthorized, ctx.world.spoof_attempts) == (403, "spoof_attempt_blocked", 401, 1) and ctx.world.state_snapshot()["barriers"] == before
    run.require("barrier_script.spoof", "spoofed_actor_refused", refused, f"status={status} unauthorized={unauthorized}")
    for index in range(MAX_BARRIERS - 3):
        _expect(ctx, "capacity", "barrier_fits_capacity", a, make, {"barrier_id": f"cap-{index}", "required_seats": [a], "ttl_sec": 1})
    _expect(ctx, "capacity", "over_capacity_refused", a, make, {"barrier_id": "cap-over"}, "barrier_table_full")
    kinds = _audit_notices(run, "barrier_script.notices", ctx.check_log("barrier_script.notices"))
    seen = [notice["kind"] for notice in _expect(ctx, "notices", "notices_read", d, "/notices?since=0", None)["notices"]]
    run.require("barrier_script.notices", "release_notices_reach_seats", kinds == seen == ["barrier_released"] * 2, f"kinds={kinds} seen={seen}")
    ctx.finish()


def _barrier_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, model, memo, states = _Ctx(run, root, "barrier_walk"), _BarrierModel(), {"seen": set[int](), "max": 0}, dict[str, str]()
    for _ in range(rng.randint(90, 130)):
        phase = rng.choices(("create", "arrive", "list", "spoof"), weights=(4, 12, 2, 1))[0]
        ctx.clock.advance(rng.choice(DTS))
        _barrier_step(ctx, rng, model, phase)
        _barrier_invariants(run, f"barrier_walk.{phase}", ctx.world.state_snapshot()["barriers"]["barriers"], memo, states)
    kinds, released = _audit_notices(run, "barrier_walk.notices", ctx.check_log("barrier_walk.notices")), sum(row["state"] == "released" for row in model.rows.values())
    run.require("barrier_walk.notices", "one_notice_per_release", kinds == ["barrier_released"] * released, f"kinds={len(kinds)} released={released}")
    ctx.finish()
    _barrier_script(run, rng, root)


class _ReviewModel:
    def __init__(self) -> None:
        self.rows = dict[str, Row]()

    def find(self, name: Any) -> tuple[Row | None, str | None]:
        row = self.rows.get(name) if isinstance(name, str) else None
        return row, None if row is not None else "invalid_review_id" if _junk(name) else "unknown_review"

    def open(self, seat: str, body: Row, now: float) -> str | None:
        name, reviewers = body["review_id"], sorted(body.get("eligible_reviewers") or [other for other in SEATS if other != seat])
        if name in self.rows:
            return "review_exists"
        self.rows[name] = {
            "review_id": name, "author": seat, "artifact_id": body["artifact_id"].strip(), "digest": body["digest"], "revision": 1, "min_approvals": body.get("min_approvals") or len(reviewers),
            "eligible_reviewers": reviewers, "status": "pending", "votes": {}, "notes": {}, "opened_at": now, "revised_at": now, "decided_at": None,
        }
        return None

    def vote(self, seat: str, body: Row, fault: str | None, now: float) -> tuple[str | None, bool]:
        row, missing = self.find(body["review_id"])
        if row is None:
            return missing, False
        if seat not in row["eligible_reviewers"]:
            return ("self_approval_forbidden" if seat == row["author"] else "not_an_eligible_reviewer"), False
        if fault is not None or row["status"] == "approved" or body["revision"] != row["revision"]:
            return fault or ("review_closed" if row["status"] == "approved" else "stale_revision"), False
        before, votes = row["status"], {**row["votes"], seat: body["decision"]}
        notes = {name: text for name, text in {**row["notes"], seat: (body.get("note") or "").strip()}.items() if text}
        status = "changes_requested" if "request_changes" in votes.values() else "approved" if sum(vote == "approve" for vote in votes.values()) >= row["min_approvals"] else "pending"
        row.update(votes=votes, notes=notes, status=status, decided_at=row["decided_at"] if status == before else None if status == "pending" else now)
        return None, status != before

    def revise(self, seat: str, body: Row, fault: str | None, now: float) -> str | None:
        row, missing = self.find(body["review_id"])
        if row is None or seat != row["author"]:
            return missing if row is None else "not_the_review_author"
        if fault is not None or row["status"] == "approved" or body["digest"] == row["digest"]:
            return fault or ("review_closed" if row["status"] == "approved" else "digest_unchanged")
        row.update(digest=body["digest"], revision=row["revision"] + 1, status="pending", votes={}, notes={}, revised_at=now, decided_at=None)
        return None

    def snapshot(self) -> Row:
        return {"reviews": [{**self.rows[name], "approvals": sum(vote == "approve" for vote in self.rows[name]["votes"].values())} for name in sorted(self.rows)]}


def _review_step(ctx: _Ctx, rng: random.Random, model: _ReviewModel, phase: str) -> None:
    name = rng.choice(sorted(model.rows)) if model.rows and rng.random() < 0.8 else rng.choice((*REVIEW_IDS, "ghost", *JUNK_IDS))
    seat, now, step = rng.choice(SEATS), ctx.clock.now, f"review_walk.{phase}"
    row, changed, before = model.rows.get(name) if isinstance(name, str) else None, False, ctx.world.state_snapshot()["reviews"]
    body: Row | None = None
    want: str | None = None
    if phase == "open":
        others = [other for other in SEATS if other != seat]
        reviewers = sorted(rng.sample(others, rng.randint(1, 3))) if rng.random() < 0.6 else None
        body = {"review_id": rng.choice(REVIEW_IDS), "artifact_id": rng.choice(("src/app.py", "  docs/pad.md  ")), "digest": f"sha256:{rng.getrandbits(32):08x}", "eligible_reviewers": reviewers, "min_approvals": rng.choice((None, 1, rng.randint(1, len(reviewers or others))))}
        want = _spoil(rng, body, OPEN_FAULTS, seat) or model.open(seat, body, now)
    elif phase == "vote":
        seat = rng.choice(row["eligible_reviewers"]) if row is not None and rng.random() < 0.7 else seat
        body = _ballot(name, rng.choice(("approve", "approve", "approve", "request_changes")), (row["revision"] if row is not None else 1) + rng.choice((0, 0, 0, 0, 0, -1, 1))) | {"note": rng.choice((None, "", "ok", "  spaced  "))}
        fault = _spoil(rng, body, VOTE_FAULTS, seat, 0.15)
        want, changed = ("unknown_field", False) if fault == "unknown_field" else model.vote(seat, body, fault, now)
    elif phase == "revise":
        seat = row["author"] if row is not None and rng.random() < 0.7 else seat
        body = {"review_id": name, "digest": row["digest"] if row is not None and rng.random() < 0.15 else f"sha256:{rng.getrandbits(32):08x}"}
        fault = _spoil(rng, body, REVISE_FAULTS, seat, 0.15)
        want = "unknown_field" if fault == "unknown_field" else model.revise(seat, body, fault, now)
    status, out = ctx.req(phase, seat, "GET" if body is None else "POST", "/reviews" if body is None else f"/reviews/{phase}", body)
    ok = status == 200 and out.get("status_changed", changed) == changed if want is None else status != 200 and out.get("error") == want
    ctx.run.require(step, "review_reply_matches_model", ok, f"want={want} status={status} error={out.get('error')}")
    snap = ctx.world.state_snapshot()["reviews"]
    same = snap == model.snapshot() and out.get("reviews", snap["reviews"]) == snap["reviews"] and (out.get("review") is None or out["review"] in snap["reviews"])
    ctx.run.require(step, "review_state_matches_model", same, f"reviews={len(snap['reviews'])}")
    ctx.run.require(step, "refused_op_changes_nothing", want is None or snap == before)


def _review_invariants(run: SimRun, step: str, rows: Sequence[Row], memo: dict[str, Row]) -> None:
    run.require(step, "no_self_approval", all(row["author"] not in row["votes"] and row["author"] not in row["eligible_reviewers"] and set(row["votes"]) <= set(row["eligible_reviewers"]) for row in rows))
    vetoed = [row for row in rows if "request_changes" in row["votes"].values()]
    gated = all((row["status"] == "approved") == (row not in vetoed and row["approvals"] >= row["min_approvals"]) and (row["status"] == "changes_requested") == (row in vetoed) for row in rows)
    run.require(step, "veto_blocks_approval", gated, str([(row["status"], row["approvals"], row["min_approvals"]) for row in rows]))
    pairs = [(memo[row["review_id"]], row) for row in rows if row["review_id"] in memo]
    run.require(step, "approved_review_frozen", all(old["status"] != "approved" or old == row for old, row in pairs))
    cleared = all(old["revision"] == row["revision"] or (row["revision"] == old["revision"] + 1 and not row["votes"] and row["status"] == "pending" and row["digest"] != old["digest"]) for old, row in pairs)
    run.require(step, "revision_clears_votes", cleared)
    memo.update({row["review_id"]: row for row in rows})


def _review_script(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, (a, b, c, d), vote, revise = _Ctx(run, root, "review_script"), rng.sample(SEATS, 4), "/reviews/vote", "/reviews/revise"
    gate = {"review_id": "gate", "artifact_id": "src/core.py", "digest": "sha256:v1", "min_approvals": 2}
    _expect(ctx, "open", "review_opens_pending", a, "/reviews/open", gate)
    _expect(ctx, "open", "self_reviewer_refused", a, "/reviews/open", {**gate, "review_id": "self", "eligible_reviewers": [a, b]}, "self_approval_forbidden")
    _expect(ctx, "veto", "self_approval_refused", a, vote, _ballot("gate", "approve", 1), "self_approval_forbidden")
    _expect(ctx, "veto", "first_approval_pends", b, vote, _ballot("gate", "approve", 1), status_changed=False)
    _expect(ctx, "veto", "veto_recorded", c, vote, _ballot("gate", "request_changes", 1, "fix it"), status_changed=True)
    held = _expect(ctx, "veto", "approval_under_veto_recorded", d, vote, _ballot("gate", "approve", 1), status_changed=False)["review"]
    run.require("review_script.veto", "veto_blocks_approval_at_quorum", held["approvals"] == 2 >= held["min_approvals"] and held["status"] == "changes_requested" and held["notes"] == {c: "fix it"}, str(held["status"]))
    for stale in (0, 2):
        _expect(ctx, "stale", "stale_revision_refused", b, vote, _ballot("gate", "approve", stale), "stale_revision")
    _expect(ctx, "revise", "non_author_revise_refused", d, revise, {"review_id": "gate", "digest": "sha256:v2"}, "not_the_review_author")
    _expect(ctx, "revise", "unchanged_digest_refused", a, revise, {"review_id": "gate", "digest": "sha256:v1"}, "digest_unchanged")
    fresh = _expect(ctx, "revise", "author_revises", a, revise, {"review_id": "gate", "digest": "sha256:v2"})["review"]
    run.require("review_script.revise", "revise_clears_veto", (fresh["revision"], fresh["votes"], fresh["notes"], fresh["status"], fresh["approvals"]) == (2, {}, {}, "pending", 0), str(fresh["status"]))
    _expect(ctx, "revise", "old_revision_vote_refused", c, vote, _ballot("gate", "approve", 1), "stale_revision")
    _expect(ctx, "approve", "approval_below_quorum_pends", b, vote, _ballot("gate", "approve", 2), status_changed=False)
    done = _expect(ctx, "approve", "quorum_approves_new_revision", c, vote, _ballot("gate", "approve", 2), status_changed=True)["review"]
    _expect(ctx, "approve", "closed_review_refuses_vote", d, vote, _ballot("gate", "request_changes", 2), "review_closed")
    _expect(ctx, "approve", "closed_review_refuses_revise", a, revise, {"review_id": "gate", "digest": "sha256:v3"}, "review_closed")
    run.require("review_script.approve", "approved_on_new_revision", (done["status"], done["revision"], done["digest"], done["approvals"]) == ("approved", 2, "sha256:v2", 2), str(done["status"]))
    _expect(ctx, "narrow", "review_opens_pending", a, "/reviews/open", {**gate, "review_id": "narrow", "eligible_reviewers": [b], "min_approvals": None})
    _expect(ctx, "narrow", "outsider_vote_refused", c, vote, _ballot("narrow", "approve", 1), "not_an_eligible_reviewer")
    _expect(ctx, "narrow", "sole_reviewer_approves", b, vote, _ballot("narrow", "approve", 1), status_changed=True)
    for index in range(MAX_REVIEWS - 2):
        _expect(ctx, "capacity", "review_fits_capacity", a, "/reviews/open", {**gate, "review_id": f"cap-{index}"})
    _expect(ctx, "capacity", "over_capacity_refused", a, "/reviews/open", {**gate, "review_id": "cap-over"}, "review_table_full")
    kinds = _audit_notices(run, "review_script.notices", ctx.check_log("review_script.notices"))
    seen = [notice["kind"] for notice in _expect(ctx, "notices", "notices_read", d, "/notices?since=0", None)["notices"]]
    run.require("review_script.notices", "decision_notices_reach_seats", kinds == seen == ["review_changes_requested", "review_approved", "review_approved"], f"kinds={kinds} seen={seen}")
    ctx.finish()


def _review_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, model, memo = _Ctx(run, root, "review_walk"), _ReviewModel(), dict[str, Row]()
    for _ in range(rng.randint(100, 140)):
        phase = rng.choices(("open", "vote", "revise", "list"), weights=(3, 12, 3, 1))[0]
        ctx.clock.advance(rng.choice(DTS))
        _review_step(ctx, rng, model, phase)
        _review_invariants(run, f"review_walk.{phase}", ctx.world.state_snapshot()["reviews"]["reviews"], memo)
    kinds = _audit_notices(run, "review_walk.notices", ctx.check_log("review_walk.notices"))
    run.require("review_walk.notices", "decision_notice_kinds_known", set(kinds) <= {"review_approved", "review_changes_requested"}, str(kinds))
    ctx.finish()
    _review_script(run, rng, root)


def _gate_ops(rng: random.Random) -> list[Op]:
    a, b, c = rng.sample(SEATS, 3)
    ops: list[Op] = [
        (1.0, a, "/barriers/create", {"barrier_id": "g0", "required_seats": [a, b, c], "quorum": 2, "ttl_sec": 60}, None), (1.0, a, "/barriers/arrive", {"barrier_id": "g0"}, "rel"),
        (1.0, b, "/barriers/arrive", {"barrier_id": "g0"}, "rel"), (1.0, b, "/barriers/arrive", {"barrier_id": "g0"}, "rel"), (1.0, a, "/reviews/open", {"review_id": "v0", "artifact_id": "doc", "digest": "d1", "min_approvals": 2}, "open"),
        (1.0, b, "/reviews/vote", _ballot("v0", "approve", 1), "yes"), (1.0, c, "/reviews/vote", _ballot("v0", "approve", 1), "yes"), (1.0, c, "/reviews/vote", _ballot("v0", "approve", 1), "yes"), (1.0, c, "/reviews/vote", _ballot("v0", "request_changes", 1), "yes"),
    ]
    for _ in range(rng.randint(40, 60)):
        gate, review = f"g{rng.randrange(1, 4)}", f"v{rng.randrange(1, 4)}"
        bodies: dict[str, Row | None] = {
            "/barriers/create": {"barrier_id": gate, "required_seats": sorted(rng.sample(SEATS, 3)), "quorum": 2, "ttl_sec": rng.choice((5, 60))}, "/barriers/arrive": {"barrier_id": gate},
            "/reviews/open": {"review_id": review, "artifact_id": "doc", "digest": "d1", "min_approvals": rng.choice((1, 2))}, "/reviews/vote": _ballot(review, rng.choice(("approve", "approve", "request_changes")), rng.choice((1, 1, 2))),
            "/reviews/revise": {"review_id": review, "digest": f"d{rng.randrange(2, 4)}"}, "/barriers": None, "/reviews": None,
        }
        path = rng.choice(GATE_PATHS)
        ops.append((rng.choice(WAL_DTS), rng.choice(SEATS), path, bodies[path], rng.choice((None, None, "k0", "k1")) if bodies[path] is not None else None))
    hot, at = rng.choice(SEATS), rng.randrange(len(ops) - 30, len(ops))
    return [*ops[:at], *((0.001, hot, "/barriers/arrive", {"barrier_id": "g1"}, None) for _ in range(GATE_CONFIG.rate_capacity + 4)), *ops[at:]]


def _gates(world: CoordWorld) -> tuple[Any, ...]:
    snap = world.state_snapshot()
    return snap["barriers"]["epoch"], [(row["barrier_id"], row["arrived"], row["release_epoch"]) for row in snap["barriers"]["barriers"]], snap["reviews"], len(snap["inbox"]["notices"])


def _recovered(path: Path, data: bytes, live: CoordWorld, clock: VirtualClock | None = None) -> CoordWorld:
    path.write_bytes(data)
    return CoordWorld.recover_from_log(path, tokens=live.tokens, config=live.config, clock=clock or VirtualClock())


def _restart_check(run: SimRun, step: str, root: Path, world: CoordWorld) -> None:
    assert world.events_path is not None
    data, copy = world.events_path.read_bytes(), root / "restart.jsonl"
    twin = _recovered(copy, data, world)
    mine, theirs = world.state_snapshot(), twin.state_snapshot()
    run.require(step, "restart_snapshot_equal", mine == theirs, str([key for key, value in mine.items() if value != theirs.get(key)]))
    run.require(step, "restart_log_unchanged", copy.read_bytes() == data and twin.state_digest() == world.state_digest())


def _crash_tail(run: SimRun, rng: random.Random, root: Path, world: CoordWorld, events: Sequence[Row], step: str = "gate_wal") -> None:
    assert world.events_path is not None
    data, clock = world.events_path.read_bytes(), VirtualClock()
    lines, at = data.split(b"\n")[:-1], next(index for index, event in enumerate(events) if event["kind"] == "world.notice")
    head, full = sum(len(line) + 1 for line in lines[:at]), sum(len(line) + 1 for line in lines[: at + 1])
    want = _recovered(root / "whole.jsonl", data[:full], world).state_snapshot()
    clock.advance(500.0)
    for mode, cut in (("clean", head), ("torn", head + rng.randrange(1, full - head))):
        path = root / f"crash_{mode}.jsonl"
        twin = _recovered(path, data[:cut], world, clock)
        run.require(f"{step}.crash_{mode}", "lost_notice_reemitted_byte_exact", path.read_bytes() == data[:full], f"cut={cut} head={head} full={full} kept={len(path.read_bytes())}")
        run.require(f"{step}.crash_{mode}", "recovered_snapshot_equal", twin.state_snapshot() == want)


def _capped_run(root: Path, name: str, script: Sequence[tuple[str, str, Row]], cap: int | None) -> tuple[CoordWorld, int, list[int]]:
    config = CoordConfig(rate_capacity=0) if cap is None else CoordConfig(rate_capacity=0, max_log_bytes=cap)
    world, status = make_world(root, name, VirtualClock(), config=config), 0
    for seat, path, body in script:
        status = world.dispatch(seat, "POST", path, body)[0]
    assert world.events_path is not None
    return world, status, [len(line) + 1 for line in world.events_path.read_bytes().split(b"\n")[:-1]]


def _overflow_tail(run: SimRun, rng: random.Random, root: Path) -> None:
    step, (a, b), gate = "gate_wal.overflow", rng.sample(SEATS, 2), {"barrier_id": "tight"}
    release = ((a, "/barriers/create", {**gate, "required_seats": [a, b]}), (a, "/barriers/arrive", gate), (b, "/barriers/arrive", gate))
    approve = ((a, "/reviews/open", {"review_id": "long", "artifact_id": "doc", "digest": "d1", "eligible_reviewers": [b]}), (b, "/reviews/vote", _ballot("long", "approve", 1, "n" * 400)))
    roomy, _, sizes = _capped_run(root, "roomy", release, None)
    assert roomy.events_path is not None and [event["kind"] for event in roomy.events][2:] == ["barriers.arrive", "world.notice"] and sizes[2] > MIN_EVENT_BYTES
    arrived = sum(sizes[:3])
    tight, status, _ = _capped_run(root, "tight", release, rng.randrange(arrived, roomy.log_bytes))
    assert tight.events_path is not None
    data, snap = tight.events_path.read_bytes(), tight.state_snapshot()
    closed = status == 200 and not tight.log_intact and [event["kind"] for event in tight.events] == ["barriers.create", "barriers.arrive", "barriers.arrive", "world.overflow"]
    run.require(step, "notice_overflow_fails_closed", closed and snap["inbox"]["notices"] == [] and snap["barriers"]["barriers"][0]["state"] == "released" and data[:arrived] == roomy.events_path.read_bytes()[:arrived], f"status={status}")
    run.require(step, "overflowed_world_refuses", tight.dispatch(a, "POST", "/barriers/arrive", gate)[0] == 507)
    for mode, cut in (("whole", len(data)), ("before_marker", arrived)):
        path = root / f"overflow_{mode}.jsonl"
        twin = _recovered(path, data[:cut], tight)
        run.require(f"{step}_{mode}", "overflow_recovery_exact", path.read_bytes() == data and twin.state_snapshot() == snap and not twin.log_intact, f"kept={len(path.read_bytes())} want={len(data)}")
    wide, _, sizes = _capped_run(root, "wide", approve, None)
    assert [event["kind"] for event in wide.events] == ["reviews.open", "reviews.vote", "world.notice"] and MIN_EVENT_BYTES < sizes[2] < sizes[1] - 8
    short, status, _ = _capped_run(root, "short", approve, sizes[0] + sizes[1] - 1 - rng.randrange(8))
    assert short.events_path is not None
    snap, kinds = short.state_snapshot(), [event["kind"] for event in short.events]
    rolled = (status, kinds, snap["inbox"]["notices"]) == (507, ["reviews.open", "world.overflow"], []) and (snap["reviews"]["reviews"][0]["status"], snap["reviews"]["reviews"][0]["votes"]) == ("pending", {})
    run.require(step, "decision_overflow_rolls_back", rolled and _recovered(root / "overflow_short.jsonl", short.events_path.read_bytes(), short).state_snapshot() == snap, f"status={status} kinds={kinds}")


def _gate_wal(run: SimRun, rng: random.Random, root: Path) -> None:
    step, clock, memo, counts = "gate_wal", VirtualClock(), dict[tuple[str, str, str], tuple[Any, int, Any]](), Counter[str]()
    world, ops = make_world(root, "live", clock, config=GATE_CONFIG), _gate_ops(rng)
    checkpoints, statuses = {*rng.sample(range(len(ops)), 4), len(ops) - 1}, list[int]()
    for index, (dt, seat, path, body, key) in enumerate(ops):
        clock.advance(dt)
        before, seen = _gates(world), memo.get((seat, path, key or ""))
        status, out = world.dispatch(seat, "GET" if body is None else "POST", path, body, headers=None if key is None else {IDEMPOTENCY_HEADER: key})
        statuses.append(status)
        run.require(step, "no_server_error", status not in (500, 507), f"{path} status={status} error={out.get('error')}")
        if status == 429:
            counts["limited"] += 1
            run.require(step, "rate_limited_changes_nothing", _gates(world) == before)
        elif key is not None and seen is not None:
            replay = seen[0] == body
            counts["replayed" if replay else "conflict"] += 1
            exact = (status, out) == seen[1:] if replay else (status, out.get("error")) == (409, "idempotency_key_conflict")
            run.require(step, "idempotent_replay_same_response" if replay else "idempotency_key_conflict_refused", exact and _gates(world) == before, f"{path} status={status}")
        elif key is not None and 200 <= status < 300:
            memo[(seat, path, key)] = (body, status, out)
        if index in checkpoints:
            _restart_check(run, step, root, world)
    run.require(step, "script_covers_faults", counts["limited"] > 0 and counts["replayed"] >= 2 and counts["conflict"] >= 1, str(sorted(counts.items())))
    assert world.events_path is not None
    events = parse_events_jsonl(world.events_path.read_bytes())
    kinds = _audit_notices(run, step, events)
    run.require(step, "replay_emits_no_second_notice", kinds[:2] == ["barrier_released", "review_approved"] and len(kinds) == len(world.state_snapshot()["inbox"]["notices"]), str(kinds))
    _crash_tail(run, rng, root, world, events)
    _overflow_tail(run, rng, root)
    run.note(["gate_wal", statuses, sorted(counts.items()), kinds, world.state_digest()])


def _gate_export(run: SimRun, rng: random.Random, root: Path) -> None:
    name, step, base = "gate_export", "gate_export.export", f"system/{SERVICE}/"
    world, clock, secrets = _world(rng, root)
    (a, b, c), gate, review, leak = rng.sample(world.seats, 3), rng.choice(list(world.tokens)), rng.choice(list(world.tokens)), secrets[-1]
    script: tuple[tuple[str, str, Row | None, int], ...] = (
        (a, "/msg", {"text": f"sync at {gate}"}, 200), (a, "/barriers/create", {"barrier_id": gate, "quorum": 2, "ttl_sec": 90}, 200), (a, "/barriers/arrive", {"barrier_id": gate}, 200),
        (b, "/barriers/arrive", {"barrier_id": gate}, 200), (c, "/barriers/arrive", {"barrier_id": gate}, 200), (c, "/barriers/arrive", {"barrier_id": f"no-{gate}"}, 404),
        (a, "/reviews/open", {"review_id": review, "artifact_id": f"src/{leak}", "digest": f"sha256:{gate}", "min_approvals": 2}, 200), (a, "/reviews/vote", _ballot(review, "approve", 1), 403),
        (b, "/reviews/vote", _ballot(review, "request_changes", 1, f"leaks {leak}"), 200), (c, "/reviews/vote", _ballot(review, "approve", 1), 200), (a, "/reviews/revise", {"review_id": review, "digest": f"sha256:{review}.2"}, 200),
        (b, "/reviews/vote", _ballot(review, "approve", 2, f"ok {gate}"), 200), (c, "/reviews/vote", _ballot(review, "approve", 2), 200), (b, "/barriers", None, 200), (c, "/reviews", None, 200),
    )
    for seat, path, body, want in script:
        clock.advance(0.5)
        status, out = world.dispatch(seat, "GET" if body is None else "POST", path, body)
        run.require(f"{name}.walk", "walk_status_expected", status == want, f"{path} status={status} want={want} error={out.get('error')}")
    before = (world.seq, world.state_digest())
    out = [export_agent_system_bundle(world, root / tag, service_name=SERVICE, system_name=SYSTEM, extra_secrets=secrets[-1:]) for tag in ("trial", "again")]
    tree, gated = _tree(root / "trial"), [event for event in world.events if event["kind"].startswith(("barriers", "reviews"))]
    manifest = json.loads(tree[f"{base}manifest.json"])
    rows = {leaf: [json.loads(line) for line in tree[f"{base}{leaf}.jsonl"].decode("utf-8").splitlines()] for leaf in ("commands", "messages")}
    run.require(step, "bundle_bytes_identical", bool(tree) and tree == _tree(root / "again") and out[0] == out[1])
    digests = all(manifest["files"][f"{leaf}.jsonl"] == _sha(tree[f"{base}{leaf}.jsonl"]) and manifest["byte_counts"][f"{leaf}.jsonl"] == len(tree[f"{base}{leaf}.jsonl"]) for leaf in ("commands", "messages", "posts"))
    run.require(step, "manifest_digests_match_bytes", digests and manifest == out[0]["manifest"] and out[0]["files"] == {path: _sha(data) for path, data in tree.items()})
    exported = [(row["seq"], row["kind"], row["seat"], row["status"], row["args"]) for row in rows["commands"]] == [(event["seq"], event["kind"], event["seat"], event["status"], [event["method"], event["kind"]]) for event in gated]
    run.require(step, "gate_events_export_as_commands", exported and len(gated) == len(script) - 1 and manifest["event_counts"] == {"commands": len(gated), "messages": 3, "posts": 1, "skipped": 0}, str(manifest["event_counts"]))
    run.require(step, "gate_targets_redacted", all((row["target"] is None) == (row["method"] == "GET") and (row["target"] is None or REDACTED in row["target"]) for row in rows["commands"]), str([row["target"] for row in rows["commands"]]))
    noticed = [row["target"] for row in rows["messages"]] == ["barrier_released", "review_changes_requested", "review_approved"] and all((row["kind"], row["seat"], row["ok"]) == ("world.notice", "system", True) and REDACTED in row["text"] for row in rows["messages"])
    run.require(step, "decision_notices_export_as_messages", noticed, str([row["target"] for row in rows["messages"]]))
    run.require(step, "secrets_reach_the_log", all(_holds(world.events, [secret]) for secret in (gate, review, leak)))
    run.require(step, "no_secret_in_any_file", not (leaks := _leaks(tree, secrets)), str(leaks))
    run.require(step, "export_reads_only", before == (world.seq, world.state_digest()) and manifest["world_state_digest"] == f"sha256:{before[1]}")
    _check_load(run, f"{name}.load", world, root / "trial", secrets, {})
    run.note([name, len(world.events), manifest["event_counts"], sorted(out[0]["files"].items())])


def _gate_client(port: int, seat: str, peers: Sequence[str], token: str, gate: threading.Barrier, replies: list[tuple[str, int, Any]]) -> None:
    def call(label: str, path: str, body: Row, flag: str = "error", headers: dict[str, str] | None = None) -> None:
        link = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_TIMEOUT_SEC)
        try:
            link.request("POST", path, body=json.dumps(body).encode("utf-8"), headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(headers or {})})
            reply = link.getresponse()
            replies.append((label, reply.status, json.loads(reply.read()).get(flag)))
        finally:
            link.close()

    try:
        gate.wait(timeout=HTTP_TIMEOUT_SEC)
        call("create", "/barriers/create", {"barrier_id": "sync", "ttl_sec": 600})
        call("open", "/reviews/open", {"review_id": f"rev-{seat}", "artifact_id": f"src/{seat}.py", "digest": f"sha256:{seat}", "min_approvals": 2})
        gate.wait(timeout=HTTP_TIMEOUT_SEC)
        for label in ("arrive", "retry"):
            call(label, "/barriers/arrive", {"barrier_id": "sync"}, "released_now", {IDEMPOTENCY_HEADER: f"arrive-{seat}"})
        call("again", "/barriers/arrive", {"barrier_id": "sync"}, "already_arrived")
        call("spoof", "/barriers/arrive", {"barrier_id": "sync"}, headers={"X-Actor": peers[0]})
        call("self", "/reviews/vote", _ballot(f"rev-{seat}", "approve", 1))
        for peer in peers:
            call("vote", "/reviews/vote", _ballot(f"rev-{peer}", "approve", 1), "status_changed")
    except (OSError, ValueError, AttributeError, threading.BrokenBarrierError, http.client.HTTPException) as exc:
        replies.append(("error", 0, type(exc).__name__))


def _serve_clients(world: CoordWorld, spawn: Callable[[int, threading.Barrier], list[threading.Thread]], check: Callable[[], None]) -> tuple[Row, bool]:
    server, gate = make_server(world, 0, "127.0.0.1"), threading.Barrier(len(world.seats), timeout=HTTP_TIMEOUT_SEC)
    runner, clients = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True), spawn(server.server_port, gate)
    runner.start()
    try:
        for client in clients:
            client.start()
        for client in clients:
            client.join(timeout=3 * HTTP_TIMEOUT_SEC)
        check()
        closed = close_world(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        runner.join(timeout=HTTP_TIMEOUT_SEC)
    return closed, closed.get("closed") is True and world.closed and not runner.is_alive() and not any(client.is_alive() for client in clients)


def _gate_http(run: SimRun, rng: random.Random, root: Path) -> None:
    step, (world, _, _) = "gate_http.serve", _world(rng, root)
    seats, tokens = list(world.seats), {seat: rng.choice(sorted(token for token, owner in world.tokens.items() if owner == seat)) for seat in world.seats}
    replies = {seat: list[tuple[str, int, Any]]() for seat in seats}

    def spawn(port: int, gate: threading.Barrier) -> list[threading.Thread]:
        return [threading.Thread(target=_gate_client, args=(port, seat, [other for other in seats if other != seat], tokens[seat], gate, replies[seat]), daemon=True) for seat in seats]

    closed, clean = _serve_clients(world, spawn, lambda: _restart_check(run, step, root, world))
    tally = Counter(f"{label}:{status}:{flag}" for seat in seats for label, status, flag in replies[seat])
    want = {
        "create:200:None": 1, "create:409:barrier_exists": 2, "open:200:None": 3, "arrive:200:True": 1, "arrive:200:False": 2, "retry:200:True": 1, "retry:200:False": 2,
        "again:200:True": 3, "spoof:403:spoof_attempt_blocked": 3, "self:403:self_approval_forbidden": 3, "vote:200:True": 3, "vote:200:False": 3,
    }
    run.require(step, "concurrent_replies_exact", dict(tally) == want, str(sorted(tally.items()))[:380])
    flags = [{label: flag for label, _, flag in replies[seat]} for seat in seats]
    run.require(step, "idempotent_retry_same_flag", all(seen.get("arrive") is not None and seen.get("arrive") == seen.get("retry") for seen in flags), str(flags)[:300])
    run.require(step, "server_stopped_clean", clean, str(closed)[:200])
    kinds, snap = _audit_notices(run, step, world.events), world.state_snapshot()
    run.require(step, "one_notice_per_decision", sorted(kinds) == ["barrier_released", "review_approved", "review_approved", "review_approved"] and world.spoof_attempts == len(seats), str(kinds))
    final = [(row["state"], row["arrived"], row["epoch"], row["release_epoch"]) for row in snap["barriers"]["barriers"]] == [("released", sorted(seats), 1, 2)] and [(row["status"], row["approvals"]) for row in snap["reviews"]["reviews"]] == [("approved", 2)] * len(seats)
    run.require(step, "concurrent_gates_settle", final and len(world.events) == 9 * len(seats) + len(kinds) + 1, f"events={len(world.events)}")
    run.note(["gate_http", sorted(tally.items()), sorted(Counter(event["kind"] for event in world.events).items())])


BARRIER_SCENARIOS: tuple[tuple[str, Scenario], ...] = (("barrier_walk", _barrier_walk), ("review_walk", _review_walk), ("gate_wal", _gate_wal), ("gate_export", _gate_export), ("gate_http", _gate_http))

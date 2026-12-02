from __future__ import annotations

import builtins
import re
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import Any, Protocol

from .codec import Reject, clamp_ttl, clean_str, strict_int

MAX_SEATS, MAX_BARRIERS, MAX_REVIEWS, MAX_GATE_SEATS, MAX_REVISIONS = 4096, 64, 64, 16, 1024
TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC = 1, 300, 3600
MAX_ARTIFACT_CHARS, MAX_NOTE_CHARS, MAX_NOTICE_CHARS, MAX_ERROR_FIELDS = 256, 500, 2000, 8
GATE_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
DIGEST_RE = re.compile(r"[A-Za-z0-9._:+/=-]{1,128}")
BARRIER_STATES = ("open", "released", "expired")
DECISIONS = ("approve", "request_changes")
REVIEW_STATUSES = ("pending", "approved", "changes_requested")
NOTICE_KINDS = ("barrier_released", "review_approved", "review_changes_requested")
BODY_FIELDS: dict[str, frozenset[str]] = {
    "barriers.create": frozenset({"barrier_id", "required_seats", "quorum", "ttl_sec"}),
    "barriers.arrive": frozenset({"barrier_id"}),
    "reviews.open": frozenset({"review_id", "artifact_id", "digest", "min_approvals", "eligible_reviewers"}),
    "reviews.vote": frozenset({"review_id", "decision", "revision", "note"}),
    "reviews.revise": frozenset({"review_id", "digest"}),
}
View = dict[str, Any]
Body = Mapping[str, Any]


def _seat_tuple(seats: Sequence[str]) -> tuple[str, ...]:
    assert isinstance(seats, Sequence) and not isinstance(seats, (str, bytes)) and 0 < len(seats) <= MAX_SEATS
    assert len(set(seats)) == len(seats) and all(isinstance(seat, str) and clean_str(seat, 64) == seat for seat in seats)
    return tuple(sorted(seats))


def _gate_id(raw: Any, error: str) -> str:
    if not isinstance(raw, str) or GATE_ID_RE.fullmatch(raw) is None:
        raise Reject(400, error)
    return raw


def _digest(raw: Any) -> str:
    if not isinstance(raw, str) or DIGEST_RE.fullmatch(raw) is None:
        raise Reject(400, "invalid_digest")
    return raw


def _seat_subset(raw: Any, pool: Sequence[str], error: str) -> tuple[str, ...]:
    chosen = list(pool) if raw is None else raw
    if not isinstance(chosen, list):
        raise Reject(400, error, reason="not_a_list")
    if not 1 <= len(chosen) <= MAX_GATE_SEATS:
        raise Reject(400, error, reason="too_many" if chosen else "empty", limit=MAX_GATE_SEATS)
    if not all(isinstance(seat, str) and seat in pool for seat in chosen):
        raise Reject(400, error, reason="unknown_seat")
    if len(set(chosen)) != len(chosen):
        raise Reject(400, error, reason="duplicate_seat")
    return tuple(sorted(chosen))


def _quorum(raw: Any, size: int, error: str) -> int:
    assert 1 <= size <= MAX_GATE_SEATS
    value = size if raw is None else strict_int(raw)
    if value is None or not 1 <= value <= size:
        raise Reject(400, error, limit=size)
    return value


def review_status(votes: Mapping[str, str], min_approvals: int) -> str:
    decisions = list(votes.values())
    assert len(decisions) <= MAX_GATE_SEATS and all(decision in DECISIONS for decision in decisions)
    if "request_changes" in decisions:
        return "changes_requested"
    return "approved" if decisions.count("approve") >= min_approvals else "pending"


class BarrierStore:
    def __init__(self, seats: Sequence[str]) -> None:
        self.seats = _seat_tuple(seats)
        self._barriers: dict[str, dict[str, Any]] = {}
        self._epoch = 0

    @staticmethod
    def _view(barrier: Mapping[str, Any]) -> View:
        return {**barrier, "required_seats": list(barrier["required_seats"]), "arrived": sorted(barrier["arrived"])}

    def _assert_invariants(self) -> None:
        assert len(self._barriers) <= MAX_BARRIERS
        epochs: list[int] = []
        for barrier_id, barrier in self._barriers.items():
            required, arrived, released = barrier["required_seats"], barrier["arrived"], barrier["release_epoch"]
            assert barrier["barrier_id"] == barrier_id and barrier["state"] in BARRIER_STATES and barrier["created_at"] < barrier["expires_at"]
            assert 1 <= barrier["quorum"] <= len(required) <= MAX_GATE_SEATS and set(required) <= set(self.seats)
            assert set(arrived) <= set(required) and len(set(arrived)) == len(arrived)
            assert (barrier["state"] == "released") == (released is not None) == (barrier["released_at"] is not None)
            assert released is None or (barrier["epoch"] < released and len(arrived) >= barrier["quorum"] and barrier["released_at"] < barrier["expires_at"])
            assert released is not None or len(arrived) < barrier["quorum"]
            epochs += [barrier["epoch"]] if released is None else [barrier["epoch"], released]
        assert len(set(epochs)) == len(epochs) and all(1 <= epoch <= self._epoch for epoch in epochs)

    def _expire(self, now: float) -> None:
        for barrier in self._barriers.values():
            if barrier["state"] == "open" and now >= barrier["expires_at"]:
                barrier["state"] = "expired"
        self._assert_invariants()

    def create(self, actor: str, barrier_id: Any, required_seats: Any, quorum: Any, ttl_sec: Any, now: float) -> View:
        assert actor in self.seats
        self._expire(now)
        name = _gate_id(barrier_id, "invalid_barrier_id")
        required = _seat_subset(required_seats, self.seats, "invalid_required_seats")
        need = _quorum(quorum, len(required), "invalid_quorum")
        ttl = clamp_ttl(ttl_sec, TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC)
        if name in self._barriers:
            raise Reject(409, "barrier_exists", barrier_id=name)
        if len(self._barriers) >= MAX_BARRIERS:
            raise Reject(429, "barrier_table_full", limit=MAX_BARRIERS)
        self._epoch += 1
        self._barriers[name] = {
            "barrier_id": name, "creator": actor, "required_seats": required, "quorum": need, "ttl_sec": ttl, "created_at": now,
            "expires_at": round(now + ttl, 6), "state": "open", "epoch": self._epoch, "arrived": [], "release_epoch": None, "released_at": None,
        }
        self._assert_invariants()
        return self._view(self._barriers[name])

    def arrive(self, actor: str, barrier_id: Any, now: float) -> dict[str, Any]:
        assert actor in self.seats
        self._expire(now)
        name = _gate_id(barrier_id, "invalid_barrier_id")
        barrier = self._barriers.get(name)
        if barrier is None:
            raise Reject(404, "unknown_barrier", barrier_id=name)
        if actor not in barrier["required_seats"]:
            raise Reject(403, "not_a_barrier_member", barrier_id=name)
        if barrier["state"] == "expired":
            raise Reject(409, "barrier_expired", barrier_id=name, expires_at=barrier["expires_at"])
        already = actor in barrier["arrived"]
        if not already:
            barrier["arrived"].append(actor)
        released_now = barrier["state"] == "open" and len(barrier["arrived"]) >= barrier["quorum"]
        if released_now:
            self._epoch += 1
            barrier.update(state="released", release_epoch=self._epoch, released_at=now)
        self._assert_invariants()
        return {"barrier": self._view(barrier), "already_arrived": already, "released_now": released_now}

    def list(self, now: float) -> builtins.list[View]:
        self._expire(now)
        return [self._view(self._barriers[name]) for name in sorted(self._barriers)]

    def snapshot(self, now: float) -> dict[str, Any]:
        return {"epoch": self._epoch, "barriers": self.list(now)}


class ReviewGateStore:
    def __init__(self, seats: Sequence[str]) -> None:
        self.seats = _seat_tuple(seats)
        self._reviews: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _view(review: Mapping[str, Any]) -> View:
        votes, notes = review["votes"], review["notes"]
        return {
            **review, "eligible_reviewers": list(review["eligible_reviewers"]), "votes": {seat: votes[seat] for seat in sorted(votes)},
            "notes": {seat: notes[seat] for seat in sorted(notes)}, "approvals": list(votes.values()).count("approve"),
        }

    def _assert_invariants(self) -> None:
        assert len(self._reviews) <= MAX_REVIEWS
        for review_id, review in self._reviews.items():
            author, reviewers, votes = review["author"], review["eligible_reviewers"], review["votes"]
            assert review["review_id"] == review_id and author in self.seats and set(reviewers) <= set(self.seats)
            assert author not in reviewers and author not in votes, "no seat approves its own artifact"
            assert set(review["notes"]) <= set(votes) <= set(reviewers) and 1 <= review["min_approvals"] <= len(reviewers) <= MAX_GATE_SEATS
            assert 1 <= review["revision"] <= MAX_REVISIONS and (review["decided_at"] is None) == (review["status"] == "pending")
            assert review["status"] in REVIEW_STATUSES and review["status"] == review_status(votes, review["min_approvals"])

    def _known(self, review_id: Any) -> dict[str, Any]:
        name = _gate_id(review_id, "invalid_review_id")
        review = self._reviews.get(name)
        if review is None:
            raise Reject(404, "unknown_review", review_id=name)
        return review

    def open(self, actor: str, review_id: Any, artifact_id: Any, digest: Any, min_approvals: Any, eligible_reviewers: Any, now: float) -> View:
        assert actor in self.seats
        name, artifact = _gate_id(review_id, "invalid_review_id"), clean_str(artifact_id, MAX_ARTIFACT_CHARS)
        if artifact is None:
            raise Reject(400, "invalid_artifact_id")
        mark = _digest(digest)
        if isinstance(eligible_reviewers, list) and len(eligible_reviewers) <= MAX_GATE_SEATS and actor in eligible_reviewers:
            raise Reject(403, "self_approval_forbidden", review_id=name)
        reviewers = _seat_subset(eligible_reviewers, [seat for seat in self.seats if seat != actor], "invalid_eligible_reviewers")
        need = _quorum(min_approvals, len(reviewers), "invalid_min_approvals")
        if name in self._reviews:
            raise Reject(409, "review_exists", review_id=name)
        if len(self._reviews) >= MAX_REVIEWS:
            raise Reject(429, "review_table_full", limit=MAX_REVIEWS)
        self._reviews[name] = {
            "review_id": name, "author": actor, "artifact_id": artifact, "digest": mark, "revision": 1, "min_approvals": need,
            "eligible_reviewers": reviewers, "status": "pending", "votes": {}, "notes": {}, "opened_at": now, "revised_at": now, "decided_at": None,
        }
        self._assert_invariants()
        return self._view(self._reviews[name])

    def vote(self, actor: str, review_id: Any, decision: Any, revision: Any, note: Any, now: float) -> dict[str, Any]:
        assert actor in self.seats
        review = self._known(review_id)
        name, before = review["review_id"], review["status"]
        if actor == review["author"]:
            raise Reject(403, "self_approval_forbidden", review_id=name)
        if actor not in review["eligible_reviewers"]:
            raise Reject(403, "not_an_eligible_reviewer", review_id=name)
        seen, text = strict_int(revision), "" if note is None else clean_str(note, MAX_NOTE_CHARS, allow_empty=True)
        if not isinstance(decision, str) or decision not in DECISIONS:
            raise Reject(400, "invalid_decision", allowed=list(DECISIONS))
        if seen is None or text is None:
            raise Reject(400, "invalid_revision" if seen is None else "invalid_note")
        if before == "approved":
            raise Reject(409, "review_closed", review_id=name, review_status=before)
        if seen != review["revision"]:
            raise Reject(409, "stale_revision", review_id=name, revision=seen, current_revision=review["revision"])
        review["votes"][actor] = decision
        review["notes"].pop(actor, None)
        if text:
            review["notes"][actor] = text
        review["status"] = review_status(review["votes"], review["min_approvals"])
        if review["status"] != before:
            review["decided_at"] = None if review["status"] == "pending" else now
        self._assert_invariants()
        return {"review": self._view(review), "status_changed": review["status"] != before}

    def revise(self, actor: str, review_id: Any, digest: Any, now: float) -> View:
        assert actor in self.seats
        review = self._known(review_id)
        name = review["review_id"]
        if actor != review["author"]:
            raise Reject(403, "not_the_review_author", review_id=name)
        mark = _digest(digest)
        if review["status"] == "approved":
            raise Reject(409, "review_closed", review_id=name, review_status=review["status"])
        if mark == review["digest"]:
            raise Reject(409, "digest_unchanged", review_id=name)
        if review["revision"] >= MAX_REVISIONS:
            raise Reject(409, "revision_limit", limit=MAX_REVISIONS)
        review.update(digest=mark, revision=review["revision"] + 1, status="pending", votes={}, notes={}, revised_at=now, decided_at=None)
        self._assert_invariants()
        return self._view(review)

    def list(self) -> builtins.list[View]:
        return [self._view(self._reviews[name]) for name in sorted(self._reviews)]

    def snapshot(self) -> dict[str, Any]:
        return {"reviews": self.list()}


class GateWorld(Protocol):
    barriers: BarrierStore
    reviews: ReviewGateStore
    now: float

    def queue_notice(self, text: str, kind: str) -> None: ...


def _checked(kind: str, body: Body) -> Body:
    unknown = sorted(set(body) - BODY_FIELDS[kind])
    if unknown:
        raise Reject(400, "unknown_field", fields=[name[:64] for name in unknown[:MAX_ERROR_FIELDS]])
    return body


def _queue(w: GateWorld, text: str, kind: str) -> None:
    assert kind in NOTICE_KINDS and len(text) <= MAX_NOTICE_CHARS and clean_str(text, MAX_NOTICE_CHARS) == text
    w.queue_notice(text, kind)


def _arrive(w: GateWorld, seat: str, body: Body) -> dict[str, Any]:
    out = w.barriers.arrive(seat, body.get("barrier_id"), w.now)
    gate = out["barrier"]
    if out["released_now"]:
        text = f"barrier {gate['barrier_id']} released at release_epoch {gate['release_epoch']}: {len(gate['arrived'])} of {len(gate['required_seats'])} seats arrived, quorum {gate['quorum']}; participants {', '.join(gate['required_seats'])}"
        _queue(w, text, "barrier_released")
    return out


def _vote(w: GateWorld, seat: str, body: Body) -> dict[str, Any]:
    out = w.reviews.vote(seat, body.get("review_id"), body.get("decision"), body.get("revision"), body.get("note"), w.now)
    gate = out["review"]
    if out["status_changed"] and gate["status"] != "pending":
        text = f"review {gate['review_id']} {gate['status']} at revision {gate['revision']}: {gate['approvals']} of {gate['min_approvals']} approvals, digest {gate['digest']}; author {gate['author']}; reviewers {', '.join(gate['eligible_reviewers'])}"
        _queue(w, text, f"review_{gate['status']}")
    return out


def register_barrier_review_routes(w: GateWorld, route: Callable[[str, str, Callable[..., dict[str, Any]]], None]) -> None:
    def post(kind: str, act: Callable[[str, Body], dict[str, Any]]) -> None:
        assert kind in BODY_FIELDS
        route("POST", kind, lambda seat, body: act(seat, _checked(kind, body)))

    post("barriers.create", lambda s, b: {"barrier": w.barriers.create(s, b.get("barrier_id"), b.get("required_seats"), b.get("quorum"), b.get("ttl_sec"), w.now)})
    post("barriers.arrive", partial(_arrive, w))
    route("GET", "barriers", lambda s: {"barriers": w.barriers.list(w.now)})
    post("reviews.open", lambda s, b: {"review": w.reviews.open(s, b.get("review_id"), b.get("artifact_id"), b.get("digest"), b.get("min_approvals"), b.get("eligible_reviewers"), w.now)})
    post("reviews.vote", partial(_vote, w))
    post("reviews.revise", lambda s, b: {"review": w.reviews.revise(s, b.get("review_id"), b.get("digest"), w.now)})
    route("GET", "reviews", lambda s: {"reviews": w.reviews.list()})

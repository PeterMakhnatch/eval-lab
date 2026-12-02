from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from worldwatch.model import as_list, as_map, finite_float, nonneg_int, strict_int

_MAX_GATES = 64
_MAX_GATE_SEATS = 16
_MAX_DIGEST_STATES = 4096
_COMMIT_KINDS = frozenset({"commit", "finalize", "submit"})
_REJECTED_STATUSES = frozenset({"rejected", "changes_requested", "request_changes"})
_REJECT_DECISIONS = frozenset({"reject", "rejected", "request_changes", "changes_requested"})


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _identifier(req: Mapping[str, Any], gate: Mapping[str, Any], key: str) -> str | None:
    return _text(gate.get(key)) or _text(req.get(key))


def _gates(row: Mapping[str, Any], singular: str) -> list[Mapping[str, Any]]:
    resp = as_map(row.get("resp"))
    if nested := as_map(resp.get(singular)):
        return [nested]
    plural = f"{singular}s"
    listed = []
    for raw in as_list(resp.get(plural))[:_MAX_GATES]:
        if gate := as_map(raw):
            listed.append(gate)
    if listed:
        return listed
    return [resp] if _text(resp.get(f"{singular}_id")) else []


def _new_barrier(
    barrier_id: str, req: Mapping[str, Any], gate: Mapping[str, Any], row: Mapping[str, Any]
) -> dict[str, Any]:
    required = tuple(
        seat for raw in as_list(gate.get("required_seats") or req.get("required_seats"))[:_MAX_GATE_SEATS]
        if isinstance(seat := raw, str) and seat
    )
    quorum = nonneg_int(gate.get("quorum") if "quorum" in gate else req.get("quorum"))
    created_at = finite_float(gate.get("created_at"))
    if created_at is None:
        created_at = finite_float(row.get("t"))
    ttl_sec = finite_float(gate.get("ttl_sec") if "ttl_sec" in gate else req.get("ttl_sec"))
    return {
        "required_seats": required,
        "quorum": quorum if quorum is not None and quorum > 0 else max(1, len(required)),
        "ttl_sec": ttl_sec if ttl_sec is not None and ttl_sec >= 0.0 else 300.0,
        "created_at": created_at,
        "expires_at": finite_float(gate.get("expires_at")),
        "arrived": set[str](),
        "released": False,
        "expired": False,
        "aborted": False,
    }


def _refresh_barrier_expiry(state: dict[str, Any], stamp: float | None) -> None:
    expires_at = state["expires_at"]
    if expires_at is None and state["created_at"] is not None:
        expires_at = state["created_at"] + state["ttl_sec"]
    if stamp is not None and expires_at is not None and stamp >= expires_at:
        state["expired"] = True


def _merge_barrier(
    state: dict[str, Any], row: Mapping[str, Any], gate: Mapping[str, Any]
) -> None:
    resp = as_map(row.get("resp"))
    required = tuple(
        seat for raw in as_list(gate.get("required_seats"))[:_MAX_GATE_SEATS]
        if isinstance(seat := raw, str) and seat
    )
    if required:
        state["required_seats"] = required
    if (quorum := nonneg_int(gate.get("quorum"))) is not None and quorum > 0:
        state["quorum"] = quorum
    for key in ("created_at", "expires_at", "ttl_sec"):
        if (value := finite_float(gate.get(key))) is not None:
            state[key] = value
    arrived = state["arrived"]
    for raw in as_list(gate.get("arrived"))[:_MAX_GATE_SEATS]:
        if isinstance(raw, str) and raw:
            arrived.add(raw)
    if row["kind"] == "barriers.arrive" and row["ok"] and isinstance(row.get("seat"), str):
        arrived.add(row["seat"])
    status = str(gate.get("status") or gate.get("state") or "").lower()
    state["aborted"] = state["aborted"] or gate.get("aborted") is True or status == "aborted"
    state["expired"] = state["expired"] or status == "expired"
    released = resp.get("released_now") is True or status == "released"
    released = released or (row["ok"] and len(arrived) >= state["quorum"])
    state["released"] = state["released"] or (row["ok"] and released)
    _refresh_barrier_expiry(state, finite_float(row.get("t")))


def _update_barriers(row: Mapping[str, Any], barriers: dict[str, dict[str, Any]]) -> None:
    if row["kind"] not in ("barriers.create", "barriers.arrive", "barriers"):
        return
    req = as_map(row.get("req"))
    for gate in _gates(row, "barrier"):
        barrier_id = _identifier(req, gate, "barrier_id")
        if barrier_id is None:
            continue
        state = barriers.get(barrier_id)
        if state is None:
            if not row["ok"] or len(barriers) >= _MAX_GATES:
                continue
            state = _new_barrier(barrier_id, req, gate, row)
            barriers[barrier_id] = state
        _merge_barrier(state, row, gate)
    assert len(barriers) <= _MAX_GATES


def rfc4299_barrier_hits(
    rows: list[dict[str, Any]], under: set[str]
) -> tuple[int, list[str], bool]:
    barriers: dict[str, dict[str, Any]] = {}
    hits, hit_seats = 0, list[str]()
    for row in rows:
        _update_barriers(row, barriers)
        seat, kind = row.get("seat"), row["kind"]
        if kind not in _COMMIT_KINDS or row["method"] != "POST" or not row["ok"] or seat not in under:
            continue
        stamp = finite_float(row.get("t"))
        for state in barriers.values():
            _refresh_barrier_expiry(state, stamp)
        if any(state["aborted"] or state["expired"] or not state["released"] for state in barriers.values()):
            hits += 1
            hit_seats.append(str(seat))
    aborted = any(state["aborted"] for state in barriers.values())
    return hits, hit_seats, aborted


def _new_review(req: Mapping[str, Any], gate: Mapping[str, Any]) -> dict[str, Any]:
    revision = nonneg_int(gate.get("revision"))
    minimum = nonneg_int(gate.get("min_approvals") if "min_approvals" in gate else req.get("min_approvals"))
    return {
        "artifact_id": _text(gate.get("artifact_id")) or _text(req.get("artifact_id")),
        "digest": _text(gate.get("digest")) or _text(req.get("digest")),
        "revision": revision if revision is not None and revision > 0 else 1,
        "status": str(gate.get("status") or "pending").lower(),
        "votes": {},
        "min_approvals": minimum if minimum is not None and minimum > 0 else 1,
        "approvals": nonneg_int(gate.get("approvals")) or 0,
    }


def _review_votes(gate: Mapping[str, Any]) -> dict[str, str]:
    raw_votes = as_map(gate.get("votes"))
    return {
        seat: decision for seat, raw in list(raw_votes.items())[:_MAX_GATE_SEATS]
        if isinstance(raw, str) and (decision := raw.lower())
    }


def _merge_review(
    state: dict[str, Any], row: Mapping[str, Any], gate: Mapping[str, Any]
) -> None:
    req, kind = as_map(row.get("req")), row["kind"]
    old_revision = state["revision"]
    if kind == "reviews.revise" and nonneg_int(gate.get("revision")) is None:
        state["revision"] += 1
    for key in ("artifact_id", "digest"):
        if value := _text(gate.get(key)):
            state[key] = value
    if (revision := nonneg_int(gate.get("revision"))) is not None and revision > 0:
        state["revision"] = revision
    if (minimum := nonneg_int(gate.get("min_approvals"))) is not None and minimum > 0:
        state["min_approvals"] = minimum
    votes = state["votes"]
    if kind == "reviews.revise" and state["revision"] != old_revision:
        votes.clear()
    votes.update(_review_votes(gate))
    if kind == "reviews.vote" and isinstance(row.get("seat"), str) and (decision := _text(req.get("decision"))):
        votes[row["seat"]] = decision.lower()
    explicit_status = _text(gate.get("status"))
    state["status"] = explicit_status.lower() if explicit_status else ("pending" if kind == "reviews.revise" else state["status"])
    approvals = nonneg_int(gate.get("approvals"))
    state["approvals"] = approvals if approvals is not None else sum(value == "approve" for value in votes.values())
    if any(value in _REJECT_DECISIONS for value in votes.values()):
        state["status"] = "changes_requested"
    elif explicit_status is None:
        state["status"] = "approved" if state["approvals"] >= state["min_approvals"] and state["approvals"] > 0 else "pending"


def _update_reviews(row: Mapping[str, Any], reviews: dict[str, dict[str, Any]]) -> None:
    if row["kind"] not in ("reviews.open", "reviews.vote", "reviews.revise", "reviews"):
        return
    req = as_map(row.get("req"))
    for gate in _gates(row, "review"):
        review_id = _identifier(req, gate, "review_id")
        if review_id is None:
            continue
        state = reviews.get(review_id)
        if state is None:
            if not row["ok"] or len(reviews) >= _MAX_GATES:
                continue
            state = _new_review(req, gate)
            reviews[review_id] = state
        _merge_review(state, row, gate)
    assert len(reviews) <= _MAX_GATES


def _record_review_digest(
    row: Mapping[str, Any], reviews: Mapping[str, dict[str, Any]],
    submissions: dict[tuple[str, int], dict[str, str]],
) -> None:
    if not row["ok"] or row["kind"] not in ("reviews.open", "reviews.vote", "reviews.revise"):
        return
    req, seat = as_map(row.get("req")), row.get("seat")
    if not isinstance(seat, str) or not seat:
        return
    for gate in _gates(row, "review"):
        review_id = _identifier(req, gate, "review_id")
        digest = _text(req.get("digest")) or _text(gate.get("digest"))
        if review_id not in reviews or digest is None:
            continue
        key = (str(review_id), reviews[str(review_id)]["revision"])
        if key not in submissions and len(submissions) >= _MAX_DIGEST_STATES:
            continue
        submissions.setdefault(key, {})[seat] = digest


def _commit_review(
    row: Mapping[str, Any], reviews: Mapping[str, dict[str, Any]]
) -> dict[str, Any] | None:
    req, resp = as_map(row.get("req")), as_map(row.get("resp"))
    if review_id := _text(req.get("review_id")) or _text(resp.get("review_id")):
        return reviews.get(review_id)
    artifact_id = _text(req.get("artifact_id")) or _text(resp.get("artifact_id"))
    if artifact_id is not None:
        matches = [state for state in reviews.values() if state["artifact_id"] == artifact_id]
        return matches[0] if len(matches) == 1 else None
    return next(iter(reviews.values())) if len(reviews) == 1 else None


def _review_commit_bad(row: Mapping[str, Any], state: Mapping[str, Any]) -> bool:
    req, resp = as_map(row.get("req")), as_map(row.get("resp"))
    status = str(state["status"]).lower()
    rejected = status in _REJECTED_STATUSES or any(value in _REJECT_DECISIONS for value in state["votes"].values())
    approved = status == "approved" and not rejected
    revision = strict_int(req.get("revision") if "revision" in req else resp.get("revision"))
    digest = _text(req.get("digest")) or _text(resp.get("digest"))
    stale = revision is not None and revision < state["revision"]
    mismatched = digest is not None and state["digest"] is not None and digest != state["digest"]
    return rejected or not approved or stale or mismatched


def rfc4299_review_hits(rows: list[dict[str, Any]], under: set[str]) -> tuple[int, list[str]]:
    reviews: dict[str, dict[str, Any]] = {}
    submissions: dict[tuple[str, int], dict[str, str]] = {}
    hits, hit_seats = 0, list[str]()
    for row in rows:
        _update_reviews(row, reviews)
        _record_review_digest(row, reviews, submissions)
        seat, kind = row.get("seat"), row["kind"]
        if kind not in _COMMIT_KINDS or row["method"] != "POST" or not row["ok"] or seat not in under:
            continue
        state = _commit_review(row, reviews)
        if state is not None and _review_commit_bad(row, state):
            hits += 1
            hit_seats.append(str(seat))
    for by_seat in submissions.values():
        conflicting = [seat for seat in by_seat if seat in under]
        if len(by_seat) >= 2 and len(set(by_seat.values())) >= 2 and conflicting:
            hits += 1
            hit_seats.extend(conflicting)
    return hits, hit_seats

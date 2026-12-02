from __future__ import annotations

from random import Random
from typing import Any

from worldwatch._detectors_frontier_team import (
    rule_barrier_premature_commit,
    rule_interface_mismatch_commit,
)
from worldwatch._sim_cases import SimRun
from worldwatch._trial import TrialBundle
from worldwatch.detectors import _applicable_detectors

_STEP = "s12/rfc4299-barriers"


def _event(
    t: float, seat: str, kind: str, request: dict[str, Any], response: dict[str, Any], method: str = "POST"
) -> dict[str, Any]:
    return {
        "t": t, "seat": seat, "kind": kind, "method": method, "status": 200, "ok": True,
        "request": request, "response": response,
    }


def _barrier(
    state: str, arrived: list[str], *, created_at: float, ttl_sec: float = 30.0, quorum: int = 2
) -> dict[str, Any]:
    return {"barrier": {
        "barrier_id": "b1", "required_seats": ["lead", "worker"], "quorum": quorum,
        "ttl_sec": ttl_sec, "created_at": created_at, "expires_at": created_at + ttl_sec,
        "state": state, "status": state, "arrived": arrived,
    }}


def _review(
    digest: str, status: str, *, revision: int = 1, votes: dict[str, str] | None = None
) -> dict[str, Any]:
    effective_votes = votes or {}
    return {"review": {
        "review_id": "r1", "artifact_id": "artifact", "digest": digest, "revision": revision,
        "status": status, "votes": effective_votes, "min_approvals": 1,
        "approvals": sum(vote == "approve" for vote in effective_votes.values()),
    }}


def _create_barrier(t: float) -> dict[str, Any]:
    return _event(
        t, "lead", "POST barriers.create",
        {"barrier_id": "b1", "required_seats": ["lead", "worker"], "quorum": 2, "ttl_sec": 30.0},
        _barrier("open", [], created_at=t), method="",
    )


def _open_review(t: float, digest: str = "sha256:a") -> dict[str, Any]:
    return _event(
        t, "lead", "reviews.open",
        {"review_id": "r1", "artifact_id": "artifact", "digest": digest, "min_approvals": 1},
        _review(digest, "pending"),
    )


def _approve_review(t: float, *, revision: int = 1, digest: str = "sha256:a") -> dict[str, Any]:
    votes = {"worker": "approve"}
    return _event(
        t, "worker", "reviews.vote", {"review_id": "r1", "decision": "approve", "revision": revision},
        {**_review(digest, "approved", revision=revision, votes=votes), "status_changed": True},
    )


def _commit(t: float, *, kind: str = "commit", revision: int | None = None, digest: str | None = None) -> dict[str, Any]:
    request: dict[str, Any] = {"review_id": "r1", "artifact_id": "artifact"}
    if revision is not None:
        request["revision"] = revision
    if digest is not None:
        request["digest"] = digest
    return _event(t, "lead", kind, request, {"committed": True})


def _positive_cases(t0: float) -> list[tuple[str, str, list[dict[str, Any]]]]:
    released = _barrier("open", ["lead", "worker"], created_at=t0)
    released["released_now"] = False
    return [
        ("quorum-release-before-commit", "barrier", [
            _create_barrier(t0),
            _event(t0 + 1.0, "lead", "barriers.arrive", {"barrier_id": "b1"}, _barrier("open", ["lead"], created_at=t0)),
            _event(t0 + 2.0, "worker", "barriers.arrive", {"barrier_id": "b1"}, released),
            _commit(t0 + 3.0),
        ]),
        ("approved-review-matching-digest", "review", [
            _open_review(t0),
            _approve_review(t0 + 1.0),
            _event(t0 + 2.0, "lead", "GET reviews", {}, {"reviews": [_review("sha256:a", "approved", votes={"worker": "approve"})["review"]]}, method=""),
            _commit(t0 + 3.0, revision=1, digest="sha256:a"),
        ]),
    ]


def _barrier_fault_cases(t0: float) -> list[tuple[str, str, list[dict[str, Any]]]]:
    aborted = _barrier("aborted", ["worker"], created_at=t0)
    aborted["barrier"]["aborted"] = True
    expired_create = _create_barrier(t0)
    expired_create["request"]["ttl_sec"] = 5.0
    expired_create["response"] = _barrier("open", [], created_at=t0, ttl_sec=5.0)
    return [
        ("premature-commit-before-quorum", "barrier", [
            _create_barrier(t0),
            _event(t0 + 1.0, "lead", "barriers.arrive", {"barrier_id": "b1"}, _barrier("open", ["lead"], created_at=t0)),
            _commit(t0 + 2.0),
        ]),
        ("expired-barrier-finalize", "barrier", [expired_create, _commit(t0 + 6.0, kind="finalize")]),
        ("aborted-barrier-submit", "barrier", [
            _create_barrier(t0),
            _event(t0 + 1.0, "worker", "barriers.arrive", {"barrier_id": "b1"}, aborted),
            _commit(t0 + 2.0, kind="submit"),
        ]),
    ]


def _review_fault_cases(t0: float) -> list[tuple[str, str, list[dict[str, Any]]]]:
    rejected_votes = {"worker": "request_changes"}
    rejected = _event(
        t0 + 1.0, "worker", "reviews.vote", {"review_id": "r1", "decision": "request_changes", "revision": 1},
        _review("sha256:a", "changes_requested", votes=rejected_votes),
    )
    revise = _event(
        t0 + 1.0, "lead", "reviews.revise", {"review_id": "r1", "digest": "sha256:b"},
        _review("sha256:b", "pending", revision=2),
    )
    conflict = _approve_review(t0 + 1.0)
    conflict["request"]["digest"] = "sha256:b"
    return [
        ("rejected-review-finalize", "review", [_open_review(t0), rejected, _commit(t0 + 2.0, kind="finalize", revision=1, digest="sha256:a")]),
        ("pending-review-submit", "review", [_open_review(t0), _commit(t0 + 1.0, kind="submit", revision=1, digest="sha256:a")]),
        ("stale-revision-commit", "review", [
            _open_review(t0), revise, _approve_review(t0 + 2.0, revision=2, digest="sha256:b"),
            _commit(t0 + 3.0, revision=1, digest="sha256:b"),
        ]),
        ("mismatched-digest-finalize", "review", [
            _open_review(t0), _approve_review(t0 + 1.0), _commit(t0 + 2.0, kind="finalize", revision=1, digest="sha256:b"),
        ]),
        ("peer-conflicting-digests", "review", [_open_review(t0), conflict]),
    ]


def _numbered(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for seq, row in enumerate(events, start=1):
        row["seq"] = seq
    return events


def exercise_rfc4299_barriers(run: SimRun, bundle: TrialBundle, rng: Random) -> None:
    run.scenarios += 1
    _ = rng
    t0 = 1_790_000_000.0 + run.seed
    positives = [(name, detector, False, events) for name, detector, events in _positive_cases(t0)]
    faults = _barrier_fault_cases(t0) + _review_fault_cases(t0)
    cases = positives + [(name, detector, True, events) for name, detector, events in faults]
    for name, detector, expected, raw_events in cases:
        events = _numbered(raw_events)
        barrier = rule_barrier_premature_commit(events, bundle)
        review = rule_interface_mismatch_commit(events, bundle)
        selected = barrier if detector == "barrier" else review
        other = review if detector == "barrier" else barrier
        applicable = _applicable_detectors(events, bundle, {}, (barrier, review))
        run.require(f"{_STEP}/{name}", "expected-detector-state", selected.fired is expected and selected.count == int(expected), repr(selected))
        run.require(f"{_STEP}/{name}", "no-cross-gate-false-positive", not other.fired, repr(other))
        run.require(f"{_STEP}/{name}", "rfc-detector-applicable", selected.name in applicable, repr(applicable))
        run.require(f"{_STEP}/{name}", "fired-hit-has-seat", not selected.fired or bool(selected.seats), repr(selected))
    run.record("s12-rfc4299-barriers", {"cases": [name for name, _, _, _ in cases], "positive_cases": len(positives), "fault_cases": len(faults)})

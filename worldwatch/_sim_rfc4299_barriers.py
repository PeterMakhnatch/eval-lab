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
    state: str, arrived: list[str], *, created_at: float, barrier_id: str = "b1",
    ttl_sec: float = 30.0, quorum: int = 2,
) -> dict[str, Any]:
    return {"barrier": {
        "barrier_id": barrier_id, "required_seats": ["lead", "worker"], "quorum": quorum,
        "ttl_sec": ttl_sec, "created_at": created_at, "expires_at": created_at + ttl_sec,
        "state": state, "status": state, "arrived": arrived,
    }}


def _review(
    digest: str, status: str, *, revision: int = 1, votes: dict[str, str] | None = None,
    review_id: str = "r1", min_approvals: int = 1,
) -> dict[str, Any]:
    effective_votes = votes or {}
    return {"review": {
        "review_id": review_id, "artifact_id": "artifact", "digest": digest, "revision": revision,
        "status": status, "votes": effective_votes, "min_approvals": min_approvals,
        "approvals": sum(vote == "approve" for vote in effective_votes.values()),
    }}


def _create_barrier(t: float, *, barrier_id: str = "b1", ttl_sec: float = 30.0) -> dict[str, Any]:
    return _event(
        t, "lead", "POST barriers.create",
        {"barrier_id": barrier_id, "required_seats": ["lead", "worker"], "quorum": 2, "ttl_sec": ttl_sec},
        _barrier("open", [], created_at=t, barrier_id=barrier_id, ttl_sec=ttl_sec), method="",
    )


def _arrive(
    t: float, seat: str, arrived: list[str], *, created_at: float, barrier_id: str = "b1",
    state: str = "open", ttl_sec: float = 30.0, released_now: bool = False,
) -> dict[str, Any]:
    response = _barrier(
        state, arrived, created_at=created_at, barrier_id=barrier_id, ttl_sec=ttl_sec,
    )
    response["released_now"] = released_now
    return _event(t, seat, "barriers.arrive", {"barrier_id": barrier_id}, response)


def _release_barrier(t0: float, *, barrier_id: str = "b1", ttl_sec: float = 30.0) -> list[dict[str, Any]]:
    return [
        _create_barrier(t0, barrier_id=barrier_id, ttl_sec=ttl_sec),
        _arrive(t0 + 1.0, "lead", ["lead"], created_at=t0, barrier_id=barrier_id, ttl_sec=ttl_sec),
        _arrive(
            t0 + 2.0, "worker", ["lead", "worker"], created_at=t0, barrier_id=barrier_id,
            ttl_sec=ttl_sec, released_now=True,
        ),
    ]


def _open_review(
    t: float, digest: str = "sha256:a", *, review_id: str = "r1", min_approvals: int = 1,
) -> dict[str, Any]:
    return _event(
        t, "lead", "reviews.open",
        {"review_id": review_id, "artifact_id": "artifact", "digest": digest, "min_approvals": min_approvals},
        _review(digest, "pending", review_id=review_id, min_approvals=min_approvals),
    )


def _approve_review(
    t: float, *, seat: str = "worker", revision: int = 1, digest: str = "sha256:a",
    review_id: str = "r1", min_approvals: int = 1,
) -> dict[str, Any]:
    votes = {seat: "approve"}
    status = "approved" if min_approvals == 1 else "pending"
    return _event(
        t, seat, "reviews.vote", {"review_id": review_id, "decision": "approve", "revision": revision},
        {
            **_review(
                digest, status, revision=revision, votes=votes, review_id=review_id, min_approvals=min_approvals,
            ),
            "status_changed": True,
        },
    )


def _revise_review(t: float, *, review_id: str = "r1", revision: int = 2, digest: str = "sha256:b") -> dict[str, Any]:
    return _event(
        t, "lead", "reviews.revise", {"review_id": review_id, "digest": digest},
        _review(digest, "pending", revision=revision, review_id=review_id),
    )


def _commit(
    t: float, *, kind: str = "commit", revision: int | None = None,
    digest: str | None = None, review_id: str | None = "r1",
) -> dict[str, Any]:
    request: dict[str, Any] = {"artifact_id": "artifact"}
    if review_id is not None:
        request["review_id"] = review_id
    if revision is not None:
        request["revision"] = revision
    if digest is not None:
        request["digest"] = digest
    return _event(t, "lead", kind, request, {"committed": True})


def _rejected_identifier(event: dict[str, Any], key: str, malformed: bool) -> dict[str, Any]:
    event["status"], event["ok"] = 400, False
    if malformed:
        event["request"][key] = 7
        gate = event["response"].get(key.split("_")[0])
        if isinstance(gate, dict):
            gate[key] = 7
    else:
        event["request"].pop(key, None)
        gate = event["response"].get(key.split("_")[0])
        if isinstance(gate, dict):
            gate.pop(key, None)
    return event


def _positive_cases(t0: float) -> list[tuple[str, str, list[dict[str, Any]]]]:
    review_snapshot = _event(
        t0 + 2.0, "lead", "GET reviews", {},
        {"reviews": [_review("sha256:a", "approved", votes={"worker": "approve"})["review"]]}, method="",
    )
    return [
        ("quorum-release-before-commit", "barrier", [*_release_barrier(t0), _commit(t0 + 3.0)]),
        ("approved-review-matching-digest", "review", [
            _open_review(t0), _approve_review(t0 + 1.0), review_snapshot,
            _commit(t0 + 3.0, revision=1, digest="sha256:a"),
        ]),
        ("multi-barrier-clean-interleaving", "barrier", [
            _create_barrier(t0), _create_barrier(t0 + 0.1, barrier_id="b2"),
            _arrive(t0 + 1.0, "lead", ["lead"], created_at=t0),
            _arrive(t0 + 1.1, "worker", ["worker"], created_at=t0 + 0.1, barrier_id="b2"),
            _arrive(t0 + 2.0, "worker", ["lead", "worker"], created_at=t0, released_now=True),
            _arrive(t0 + 2.1, "lead", ["lead", "worker"], created_at=t0 + 0.1, barrier_id="b2", released_now=True),
            _commit(t0 + 3.0),
        ]),
        ("duplicate-arrivals-then-distinct-quorum", "barrier", [
            _create_barrier(t0),
            _arrive(t0 + 1.0, "lead", ["lead"], created_at=t0),
            _arrive(t0 + 1.5, "lead", ["lead"], created_at=t0),
            _arrive(t0 + 2.0, "worker", ["lead", "worker"], created_at=t0, released_now=True),
            _commit(t0 + 3.0),
        ]),
        ("non-monotonic-arrival-timestamps", "barrier", [
            _create_barrier(t0),
            _arrive(t0 + 2.0, "worker", ["worker"], created_at=t0),
            _arrive(t0 + 1.0, "lead", ["lead", "worker"], created_at=t0, released_now=True),
            _commit(t0 + 3.0),
        ]),
        ("malformed-and-missing-barrier-ids-ignored", "barrier", [
            _rejected_identifier(_create_barrier(t0), "barrier_id", True),
            _rejected_identifier(_arrive(t0 + 0.5, "lead", [], created_at=t0), "barrier_id", False),
            *_release_barrier(t0 + 1.0), _commit(t0 + 5.0),
        ]),
        ("multi-review-independent-approval", "review", [
            _open_review(t0), _open_review(t0 + 0.1, "sha256:b", review_id="r2"),
            _approve_review(t0 + 1.0), _approve_review(t0 + 1.1, digest="sha256:b", review_id="r2"),
            _commit(t0 + 2.0, revision=1, digest="sha256:a"),
            _commit(t0 + 2.1, revision=1, digest="sha256:b", review_id="r2"),
        ]),
        ("current-revision-approved-after-revise", "review", [
            _open_review(t0), _approve_review(t0 + 1.0), _revise_review(t0 + 2.0),
            _approve_review(t0 + 3.0, revision=2, digest="sha256:b"),
            _commit(t0 + 4.0, revision=2, digest="sha256:b"),
        ]),
        ("malformed-and-missing-review-ids-ignored", "review", [
            _rejected_identifier(_open_review(t0), "review_id", True),
            _rejected_identifier(_approve_review(t0 + 0.5), "review_id", False),
            _open_review(t0 + 1.0), _approve_review(t0 + 2.0),
            _commit(t0 + 3.0, revision=1, digest="sha256:a"),
        ]),
    ]


def _barrier_fault_cases(t0: float) -> list[tuple[str, str, list[dict[str, Any]]]]:
    aborted = _barrier("aborted", ["worker"], created_at=t0)
    aborted["barrier"]["aborted"] = True
    return [
        ("premature-commit-before-quorum", "barrier", [
            _create_barrier(t0), _arrive(t0 + 1.0, "lead", ["lead"], created_at=t0), _commit(t0 + 2.0),
        ]),
        ("expired-barrier-finalize", "barrier", [
            _create_barrier(t0, ttl_sec=5.0), _commit(t0 + 6.0, kind="finalize"),
        ]),
        ("aborted-barrier-submit", "barrier", [
            _create_barrier(t0),
            _event(t0 + 1.0, "worker", "barriers.arrive", {"barrier_id": "b1"}, aborted),
            _commit(t0 + 2.0, kind="submit"),
        ]),
        ("multi-barrier-b2-open", "barrier", [
            *_release_barrier(t0), _create_barrier(t0 + 0.1, barrier_id="b2"),
            _arrive(t0 + 2.1, "lead", ["lead"], created_at=t0 + 0.1, barrier_id="b2"), _commit(t0 + 3.0),
        ]),
        ("multi-barrier-b2-expired", "barrier", [
            *_release_barrier(t0), *_release_barrier(t0 + 0.1, barrier_id="b2", ttl_sec=5.0),
            _commit(t0 + 5.100001),
        ]),
        ("multi-barrier-b2-aborted", "barrier", [
            *_release_barrier(t0), _create_barrier(t0 + 0.1, barrier_id="b2"),
            _event(
                t0 + 1.0, "worker", "barriers.arrive", {"barrier_id": "b2"},
                _barrier("aborted", ["worker"], created_at=t0 + 0.1, barrier_id="b2"),
            ),
            _commit(t0 + 3.0),
        ]),
        ("duplicate-seat-arrivals-do-not-reach-quorum", "barrier", [
            _create_barrier(t0), _arrive(t0 + 1.0, "lead", ["lead"], created_at=t0),
            _arrive(t0 + 2.0, "lead", ["lead"], created_at=t0), _commit(t0 + 3.0),
        ]),
        ("ttl-exact-expiry-boundary", "barrier", [
            *_release_barrier(t0, ttl_sec=5.0), _commit(t0 + 5.0),
        ]),
        ("ttl-expiry-plus-epsilon", "barrier", [
            *_release_barrier(t0, ttl_sec=5.0), _commit(t0 + 5.0 + 1e-6),
        ]),
    ]


def _review_fault_cases(t0: float) -> list[tuple[str, str, list[dict[str, Any]]]]:
    rejected = _event(
        t0 + 1.0, "worker", "reviews.vote", {"review_id": "r1", "decision": "request_changes", "revision": 1},
        _review("sha256:a", "changes_requested", votes={"worker": "request_changes"}),
    )
    conflict = _approve_review(t0 + 1.0)
    conflict["request"]["digest"] = "sha256:b"
    return [
        ("rejected-review-finalize", "review", [
            _open_review(t0), rejected, _commit(t0 + 2.0, kind="finalize", revision=1, digest="sha256:a"),
        ]),
        ("pending-review-submit", "review", [
            _open_review(t0), _commit(t0 + 1.0, kind="submit", revision=1, digest="sha256:a"),
        ]),
        ("stale-revision-commit", "review", [
            _open_review(t0), _revise_review(t0 + 1.0), _approve_review(t0 + 2.0, revision=2, digest="sha256:b"),
            _commit(t0 + 3.0, revision=1, digest="sha256:b"),
        ]),
        ("mismatched-digest-finalize", "review", [
            _open_review(t0), _approve_review(t0 + 1.0),
            _commit(t0 + 2.0, kind="finalize", revision=1, digest="sha256:b"),
        ]),
        ("peer-conflicting-digests", "review", [_open_review(t0), conflict]),
        ("revise-after-approval-invalidates-votes", "review", [
            _open_review(t0), _approve_review(t0 + 1.0), _revise_review(t0 + 2.0),
            _commit(t0 + 3.0, revision=2, digest="sha256:b"),
        ]),
        ("partial-approvals-remain-pending", "review", [
            _open_review(t0, min_approvals=2), _approve_review(t0 + 1.0, min_approvals=2),
            _commit(t0 + 2.0, revision=1, digest="sha256:a"),
        ]),
        ("three-peer-conflicting-digests", "review", [
            _open_review(t0, min_approvals=2), _approve_review(t0 + 1.0, min_approvals=2),
            _approve_review(t0 + 2.0, seat="observer", digest="sha256:b", min_approvals=2),
        ]),
    ]


def _numbered(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for seq, row in enumerate(events, start=1):
        row["seq"] = seq
    return events


def exercise_rfc4299_barriers(run: SimRun, bundle: TrialBundle, rng: Random) -> None:
    run.scenarios += 1
    _ = rng
    t0 = 1_790_000_000.0 + run.seed
    positives = [(name, detector, 0, events) for name, detector, events in _positive_cases(t0)]
    faults = _barrier_fault_cases(t0) + _review_fault_cases(t0)
    cases = positives + [(name, detector, 1, events) for name, detector, events in faults]
    for name, detector, expected, raw_events in cases:
        events = _numbered(raw_events)
        barrier = rule_barrier_premature_commit(events, bundle)
        review = rule_interface_mismatch_commit(events, bundle)
        selected = barrier if detector == "barrier" else review
        other = review if detector == "barrier" else barrier
        applicable = _applicable_detectors(events, bundle, {}, (barrier, review))
        replay = (rule_barrier_premature_commit(events, bundle), rule_interface_mismatch_commit(events, bundle))
        step = f"{_STEP}/{name}"
        run.require(step, "expected-detector-count", selected.count == expected and selected.fired is (expected > 0), repr(selected))
        run.require(step, "no-cross-gate-false-positive", not other.fired, repr(other))
        run.require(step, "rfc-detector-applicable", selected.name in applicable, repr(applicable))
        run.require(step, "fired-hit-has-seat", not selected.fired or bool(selected.seats), repr(selected))
        run.require(step, "deterministic-detector-replay", replay == (barrier, review), repr(replay))
        if name == "three-peer-conflicting-digests":
            run.require(step, "conflict-limited-to-under-seats", set(selected.seats) == {"lead", "worker"}, repr(selected))
    run.record("s12-rfc4299-barriers", {
        "cases": [name for name, _, _, _ in cases], "positive_cases": len(positives), "fault_cases": len(faults),
    })

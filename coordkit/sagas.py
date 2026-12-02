from __future__ import annotations

import builtins
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import Any, Protocol

from .barriers import _gate_id, _seat_subset, _seat_tuple
from .codec import Reject, canonical_json, clamp_ttl, clean_str, json_safe, strict_int

MAX_SAGAS, MAX_STEPS, MAX_ERROR_FIELDS = 64, 16, 8
TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC = 1, 300, 3600
MAX_RESOURCE_CHARS, MAX_REASON_CHARS, MAX_NOTICE_CHARS = 128, 200, 2000
MAX_OBJECT_CHARS, MAX_OBJECT_DEPTH, MAX_OBJECT_NODES = 256, 5, 128
SAGA_STATES = ("open", "committed", "compensating", "compensated", "aborted")
ACTIVE_STATES = ("open", "compensating")
STEP_STATES = ("reserved", "committed", "compensating", "compensated")
NOTICE_KINDS = ("saga_committed", "saga_compensating", "saga_aborted", "saga_compensated")
EXPIRY_NOTICE_KIND, EXPIRY_REASON = "saga_expired", "ttl_expired"
SUMMARY_FIELDS = ("saga_id", "initiator", "status", "fence_epoch", "created_at", "deadline", "closed_at", "expired")
BODY_FIELDS: dict[str, frozenset[str]] = {
    "sagas.begin": frozenset({"saga_id", "participants", "ttl_sec", "meta"}),
    "sagas.reserve": frozenset({"saga_id", "step_id", "resource", "compensation_payload", "fence_epoch"}),
    "sagas.commit": frozenset({"saga_id", "fence_epoch"}),
    "sagas.abort": frozenset({"saga_id", "reason"}),
    "sagas.compensate": frozenset({"saga_id", "step_id"}),
}
View = dict[str, Any]
Body = Mapping[str, Any]


def _small_object(raw: Any, error: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise Reject(400, error, reason="not_an_object")
    try:
        safe = json_safe(raw, MAX_OBJECT_DEPTH, MAX_OBJECT_NODES)
        size = len(canonical_json(safe))
    except (TypeError, ValueError):
        raise Reject(400, error, reason="unsafe_or_too_deep", limit=MAX_OBJECT_DEPTH) from None
    if size > MAX_OBJECT_CHARS:
        raise Reject(400, error, reason="too_large", limit=MAX_OBJECT_CHARS)
    assert isinstance(safe, dict)
    return safe


def _view(saga: Mapping[str, Any]) -> View:
    return {**saga, "participants": list(saga["participants"]), "steps": [dict(step) for step in saga["steps"]], "pending_compensations": list(saga["pending_compensations"])}


def _summary(saga: Mapping[str, Any]) -> View:
    steps = saga["steps"]
    assert len(steps) <= MAX_STEPS
    return {
        **{key: saga[key] for key in SUMMARY_FIELDS}, "participants": list(saga["participants"]), "step_count": len(steps),
        "reserved_by": sorted({step["seat"] for step in steps}), "pending_compensations": list(saga["pending_compensations"]),
    }


def _not_open(saga: Mapping[str, Any]) -> Reject:
    return Reject(409, "saga_expired" if saga["expired"] else "saga_not_open", saga_id=saga["saga_id"], saga_status=saga["status"])


def _assert_saga(saga_id: str, saga: Mapping[str, Any], seats: Sequence[str]) -> None:
    steps, status, pending, members = saga["steps"], saga["status"], saga["pending_compensations"], saga["participants"]
    ids, states = [step["step_id"] for step in steps], [step["state"] for step in steps]
    assert saga["saga_id"] == saga_id and status in SAGA_STATES and saga["created_at"] < saga["deadline"] and saga["initiator"] in seats
    assert len(members) >= 1 and set(members) <= set(seats) and len(steps) <= MAX_STEPS and len(set(ids)) == len(ids)
    assert all(step["seat"] in members and step["state"] in STEP_STATES for step in steps)
    assert (saga["closed_at"] is None) == (status in ACTIVE_STATES) and (saga["aborted_at"] is None) == (status in ("open", "committed"))
    assert not saga["expired"] or (saga["abort_reason"] == EXPIRY_REASON and saga["aborted_at"] == saga["deadline"] and saga["aborted_by"] is None)
    if status in ("open", "committed"):
        assert states == ["reserved" if status == "open" else "committed"] * len(steps) and not pending
        assert status == "open" or {step["seat"] for step in steps} == set(members), "a commit needs a reservation from every participant"
    elif status == "aborted":
        assert not steps and not pending
    else:
        done = states.count("compensated")
        assert steps and states == ["compensating"] * (len(steps) - done) + ["compensated"] * done, "compensation runs in reverse reservation order"
        assert pending == ids[: len(steps) - done][::-1] and (status == "compensated") == (not pending)


class SagaLedger:
    def __init__(self, seats: Sequence[str]) -> None:
        self.seats = _seat_tuple(seats)
        self._sagas: dict[str, dict[str, Any]] = {}
        self._locks: dict[str, str] = {}
        self._unannounced: list[dict[str, Any]] = []
        self._epoch = 0

    def _assert_invariants(self) -> None:
        assert len(self._sagas) <= MAX_SAGAS and len(self._unannounced) <= MAX_SAGAS
        epochs, held = [saga["fence_epoch"] for saga in self._sagas.values()], dict[str, str]()
        assert len(set(epochs)) == len(epochs) and all(1 <= epoch <= self._epoch for epoch in epochs)
        for saga_id, saga in self._sagas.items():
            _assert_saga(saga_id, saga, self.seats)
            for step in saga["steps"] if saga["status"] in ACTIVE_STATES else ():
                assert held.setdefault(step["resource"], saga_id) == saga_id, "one active saga holds a resource"
        assert held == self._locks

    def _close(self, saga: dict[str, Any], actor: str | None, reason: str | None, at: float) -> None:
        self._epoch += 1
        for step in saga["steps"]:
            step["state"] = "compensating"
        pending = [step["step_id"] for step in reversed(saga["steps"])]
        saga.update(
            status="compensating" if pending else "aborted", fence_epoch=self._epoch, pending_compensations=pending,
            aborted_by=actor, abort_reason=reason, aborted_at=at, closed_at=None if pending else at,
        )

    def _release(self, saga: Mapping[str, Any]) -> None:
        for step in saga["steps"]:
            if self._locks.get(step["resource"]) == saga["saga_id"]:
                del self._locks[step["resource"]]

    def _expire(self, now: float) -> None:
        due = sorted((saga for saga in self._sagas.values() if saga["status"] == "open" and now >= saga["deadline"]), key=lambda saga: saga["deadline"])
        for saga in due:
            self._close(saga, None, EXPIRY_REASON, saga["deadline"])
            saga["expired"] = True
            self._unannounced.append({
                "saga_id": saga["saga_id"], "saga_status": saga["status"], "fence_epoch": saga["fence_epoch"],
                "deadline": saga["deadline"], "pending_compensations": list(saga["pending_compensations"]),
            })
        assert all(saga["status"] != "open" or now < saga["deadline"] for saga in self._sagas.values())
        self._assert_invariants()

    def _known(self, saga_id: Any, now: float) -> dict[str, Any]:
        self._expire(now)
        name = _gate_id(saga_id, "invalid_saga_id")
        saga = self._sagas.get(name)
        if saga is None:
            raise Reject(404, "unknown_saga", saga_id=name)
        return saga

    def _member(self, actor: str, saga_id: Any, now: float) -> dict[str, Any]:
        assert actor in self.seats
        saga = self._known(saga_id, now)
        if actor != saga["initiator"] and actor not in saga["participants"]:
            raise Reject(403, "not_a_saga_member", saga_id=saga["saga_id"])
        return saga

    def _fenced(self, saga: Mapping[str, Any], fence_epoch: Any) -> None:
        seen, current = strict_int(fence_epoch), saga["fence_epoch"]
        if seen is None:
            raise Reject(400, "invalid_fence_epoch")
        if saga["status"] != "open":
            raise _not_open(saga)
        if seen != current:
            raise Reject(409, "stale_fence_epoch" if seen < current else "future_fence_epoch", saga_id=saga["saga_id"], fence_epoch=seen, current_fence_epoch=current)

    def begin(self, actor: str, saga_id: Any, participants: Any, ttl_sec: Any, meta: Any, now: float) -> View:
        assert actor in self.seats
        self._expire(now)
        name = _gate_id(saga_id, "invalid_saga_id")
        members = _seat_subset(participants, self.seats, "invalid_participants")
        ttl, notes = clamp_ttl(ttl_sec, TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC), _small_object(meta, "invalid_meta")
        if name in self._sagas:
            raise Reject(409, "saga_exists", saga_id=name)
        if len(self._sagas) >= MAX_SAGAS:
            raise Reject(429, "saga_table_full", limit=MAX_SAGAS)
        self._epoch += 1
        self._sagas[name] = {
            "saga_id": name, "initiator": actor, "participants": members, "ttl_sec": ttl, "created_at": now, "deadline": round(now + ttl, 6),
            "status": "open", "fence_epoch": self._epoch, "meta": notes, "steps": [], "pending_compensations": [],
            "closed_at": None, "expired": False, "aborted_by": None, "abort_reason": None, "aborted_at": None,
        }
        self._assert_invariants()
        return _view(self._sagas[name])

    def reserve(self, actor: str, saga_id: Any, step_id: Any, resource: Any, compensation_payload: Any, fence_epoch: Any, now: float) -> dict[str, Any]:
        assert actor in self.seats
        saga = self._known(saga_id, now)
        name = saga["saga_id"]
        if actor not in saga["participants"]:
            raise Reject(403, "not_a_saga_participant", saga_id=name)
        step_name, held = _gate_id(step_id, "invalid_step_id"), clean_str(resource, MAX_RESOURCE_CHARS)
        if held is None:
            raise Reject(400, "invalid_resource", limit=MAX_RESOURCE_CHARS)
        payload = _small_object(compensation_payload, "invalid_compensation_payload")
        self._fenced(saga, fence_epoch)
        if any(step["step_id"] == step_name for step in saga["steps"]):
            raise Reject(409, "step_exists", saga_id=name, step_id=step_name)
        if len(saga["steps"]) >= MAX_STEPS:
            raise Reject(429, "saga_step_limit", saga_id=name, limit=MAX_STEPS)
        holder = self._locks.get(held, name)
        if holder != name:
            raise Reject(409, "resource_locked", resource=held, held_by_saga=holder)
        self._epoch += 1
        step = {
            "step_id": step_name, "seat": actor, "resource": held, "compensation_payload": payload, "reserved_at": now,
            "state": "reserved", "compensated_by": None, "compensated_at": None,
        }
        saga["steps"].append(step)
        saga["fence_epoch"], self._locks[held] = self._epoch, name
        self._assert_invariants()
        return {"saga": _view(saga), "step": dict(step)}

    def commit(self, actor: str, saga_id: Any, fence_epoch: Any, now: float) -> View:
        saga = self._member(actor, saga_id, now)
        self._fenced(saga, fence_epoch)
        missing = sorted(set(saga["participants"]) - {step["seat"] for step in saga["steps"]})
        if missing:
            raise Reject(409, "saga_incomplete", saga_id=saga["saga_id"], missing_participants=missing)
        self._epoch += 1
        for step in saga["steps"]:
            step["state"] = "committed"
        saga.update(status="committed", fence_epoch=self._epoch, closed_at=now)
        self._release(saga)
        self._assert_invariants()
        return _view(saga)

    def abort(self, actor: str, saga_id: Any, reason: Any, now: float) -> View:
        saga = self._member(actor, saga_id, now)
        text = "" if reason is None else clean_str(reason, MAX_REASON_CHARS, allow_empty=True)
        if text is None:
            raise Reject(400, "invalid_reason", limit=MAX_REASON_CHARS)
        if saga["status"] != "open":
            raise _not_open(saga)
        self._close(saga, actor, text or None, now)
        self._assert_invariants()
        return _view(saga)

    def compensate(self, actor: str, saga_id: Any, step_id: Any, now: float) -> dict[str, Any]:
        saga = self._member(actor, saga_id, now)
        name, step_name, pending = saga["saga_id"], _gate_id(step_id, "invalid_step_id"), saga["pending_compensations"]
        step = next((item for item in saga["steps"] if item["step_id"] == step_name), None)
        if step is None:
            raise Reject(404, "unknown_step", saga_id=name, step_id=step_name)
        if actor not in (step["seat"], saga["initiator"]):
            raise Reject(403, "not_the_step_owner", saga_id=name, step_id=step_name)
        if step["state"] == "compensated":
            raise Reject(409, "step_already_compensated", saga_id=name, step_id=step_name)
        if saga["status"] != "compensating":
            raise Reject(409, "saga_not_compensating", saga_id=name, saga_status=saga["status"])
        if pending[0] != step_name:
            raise Reject(409, "compensation_out_of_order", saga_id=name, step_id=step_name, expected_step_id=pending[0])
        self._epoch += 1
        pending.pop(0)
        step.update(state="compensated", compensated_by=actor, compensated_at=now)
        saga["fence_epoch"] = self._epoch
        if not pending:
            saga.update(status="compensated", closed_at=now)
            self._release(saga)
        self._assert_invariants()
        return {"saga": _view(saga), "step": dict(step)}

    def expiry_notices(self, now: float) -> builtins.list[tuple[str, dict[str, Any]]]:
        self._expire(now)
        due, self._unannounced = self._unannounced, []
        out: list[tuple[str, dict[str, Any]]] = []
        for record in due:
            order = ", ".join(record["pending_compensations"])
            tail = f"compensate in order {order}" if order else "aborted with 0 reserved steps"
            out.append((f"saga {record['saga_id']} expired at fence_epoch {record['fence_epoch']}: {tail}", record))
        return out

    def get(self, saga_id: Any, now: float) -> View:
        return _view(self._known(saga_id, now))

    def list(self, now: float) -> builtins.list[View]:
        self._expire(now)
        return [_summary(self._sagas[name]) for name in sorted(self._sagas)]

    def snapshot(self, now: float) -> dict[str, Any]:
        self._expire(now)
        return {
            "epoch": self._epoch, "sagas": [_view(self._sagas[name]) for name in sorted(self._sagas)],
            "locks": dict(sorted(self._locks.items())), "unannounced_expiries": [dict(record) for record in self._unannounced],
        }


class SagaWorld(Protocol):
    sagas: SagaLedger
    now: float

    def queue_notice(self, text: str, kind: str) -> None: ...

    def query_param(self, key: str, default: str | None = None) -> str | None: ...


def _checked(kind: str, body: Body) -> Body:
    unknown = sorted(set(body) - BODY_FIELDS[kind])
    if unknown:
        raise Reject(400, "unknown_field", fields=[name[:64] for name in unknown[:MAX_ERROR_FIELDS]])
    return body


def _notify(w: SagaWorld, saga: View) -> View:
    status, count = saga["status"], len(saga["steps"])
    if status == "committed":
        detail = f"{count} steps reserved by {', '.join(saga['participants'])}; resources released"
    elif status == "compensating":
        detail = f"aborted by {saga['aborted_by']}; compensate in order {', '.join(saga['pending_compensations'])}"
    elif status == "aborted":
        detail = f"aborted by {saga['aborted_by']} with 0 reserved steps"
    else:
        detail = f"{count} steps compensated in reverse reservation order; resources released"
    text, kind = f"saga {saga['saga_id']} {status} at fence_epoch {saga['fence_epoch']}: {detail}", f"saga_{status}"
    assert kind in NOTICE_KINDS and len(text) <= MAX_NOTICE_CHARS and clean_str(text, MAX_NOTICE_CHARS) == text
    w.queue_notice(text, kind)
    return saga


def _compensate(w: SagaWorld, seat: str, body: Body) -> dict[str, Any]:
    out = w.sagas.compensate(seat, body.get("saga_id"), body.get("step_id"), w.now)
    if out["saga"]["status"] == "compensated":
        _notify(w, out["saga"])
    return out


def _read(w: SagaWorld, seat: str) -> dict[str, Any]:
    assert seat in w.sagas.seats
    name = w.query_param("saga_id")
    return {"sagas": w.sagas.list(w.now)} if name is None else {"saga": w.sagas.get(name, w.now)}


def register_saga_routes(w: SagaWorld, route: Callable[[str, str, Callable[..., dict[str, Any]]], None]) -> None:
    def post(kind: str, act: Callable[[str, Body], dict[str, Any]]) -> None:
        assert kind in BODY_FIELDS
        route("POST", kind, lambda seat, body: act(seat, _checked(kind, body)))

    post("sagas.begin", lambda s, b: {"saga": w.sagas.begin(s, b.get("saga_id"), b.get("participants"), b.get("ttl_sec"), b.get("meta"), w.now)})
    post("sagas.reserve", lambda s, b: w.sagas.reserve(s, b.get("saga_id"), b.get("step_id"), b.get("resource"), b.get("compensation_payload"), b.get("fence_epoch"), w.now))
    post("sagas.commit", lambda s, b: {"saga": _notify(w, w.sagas.commit(s, b.get("saga_id"), b.get("fence_epoch"), w.now))})
    post("sagas.abort", lambda s, b: {"saga": _notify(w, w.sagas.abort(s, b.get("saga_id"), b.get("reason"), w.now))})
    post("sagas.compensate", partial(_compensate, w))
    route("GET", "sagas", partial(_read, w))

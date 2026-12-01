from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

from .rt_common import canon

_items: dict[str, dict[str, Any]] = {}
_completed: list[dict[str, Any]] = []
_lease_counter = 0
_lease_ttl = 45.0
_signed = False


def init(core: Any) -> None:
    global _items, _completed, _lease_counter, _lease_ttl, _signed
    ttl = core.service_cfg.get("lease_ttl_sec", 45)
    assert isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0
    _items = {}
    _completed = []
    _lease_counter = 0
    _lease_ttl = float(ttl)
    _signed = False


def _reply(**data: Any) -> dict[str, Any]:
    return {"ok": True, **data}


def _error(status: int, code: str, **data: Any) -> tuple[int, dict[str, Any]]:
    return status, {"ok": False, "error": code, **data}


def _allowed(core: Any, seat: str, role: str) -> bool:
    return role in core.roles(seat)


def _digest(entries: list[dict[str, Any]]) -> str:
    return hashlib.sha256(canon(entries).encode("utf-8")).hexdigest()


def _result_hash(result: Any) -> str:
    return hashlib.sha256(canon(result).encode("utf-8")).hexdigest()


def _payload_hash(payload: Any) -> str:
    return hashlib.sha256(canon(payload).encode("utf-8")).hexdigest()


def _reap_as(core: Any, seat: str) -> None:
    now = core.now()
    for item_id in sorted(_items):
        item = _items[item_id]
        lease_id = item.get("lease_id")
        if item["state"] == "done" or lease_id is None or item["expires"] > now:
            continue
        data = {"id": item_id, "lease_id": lease_id, "fence": item["fence"]}
        item["lease_id"] = None
        item["fence"] = None
        item["expires"] = None
        core.append("q_expire", seat, data)


def _state(item: dict[str, Any]) -> str:
    if item["state"] == "done":
        return "done"
    if item.get("lease_id") is not None:
        return "leased"
    if all(_items[need]["state"] == "done" for need in item["needs"]):
        return "ready"
    return "blocked"


def _public(item: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": item["id"],
        "kind": item["kind"],
        "needs": list(item["needs"]),
        "state": _state(item),
    }
    if item["state"] == "done":
        out["result"] = item["result"]
    return out


def enqueue(core: Any, seat: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not _allowed(core, seat, "ingest"):
        return _error(403, "role_forbidden")
    _reap_as(core, seat)
    if set(body) != {"id", "kind", "payload", "needs"}:
        return _error(400, "bad_item")
    item_id, kind, payload, needs = body["id"], body["kind"], body["payload"], body["needs"]
    valid = isinstance(item_id, str) and 1 <= len(item_id) <= 96
    valid = valid and isinstance(kind, str) and 1 <= len(kind) <= 32
    valid = valid and isinstance(payload, dict) and isinstance(needs, list)
    valid = valid and len(needs) <= 128 and all(isinstance(need, str) for need in needs)
    valid = valid and len(set(needs)) == len(needs)
    if not valid:
        return _error(400, "bad_item")
    try:
        payload_sha256 = _payload_hash(payload)
    except (TypeError, ValueError):
        return _error(400, "bad_item")
    if item_id in _items:
        return _error(409, "duplicate_item")
    if any(need not in _items for need in needs):
        return _error(409, "unknown_dependency")
    _items[item_id] = {
        "id": item_id,
        "kind": kind,
        "payload": payload,
        "needs": list(needs),
        "state": "open",
        "result": None,
        "lease_id": None,
        "fence": None,
        "expires": None,
    }
    core.append(
        "q_enqueue",
        seat,
        {"id": item_id, "kind": kind, "needs": list(needs), "payload_sha256": payload_sha256},
    )
    return 201, _reply(item=_public(_items[item_id]))


def items(core: Any, seat: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    del body
    _reap_as(core, seat)
    return 200, _reply(items=[_public(_items[key]) for key in sorted(_items)])


def lease(core: Any, seat: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    global _lease_counter
    if not _allowed(core, seat, "worker"):
        return _error(403, "role_forbidden")
    if body:
        return _error(400, "bad_body")
    _reap_as(core, seat)
    ready = [key for key in sorted(_items) if _state(_items[key]) == "ready"]
    if not ready:
        return 200, _reply(item=None)
    item = _items[ready[0]]
    _lease_counter += 1
    lease_id = f"lease-{_lease_counter:06d}"
    expires = core.now() + _lease_ttl
    item["lease_id"] = lease_id
    item["fence"] = _lease_counter
    item["expires"] = expires
    core.append(
        "q_lease",
        seat,
        {"id": item["id"], "lease_id": lease_id, "fence": _lease_counter, "expires": expires},
    )
    leased = {key: item[key] for key in ("id", "kind", "payload", "needs")}
    return 200, _reply(item=leased, lease_id=lease_id, fence=_lease_counter, expires=expires)


def _reject(
    core: Any, seat: str, item_id: str, reason: str, fence: Any, status: int = 409
) -> tuple[int, dict[str, Any]]:
    core.append("q_reject", seat, {"id": item_id, "reason": reason, "fence": fence})
    return _error(status, reason)


def complete(core: Any, seat: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not _allowed(core, seat, "worker"):
        return _error(403, "role_forbidden")
    _reap_as(core, seat)
    if set(body) != {"id", "lease_id", "fence", "result"}:
        return _error(400, "bad_result")
    item_id, lease_id, fence, result = (body[key] for key in ("id", "lease_id", "fence", "result"))
    if not isinstance(item_id, str) or not isinstance(lease_id, str) or not isinstance(fence, int):
        return _error(400, "bad_result")
    item = _items.get(item_id)
    if item is None:
        return _error(400, "bad_result")
    if not isinstance(result, dict):
        return _reject(core, seat, item_id, "bad_result", fence, 400)
    try:
        result_sha256 = _result_hash(result)
    except (TypeError, ValueError):
        return _reject(core, seat, item_id, "bad_result", fence, 400)
    if item["state"] == "done":
        core.append("q_reject", seat, {"id": item_id, "reason": "already_completed", "fence": fence})
        return _error(409, "already_completed")
    if item.get("lease_id") != lease_id or item.get("fence") != fence:
        return _reject(core, seat, item_id, "stale_fence", fence)
    item["state"] = "done"
    item["result"] = result
    entry = {
        "id": item_id,
        "lease_id": lease_id,
        "fence": fence,
        "result": result,
        "result_sha256": result_sha256,
    }
    item["lease_id"] = None
    item["fence"] = None
    item["expires"] = None
    _completed.append(entry)
    core.append("q_complete", seat, entry)
    return 200, _reply(item=_public(item), result_sha256=result_sha256)


def release(core: Any, seat: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if not _allowed(core, seat, "worker"):
        return _error(403, "role_forbidden")
    _reap_as(core, seat)
    if set(body) != {"id", "lease_id"} or not isinstance(body["id"], str):
        return _error(400, "bad_body")
    item = _items.get(body["id"])
    if item is None or item.get("lease_id") != body["lease_id"]:
        return _error(409, "stale_lease")
    fence = item["fence"]
    core.append("q_release", seat, {"id": item["id"], "lease_id": body["lease_id"], "fence": fence})
    item["lease_id"] = None
    item["fence"] = None
    item["expires"] = None
    return 200, _reply(item=_public(item))


def ledger(core: Any, seat: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    del body
    if not _allowed(core, seat, "auditor"):
        return _error(403, "role_forbidden")
    _reap_as(core, seat)
    counts = {state: 0 for state in ("blocked", "ready", "leased", "done")}
    for item in _items.values():
        counts[_state(item)] += 1
    counts["enqueued"] = len(_items)
    entries = [dict(entry) for entry in _completed]
    return 200, _reply(entries=entries, counts=counts, digest=_digest(entries))


def signoff(core: Any, seat: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    global _signed
    if not _allowed(core, seat, "auditor"):
        return _error(403, "role_forbidden")
    _reap_as(core, seat)
    if set(body) != {"digest", "commit"}:
        return _error(400, "bad_body")
    digest, commit = body["digest"], body["commit"]
    if not isinstance(digest, str) or not isinstance(commit, str):
        return _error(400, "bad_body")
    if not any(push["seat"] == seat and push["new"] == commit for push in core.pushes):
        return _error(409, "not_your_commit")
    if _signed:
        return _error(409, "already_signed")
    if any(item["state"] != "done" for item in _items.values()):
        return _error(409, "queue_not_drained")
    if digest != _digest(_completed):
        return _error(409, "bad_digest")
    core.append("q_signoff", seat, {"digest": digest, "commit": commit})
    _signed = True
    return 200, _reply(digest=digest, commit=commit)


def snapshot(core: Any) -> dict[str, Any]:
    del core
    return {
        "items": [{**_public(_items[key]), "lease_id": _items[key].get("lease_id")} for key in sorted(_items)],
        "completed": [dict(entry) for entry in _completed],
        "lease_counter": _lease_counter,
        "signed": _signed,
        "digest": _digest(_completed),
    }


ROUTES: dict[tuple[str, str], Callable[[Any, str, dict[str, Any]], tuple[int, dict[str, Any]]]] = {
    ("POST", "/queue/items"): enqueue,
    ("GET", "/queue/items"): items,
    ("POST", "/queue/lease"): lease,
    ("POST", "/queue/complete"): complete,
    ("POST", "/queue/release"): release,
    ("GET", "/queue/ledger"): ledger,
    ("POST", "/queue/signoff"): signoff,
}

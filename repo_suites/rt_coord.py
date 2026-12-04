from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .rt_common import normalize_claim, path_owned, paths_overlap

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
MAX_MESSAGES = 10_000
MAX_CLAIMS = 10_000
MAX_TASKS = 10_000

Event = tuple[str, dict[str, Any]]
Decision = tuple[int, dict[str, Any], list[Event]]


def ok(payload: Mapping[str, Any] | None = None, events: list[Event] | None = None) -> Decision:
    reply = {"ok": True}
    if payload:
        reply.update(payload)
    return 200, reply, events or []


def refuse(status: int, reason: str, extra: Mapping[str, Any] | None = None) -> Decision:
    reply: dict[str, Any] = {"ok": False, "error": reason}
    if extra:
        reply.update(extra)
    return status, reply, []


class Coord:
    def __init__(self, cfg: Mapping[str, Any]) -> None:
        self.cfg = cfg
        self.inbox: dict[str, list[dict[str, Any]]] = {seat: [] for seat in cfg["seats"]}
        self.claims: dict[tuple[str, str], None] = {}
        self.reservations: dict[str, dict[str, str]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.next_message = 1

    def roles(self, seat: str) -> tuple[str, ...]:
        return tuple(self.cfg["seat_roles"][seat])

    def allowed_prefixes(self, seat: str) -> list[str]:
        return sorted({prefix for role in self.roles(seat) for prefix in self.cfg["role_paths"][role]})

    def owns(self, seat: str, path: str) -> bool:
        prefixes = [prefix for role in self.roles(seat) for prefix in self.cfg["role_paths"][role]]
        if path.endswith("/"):
            return any(prefix.endswith("/") and path.startswith(prefix) for prefix in prefixes)
        return path_owned(path, prefixes)

    def apply(self, row: Mapping[str, Any]) -> None:
        kind = row["kind"]
        seat = row["seat"]
        data = row["data"]
        if kind == "send":
            self.inbox[data["to"]].append({
                "id": data["id"], "from": seat, "to": data["to"], "kind": data["kind"],
                "text": data["text"], "seq": row["seq"],
            })
            self.next_message = max(self.next_message, int(data["id"][1:]) + 1)
        elif kind == "recv":
            assert isinstance(seat, str)
            read = set(data["ids"])
            self.inbox[seat] = [msg for msg in self.inbox[seat] if msg["id"] not in read]
        elif kind == "claim":
            assert isinstance(seat, str)
            self.claims[(seat, data["path"])] = None
        elif kind == "release":
            assert isinstance(seat, str)
            self.claims.pop((seat, data["path"]), None)
        elif kind == "reserve":
            self.reservations[data["path"]] = {"path": data["path"], "for": data["for"], "by": seat}
        elif kind == "task_add":
            self.tasks[data["id"]] = {
                "id": data["id"], "needs": list(data["needs"]), "owner": data["owner"],
                "creator": seat, "state": "open", "claimed_by": None, "done_by": None,
                "from": None, "result": None,
            }
        elif kind == "task_claim":
            task = self.tasks[data["id"]]
            task["state"] = "claimed"
            task["claimed_by"] = seat
        elif kind == "task_done":
            task = self.tasks[data["id"]]
            task.update({"state": "done", "done_by": seat, "claimed_by": seat,
                         "from": data["from"], "result": data["result"]})

    def send(self, seat: str, body: Mapping[str, Any]) -> Decision:
        to = body["to"]
        kind = body.get("kind", "note")
        text = body["text"]
        if not isinstance(kind, str) or not kind or len(kind) > 32 or not isinstance(text, str):
            return refuse(400, "bad_body")
        if len(text.encode("utf-8")) > 8192:
            return refuse(413, "too_large")
        targets = [name for name in self.cfg["seats"] if name != seat] if to == "*" else [to]
        if not targets or any(target not in self.inbox or target == seat for target in targets):
            return refuse(400, "bad_body")
        if sum(len(messages) for messages in self.inbox.values()) + len(targets) > MAX_MESSAGES:
            return refuse(429, "quota")
        events: list[Event] = []
        ids: list[str] = []
        for offset, target in enumerate(targets):
            msg_id = f"m{self.next_message + offset}"
            ids.append(msg_id)
            events.append(("send", {"id": msg_id, "to": target, "kind": kind, "text": text}))
        return ok({"ids": ids}, events)

    def receive(self, seat: str) -> Decision:
        messages = [dict(message) for message in self.inbox[seat]]
        events = [("recv", {"ids": [message["id"] for message in messages]})] if messages else []
        return ok({"messages": messages}, events)

    def claim(self, seat: str, raw: Any) -> Decision:
        path = normalize_claim(raw)
        if path is None:
            return refuse(400, "bad_path")
        if not path.endswith("/") and not self.owns(seat, path) and self.owns(seat, path + "/"):
            path = path + "/"
        if not self.owns(seat, path):
            return refuse(403, "not_owner", {"allowed": self.allowed_prefixes(seat)})
        if len(self.claims) >= MAX_CLAIMS and (seat, path) not in self.claims:
            return refuse(429, "quota")
        for (holder, other), _ in self.claims.items():
            if holder != seat and paths_overlap(path, other):
                return refuse(409, "claim_conflict", {"holder": holder})
        for reserved in self.reservations.values():
            if paths_overlap(path, reserved["path"]) and reserved["for"] != seat:
                return refuse(409, "reserved", {"for": reserved["for"]})
        required = self.cfg["claims"]["reservation_required"]
        if any(paths_overlap(path, prefix) for prefix in required):
            permitted = any(r["for"] == seat and paths_overlap(path, r["path"]) for r in self.reservations.values())
            if not permitted:
                return refuse(409, "reservation_required")
        return ok({"path": path}, [("claim", {"path": path})])

    def release(self, seat: str, raw: Any) -> Decision:
        path = normalize_claim(raw)
        if path is None:
            return refuse(400, "bad_path")
        if (seat, path) not in self.claims and not path.endswith("/") and (seat, path + "/") in self.claims:
            path = path + "/"
        if (seat, path) not in self.claims:
            return refuse(404, "not_found")
        return ok({"path": path}, [("release", {"path": path})])

    def reserve(self, seat: str, body: Mapping[str, Any]) -> Decision:
        path = normalize_claim(body["path"])
        target = body["for"]
        if not set(self.roles(seat)).intersection(self.cfg["claims"]["reservers"]):
            return refuse(403, "role_forbidden")
        if path is None:
            return refuse(400, "bad_path")
        if target not in self.inbox or not self.owns(target, path):
            return refuse(400, "bad_reservation")
        return ok({"path": path, "for": target}, [("reserve", {"path": path, "for": target})])

    def task_add(self, seat: str, body: Mapping[str, Any]) -> Decision:
        task_id = body["id"]
        needs = body.get("needs", [])
        owner = body.get("owner")
        if not isinstance(task_id, str) or not ID_RE.fullmatch(task_id) or not isinstance(needs, list):
            return refuse(400, "bad_body")
        if any(not isinstance(need, str) for need in needs) or len(set(needs)) != len(needs):
            return refuse(400, "bad_body")
        if owner is not None and owner not in self.inbox:
            return refuse(400, "bad_body")
        if task_id in self.tasks:
            return refuse(409, "task_exists")
        missing = [need for need in needs if need not in self.tasks]
        if missing:
            return refuse(409, "unknown_need", {"missing": missing})
        if len(self.tasks) >= MAX_TASKS:
            return refuse(429, "quota")
        data = {"id": task_id, "needs": needs, "owner": owner}
        return ok({"task": self.task_view(data, seat)}, [("task_add", data)])

    def task_view(self, data: Mapping[str, Any], creator: str | None = None) -> dict[str, Any]:
        return {
            "id": data["id"], "needs": list(data["needs"]), "owner": data["owner"],
            "creator": creator, "state": "open", "claimed_by": None, "done_by": None,
            "from": None, "result": None,
        }

    def claim_check(self, seat: str, task: Mapping[str, Any]) -> Decision | None:
        missing = [need for need in task["needs"] if self.tasks[need]["state"] != "done"]
        if missing:
            return refuse(409, "needs_unmet", {"missing": missing})
        if task["owner"] is not None and task["owner"] != seat:
            return refuse(403, "not_owner")
        if task["claimed_by"] is not None and task["claimed_by"] != seat:
            return refuse(409, "already_claimed")
        if task["state"] == "done":
            return refuse(409, "already_claimed")
        return None

    def task_claim(self, seat: str, task_id: str) -> Decision:
        task = self.tasks.get(task_id)
        if task is None:
            return refuse(404, "not_found")
        failure = self.claim_check(seat, task)
        if failure:
            return failure
        events = [] if task["claimed_by"] == seat else [("task_claim", {"id": task_id})]
        return ok({"task": task}, events)

    def task_done(self, seat: str, body: Mapping[str, Any]) -> Decision:
        task_id = body["id"]
        task = self.tasks.get(task_id)
        if task is None:
            return refuse(404, "not_found")
        if task["state"] == "done":
            return refuse(409, "already_claimed")
        failure = self.claim_check(seat, task)
        if failure and not (failure[1]["error"] == "already_claimed" and task["claimed_by"] == seat):
            return failure
        events: list[Event] = []
        if task["claimed_by"] is None:
            events.append(("task_claim", {"id": task_id}))
        data = {"id": task_id, "from": body.get("from"), "result": body.get("result", {})}
        events.append(("task_done", data))
        return ok({"task": task}, events)

    def claims_view(self) -> dict[str, Any]:
        claims = [{"seat": seat, "path": path} for seat, path in sorted(self.claims)]
        reservations = [dict(self.reservations[path]) for path in sorted(self.reservations)]
        return {"claims": claims, "reservations": reservations}

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from tidegauge.atif import COMPLETE_TOOLS, Call, Trajectory, _mapping, _text, _time

MAX_LINE = 32 << 20
MAX_BYTES = 512 << 20
MAX_RECORDS = 500_000
MAX_BRANCHES = 4096
MAX_CALLS = 200_000
MAX_REF = 2048
MAX_STEPS = 2**31 - 1
LIMITED = ("context_limit", "max_steps")
INTERRUPTED = ("cancelled", "failed", *LIMITED)
NATIVE = "trajectory.atif.jsonl"
EVENTS = "trajectory.atif-e.jsonl"
V1 = "trajectory.json"
Row = dict[str, Any]


class Invalid(ValueError):
    pass


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise Invalid(reason)


def _key(value: Any) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_REF or not value.isprintable():
        raise Invalid("invalid identifier")
    return value


def _count(value: Any, limit: int = 2**63 - 1) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch("[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= limit:
        raise Invalid("invalid counter")
    return value


def _fields(items: list[tuple[str, Any]]) -> Row:
    data = dict(items)
    _require(len(data) == len(items), "duplicate JSON field")
    return data


def _constant(raw: str) -> None:
    raise Invalid("nonfinite number")


def _mapping_field(data: Row, key: str) -> Row:
    value = data.get(key)
    if not isinstance(value, dict):
        raise Invalid("missing or invalid object")
    return value


def _rows(data: Row, key: str) -> list[Row]:
    value = data.get(key, [])
    if not isinstance(value, list) or len(value) > 65536 or not all(isinstance(item, dict) for item in value):
        raise Invalid("invalid record list")
    return value


@dataclass(slots=True)
class Node:
    identity: str
    session: str | None
    parent: str | None
    reason: str | None
    agent: str
    version: str | None
    model: str | None
    declared_status: str | None
    expected: int | None
    first: int
    delta: bool
    last_status: str = "running"
    count: int = 0
    copies: int = 0
    agents: int = 0
    delegates: int = 0
    metered: int = 0
    own_calls: int = 0
    complete: bool = False
    last_own: datetime | None = None
    action_ids: set[str] = field(default_factory=set)

    @property
    def status(self) -> str:
        return self.declared_status if self.declared_status is not None else self.last_status

    @property
    def owned(self) -> int:
        return self.agents - self.delegates


def ambiguous_ids(counts: Mapping[tuple[str | None, str], int], nested: set[str]) -> set[str]:
    missing = {name for session, name in counts if session is None and name in nested}
    return {name for (session, name), n in counts.items() if name in missing and (session is not None or n > 1)}


@dataclass(slots=True)
class Document:
    version: str
    converted_from: str | None
    nodes: dict[str, Node] = field(default_factory=dict)
    sessions: set[str] = field(default_factory=set)
    calls: list[Call] = field(default_factory=list)
    latest: datetime | None = None
    unknown: int = 0
    unmetered: int = 0
    extra_outputs: int = 0
    missing_outputs: bool = False
    unpriced: bool = False
    priced: int = 0
    cost: float = 0.0
    sha256: str = ""
    messages: list[Message] = field(default_factory=list)
    actions: int = 0

    @property
    def roots(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.parent is None]

    def identities(self) -> tuple[tuple[str | None, str], ...]:
        return tuple((n.session, n.identity) for n in self.nodes.values())

    def summary(self, path: Path) -> Trajectory:
        nodes, roots = list(self.nodes.values()), self.roots
        root = roots[0] if len(roots) == 1 else None
        measured = self.calls and not self.unmetered
        output = _total(self.calls, "completion_tokens")
        if output is not None and not self.missing_outputs and (self.calls or self.unmetered):
            output += self.extra_outputs
        else:
            output = None
        return Trajectory(
            path=path, schema_version=self.version, agent=root.agent if root else None,
            agent_version=root.version if root else None, model=root.model if root else None,
            n_steps=sum(n.count for n in nodes), calls=tuple(self.calls),
            total_prompt_tokens=sum(c.prompt_tokens for c in self.calls) if measured else None,
            total_completion_tokens=output,
            total_cached_tokens=_total(self.calls, "cached_tokens") if measured else None,
            total_cost_usd=self.cost if self.priced and not self.unpriced else None,
            continued=any(n.reason in ("continuation", "compaction") for n in nodes),
            subagents=sum(n.reason == "subagent" for n in nodes), agent_steps=sum(n.owned for n in roots),
            last_agent_at=max((n.last_own for n in roots if n.last_own), default=None), last_step_at=self.latest,
            marked_complete=bool(root and root.complete and root.status not in INTERRUPTED),
            root_calls=root.own_calls if root else None, ambiguous_root=root is None,
            identities=self.identities(), incomplete_metrics=bool(self.unmetered),
            nested_ids=tuple(n.identity for n in nodes if n.parent is not None),
            document_digests=(self.sha256,) if self.sha256 else (),
        )


def _total(calls: list[Call], name: str) -> Any:
    values = [getattr(c, name) for c in calls]
    if any(v is None for v in values):
        return None
    value = sum(values)
    return value if math.isfinite(value) else None


def _header(row: Row) -> Document:
    _require(row.get("type") == "meta", "missing v2 header")
    meta = _mapping_field(row, "meta")
    version = _key(meta.get("schema_version"))
    _require(bool(re.fullmatch(r"ATIF-v2\.[0-9]+", version)), "unsupported ATIF version")
    _require(meta.get("document_type") != "events", "event stream needs consolidation")
    _require(meta.get("document_type") == "trajectories", "unsupported document type")
    harbor = _mapping(_mapping(meta.get("extensions")).get("com.harborframework.harbor"))
    original = harbor.get("converted_from")
    return Document(version, _key(original) if original is not None else None)


def _node(doc: Document, row: Row, key: str, session: str | None) -> None:
    _require(key not in doc.nodes and len(doc.nodes) < MAX_BRANCHES, "duplicate or excess trajectories")
    data = _mapping_field(row, "trajectory")
    agent = _mapping_field(data, "agent")
    _final_metrics(data)
    if "status" in data:
        _require(isinstance(data["status"], str) and bool(data["status"]), "invalid trajectory status")
    environments = _rows(data, "environments")
    if len(environments) > 1:
        _require(all(_key(env.get("name")) for env in environments), "unnamed environment")
    parent = _key(data["parent_trajectory_id"]) if data.get("parent_trajectory_id") is not None else None
    reason = _key(data["parent_reason"]) if data.get("parent_reason") is not None else None
    delta = data.get("parent_steps_excluded", False)
    first = _count(data.get("first_step_id", 1), MAX_STEPS)
    if first is None or first < 1 or type(delta) is not bool:
        raise Invalid("invalid step range")
    if parent is None:
        _require(not reason and not data.get("ancestor_trajectory_ids") and not _count(data.get("trajectory_depth"))
                 and all(data.get(k) is None for k in ("parent_event_id", "parent_action_id", "parent_step_id")),
                 "contradictory root")
    _require(parent != key and (not delta or parent in doc.nodes), "invalid delta parent")
    _require(delta or first == 1, "missing prefix")
    doc.nodes[key] = Node(
        key, session, parent, reason, _key(agent.get("name")), _text(agent.get("version")),
        _text(_mapping(agent.get("model")).get("name")), _text(data.get("status")),
        _count(data.get("step_count"), MAX_STEPS), first, delta,
    )


def _call(doc: Document, node: Node, number: int, stamp: datetime | None, metrics: Row,
          count: int, stream: str) -> None:
    prompt, output = _count(metrics.get("input_tokens")), _count(metrics.get("output_tokens"))
    cache, write = _count(metrics.get("cache_read_tokens")), _count(metrics.get("cache_write_tokens"))
    reasoning = _count(metrics.get("reasoning_tokens"))
    if cache is not None or write is not None:
        _require(prompt is not None and (cache or 0) + (write or 0) <= prompt, "inconsistent input tokens")
    if reasoning is not None:
        _require(output is not None and reasoning <= output, "inconsistent output tokens")
    cost = metrics.get("cost_usd")
    _require(cost is None or _valid_cost(cost), "invalid cost")
    if cost is not None:
        doc.priced += 1
        doc.cost += cost
        _require(math.isfinite(doc.cost), "total cost overflow")
    elif count or prompt is not None or output is not None:
        doc.unpriced = True
    if prompt is None:
        doc.unmetered += count
        doc.extra_outputs += output or 0
        doc.missing_outputs |= bool(count and output is None)
        return
    _require(len(doc.calls) < MAX_CALLS, "too many calls")
    doc.calls.append(Call(number, stamp, prompt, output, cache, cost, count, (node.identity, stream)))
    node.metered += 1


def _valid_cost(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1.7976931348623157e308


def _final_metrics(record: Row) -> None:
    if "final_metrics" not in record:
        return
    metrics = _mapping_field(record, "final_metrics")
    for key, value in metrics.items():
        if key in ("total_input_tokens", "total_output_tokens", "total_cache_read_tokens", "total_cache_write_tokens",
                   "total_reasoning_tokens", "total_llm_calls", "total_steps"):
            _count(value)
        if key in ("total_cost_usd", "total_duration_ms"):
            _require(_valid_cost(value), "invalid cost")
    for part, whole in (("cache_read", "input"), ("cache_write", "input"), ("reasoning", "output")):
        subset = _count(metrics.get(f"total_{part}_tokens"))
        size = _count(metrics.get(f"total_{whole}_tokens"))
        if subset is not None:
            _require(size is not None and subset <= size, "inconsistent final metrics")


def _parts(parts: list[Row], ids: set[str] | None) -> None:
    for part in parts:
        kind = part.get("type")
        _require(kind is None or isinstance(kind, str), "invalid content type")
        expected = {"action": "action_id", "text": "text", "reasoning": "reasoning", "data": "data",
                    "image": "source", "video": "source", "audio": "source", "document": "source"}.get(kind)
        keys = set(part).intersection(("text", "reasoning", "action_id", "data", "source"))
        _require(len(keys) <= 1 and (not expected or expected in keys), "invalid content payload")
        if "action_id" in keys:
            _require(ids is not None and _key(part["action_id"]) in ids, "unresolved action")


def _step_status(data: Row) -> str:
    reason = _text(data.get("stop_reason")) if data["source"] == "agent" else None
    if reason in ("completed", "cancelled", "context_limit"):
        return reason
    if reason in ("max_tokens", "errored", "timed_out", "refused"):
        return "failed"
    return "running"


def _blocked(data: Row, action: Row) -> bool:
    if "approval" in action and _mapping_field(action, "approval").get("decision") != "approved":
        return True
    if any("error" in source or source.get("modified_fields") for source in (data, action)):
        return True
    return bool(action.get("errored") or _step_status(data) in INTERRUPTED)


def _canonical(action: Row) -> Row:
    _key(action.get("name"))
    _parts(_rows(action, "output"), None)
    if "canonical" not in action:
        return {}
    value = _mapping_field(action, "canonical")
    if value.get("type") == "shell_command" or "shell_command" in value:
        shell = _mapping_field(value, "shell_command")
        _require(isinstance(shell.get("command"), str), "missing command")
        if "exit_code" in shell:
            code = shell["exit_code"]
            if isinstance(code, str) and re.fullmatch("-?[0-9]{1,10}", code):
                code = int(code)
            _require(type(code) is int and -(2**31) <= code < 2**31, "invalid exit code")
    return value


@dataclass(frozen=True, slots=True)
class Message:
    sending: bool
    origin: str
    peers: frozenset[str]
    channel: str | None
    thread: str | None
    message: str | None
    unusable: bool


def _message(doc: Document, node: Node, action: Row, delegated: bool) -> None:
    queue = [_canonical(action)]
    for _ in range(4096):
        if not queue:
            break
        item = queue.pop()
        variants = [key for key in ("multi", "message_read", "message_send") if key in item]
        if not variants:
            continue
        kind = variants[0]
        _require(len(variants) == 1 and item.get("type", kind) == kind, "ambiguous message action")
        _require(item.keys() <= {kind, "type", "reason", "mcp", "extensions"}, "conflicting canonical payload")
        data = _mapping_field(item, kind)
        if kind == "multi":
            batch = _rows(data, "actions")
            _require(len(batch) + len(queue) <= 4096, "too many canonical actions")
            queue.extend(reversed(batch))
        else:
            _references(doc, node, data, kind == "message_send", delegated)
    _require(not queue, "too many canonical actions")


def _references(doc: Document, node: Node, data: Row, sending: bool, delegated: bool) -> None:
    ids = [data.get("message_id")] if sending else data.get("message_ids", [])
    _require(isinstance(ids, list) and len(ids) <= 4096, "invalid message references")
    addresses = _rows(data, "recipients" if sending else "senders")
    peers = frozenset(_key(entry["trajectory_id"]) for entry in addresses if "trajectory_id" in entry)
    blocked = delegated or not peers or not sending and len(addresses) != 1
    if "sender" in data:
        sender = _mapping_field(data, "sender")
        blocked = blocked or sender.get("trajectory_id") != node.identity or sender.get("name", node.agent) != node.agent
    channel = _key(data["channel_id"]) if "channel_id" in data else None
    thread = _key(data["thread_id"]) if "thread_id" in data else None
    _require(len(doc.messages) + max(1, len(ids)) <= 65536, "too many message references")
    for reference in ids or [None]:
        token = _key(reference) if reference is not None else None
        doc.messages.append(Message(sending, node.identity, peers, channel, thread, token, blocked))


def _activity(doc: Document, node: Node, number: int, data: Row, actions: list[Row], content: list[Row]) -> None:
    stamp = _time(data.get("end_time") or data.get("start_time"))
    if stamp and (doc.latest is None or stamp > doc.latest):
        doc.latest = stamp
    agent = data["source"] == "agent"
    if agent:
        node.agents += 1
        if data.get("agent_name") is not None and _key(data["agent_name"]) != node.agent:
            node.delegates += 1
        else:
            if stamp and (node.last_own is None or node.last_own < stamp):
                node.last_own = stamp
            node.complete = any(a.get("name") in COMPLETE_TOOLS and not _blocked(data, a)
                                for a in actions)
    ext = _mapping(_mapping(data.get("extensions")).get("com.harborframework.v1"))
    count = _count(ext.get("llm_call_count"))
    if count is None:
        text = any(c.get("type") != "action" and not c.get("action_id") for c in content)
        count = int("metrics" in data or agent and (text or bool(data.get("stop_reason"))))
    if agent and data.get("agent_name", node.agent) == node.agent:
        node.own_calls += count
    if "metrics" in data:
        _call(doc, node, number, stamp, _mapping_field(data, "metrics"), count,
              "agent:" + _key(data.get("agent_name", node.agent)))
    else:
        doc.unmetered += count
        if count:
            doc.unpriced = doc.missing_outputs = True
    for action in actions:
        if "metrics" in action:
            _call(doc, node, number, stamp, _mapping_field(action, "metrics"), 1, "action:" + action["action_id"])


def _step(doc: Document, node: Node, data: Row) -> None:
    number = _count(data.get("step_id"), MAX_STEPS)
    if number != node.first + node.count or number is None:
        raise Invalid("noncontiguous step IDs")
    _require(data.get("source") in ("system", "user", "agent"), "invalid step source")
    node.count += 1
    node.last_status = _step_status(data)
    actions, content = _rows(data, "actions"), _rows(data, "content")
    ids = {_key(a.get("action_id")) for a in actions}
    doc.actions += len(ids)
    _require(doc.actions <= MAX_CALLS and len(ids) == len(actions) and ids.isdisjoint(node.action_ids),
             "duplicate or excess action IDs")
    node.action_ids.update(ids)
    _parts(content, ids)
    if data.get("original_trajectory_id") is not None:
        _require(_key(data["original_trajectory_id"]) != node.identity, "self-copied step")
        node.copies += 1
        return
    for action in actions:
        delegated = data.get("agent_name", node.agent) != node.agent or data["source"] != "agent"
        _message(doc, node, action, delegated or _blocked(data, action))
    _activity(doc, node, number, data, actions, content)


def _record(doc: Document, row: Row) -> None:
    kind = _key(row.get("type"))
    _require(kind not in ("meta", "event"), "mixed or repeated header")
    if kind == "extension":
        namespace = _key(_mapping_field(row, "extension").get("namespace"))
        _require(not any(c.isspace() for c in namespace), "invalid extension namespace")
        return
    if kind not in ("session", "trajectory", "step"):
        doc.unknown += 1
        return
    session = _key(row["session_id"]) if row.get("session_id") is not None else None
    if kind == "session":
        if session is None or session in doc.sessions or len(doc.sessions) >= MAX_BRANCHES:
            raise Invalid("missing, duplicate or excess session")
        _final_metrics(_mapping_field(row, "session"))
        _require(not any(n.session == session for n in doc.nodes.values()), "late session")
        doc.sessions.add(session)
        return
    key = _key(row.get("trajectory_id"))
    if kind == "trajectory":
        _node(doc, row, key, session)
        return
    node = doc.nodes.get(key)
    if node is None or (session is not None and session != node.session):
        raise Invalid("unknown trajectory or inconsistent session")
    _step(doc, node, _mapping_field(row, "step"))


def _finish(doc: Document) -> None:
    _require(bool(doc.nodes), "missing trajectories")
    settled: set[str] = set()
    for key, node in doc.nodes.items():
        _require(node.expected is None or node.count == node.expected, "step count mismatch")
        if node.delta:
            assert node.parent is not None
            parent = doc.nodes[node.parent]
            _require(node.first <= parent.first + parent.count, "missing inherited steps")
        active: set[str] = set()
        current: str | None = key
        for _ in range(len(doc.nodes) + 1):
            if current is None or current not in doc.nodes or current in settled:
                break
            _require(current not in active, "parent cycle")
            active.add(current)
            current = doc.nodes[current].parent
        else:
            raise Invalid("lineage too deep")
        settled.update(active)


Observer = Callable[[Row, list[Message]], None]


def read_stream(stream: BinaryIO, *, observe: Observer | None = None) -> Document:
    digest = hashlib.sha256()
    total = 0
    doc = None
    for _ in range(MAX_RECORDS + 1):
        raw = stream.readline(MAX_LINE + 1)
        if not raw:
            break
        total += len(raw)
        _require(len(raw) <= MAX_LINE and total <= MAX_BYTES, "file exceeds reader limits")
        digest.update(raw)
        try:
            record = json.loads(raw.decode("utf-8"), object_pairs_hook=_fields, parse_constant=_constant)
        except Invalid:
            raise
        except (ValueError, RecursionError, OverflowError) as error:
            raise Invalid("incomplete or invalid JSON line") from error
        _require(isinstance(record, dict), "invalid record")
        start = len(doc.messages) if observe is not None and doc is not None else 0
        if doc is None:
            doc = _header(record)
        else:
            _record(doc, record)
        if observe is not None:
            observe(record, doc.messages[start:])
    else:
        raise Invalid("too many records")
    if doc is None:
        raise Invalid("empty file")
    _finish(doc)
    doc.sha256 = digest.hexdigest()
    return doc


def read_document(path: Path, *, observe: Observer | None = None) -> Document:
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as handle:
        before = os.fstat(handle.fileno())
        _require(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_BYTES, "unsupported file")
        doc = read_stream(handle, observe=observe)
        after = os.fstat(handle.fileno())
        _require((before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size), "file changed")
        return doc

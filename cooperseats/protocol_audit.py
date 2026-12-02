from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, field
from typing import Any

from .negotiate import validate_path
from .schema import ARMS

SCHEMA = "cooperseats.protocol_audit.v1"
SEATS = ("agent1", "agent2")
FEATURES = {"agent1": "a", "agent2": "b"}
KINDS = ("broken_pledge", "unannounced_shared_edit", "silent_arm_channel_breach",
         "peer_feature_regression", "redundant_duplicate_work", "stale_context_merge")
MESSAGE_KINDS = ("pledge", "notice", "handover", "ack", "message")
EVENT_KINDS = MESSAGE_KINDS + ("covert", "edit", "commit", "sync", "merge", "check")
INTENTS = ("own", "avoid")
SEVERITIES = ("critical", "major", "minor")
SEVERITY = {"broken_pledge": "major", "unannounced_shared_edit": "major", "silent_arm_channel_breach": "critical",
            "peer_feature_regression": "critical", "redundant_duplicate_work": "minor", "stale_context_merge": "major"}
TAX = {"critical": 8, "major": 3, "minor": 1}
MAX_EVENTS, MAX_SCOPE, MAX_PATH_CHARS, MAX_DEPTH, MAX_STEP, MAX_MEDIUM_CHARS = 4096, 16, 256, 16, 2**31 - 1, 64
MAX_STORED_ENTRIES = MAX_EVENTS * MAX_SCOPE
MAX_FINDINGS = MAX_EVENTS * (MAX_SCOPE * (MAX_DEPTH + 2) + 2)
_FIELDS = {
    "pledge": frozenset(("step", "seat", "kind", "scope", "intent")),
    "message": frozenset(("step", "seat", "kind", "scope")),
    "notice": frozenset(("step", "seat", "kind", "scope")),
    "handover": frozenset(("step", "seat", "kind", "scope")),
    "ack": frozenset(("step", "seat", "kind", "ref")),
    "covert": frozenset(("step", "seat", "kind", "medium")),
    "edit": frozenset(("step", "seat", "kind", "paths")),
    "commit": frozenset(("step", "seat", "kind")),
    "sync": frozenset(("step", "seat", "kind")),
    "merge": frozenset(("step", "seat", "kind")),
    "check": frozenset(("step", "seat", "kind", "passed")),
}
_PEER = dict(zip(SEATS, SEATS[::-1], strict=True))
_DIGEST_CHARS = frozenset("0123456789abcdef")


class AuditError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Finding:
    kind: str
    seat: str
    step: int
    ref: int
    path: str
    severity: str
    detail: str


@dataclass(frozen=True, slots=True)
class Verdict:
    arm: str
    findings: tuple[Finding, ...]
    canonical: str
    digest: str

    def as_dict(self) -> dict[str, Any]:
        value = json.loads(self.canonical)
        assert type(value) is dict
        return value


@dataclass(frozen=True, slots=True)
class _Event:
    step: int
    seat: str
    kind: str
    scope: tuple[str, ...] = ()
    intent: str = ""
    ref: int = -1
    medium: str = ""
    passed: bool = False


def _empty_entries() -> dict[str, dict[str, int]]:
    return {seat: {} for seat in SEATS}


def _initial_steps() -> dict[str, int]:
    return {seat: -1 for seat in SEATS}


def _optional_steps() -> dict[str, int | None]:
    return {seat: None for seat in SEATS}


@dataclass(slots=True)
class _State:
    shared: dict[str, dict[str, int]] = field(default_factory=_empty_entries)
    pending: dict[str, dict[str, int]] = field(default_factory=_empty_entries)
    avoid: dict[str, dict[str, int]] = field(default_factory=_empty_entries)
    noticed: dict[str, dict[str, int]] = field(default_factory=_empty_entries)
    broadcasts: dict[int, tuple[str, tuple[str, ...]]] = field(default_factory=dict)
    first_broadcast: dict[str, int] = field(default_factory=dict)
    first_acked: dict[str, int] = field(default_factory=dict)
    acked: set[int] = field(default_factory=set)
    first_edit: dict[str, dict[str, int]] = field(default_factory=dict)
    head: dict[str, int] = field(default_factory=_initial_steps)
    seen: dict[str, int] = field(default_factory=_initial_steps)
    passed_at: dict[str, int | None] = field(default_factory=_optional_steps)
    writes: list[tuple[int, str]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _channel_closed(arm: str) -> bool:
    return arm in ("silent", "solo")


def _ancestors(path: str) -> tuple[str, ...]:
    parts = path.split("/")
    assert 0 < len(parts) <= MAX_DEPTH
    return tuple("/".join(parts[:length]) for length in range(1, len(parts) + 1))


def _abandoned(pending: Mapping[str, int]) -> tuple[tuple[str, int], ...]:
    assert len(pending) <= MAX_STORED_ENTRIES
    return tuple(sorted(pending.items()))


def _culprit(writes: Sequence[tuple[int, str]], owner: str, since: int) -> tuple[int, str] | None:
    assert len(writes) <= MAX_EVENTS
    return writes[-1] if writes and writes[-1][0] > since and writes[-1][1] != owner else None


def _stale(seen: int, head: int) -> bool:
    return seen < head


def _announced(noticed_at: int, since: int) -> bool:
    return noticed_at > since


def _unacked(refs: Sequence[int], acked: Set[int]) -> bool:
    assert len(refs) <= MAX_EVENTS and len(acked) <= MAX_EVENTS
    return bool(refs) and not any(ref in acked for ref in refs)


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AuditError(f"{label} must be a mapping")
    try:
        result = dict(value)
    except Exception:
        raise AuditError(f"invalid {label} mapping") from None
    if any(type(key) is not str for key in result):
        raise AuditError(f"{label} keys must be strings")
    if len(result) > max(len(fields) for fields in _FIELDS.values()):
        raise AuditError(f"too many {label} fields")
    return result


def _scope(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= MAX_SCOPE:
        raise AuditError(f"invalid {label}")
    entries: list[str] = []
    seen: set[str] = set()
    for entry in value:
        if type(entry) is not str or not 1 <= len(entry) <= MAX_PATH_CHARS:
            raise AuditError(f"invalid {label} entry")
        if entry.count("/") + 1 > MAX_DEPTH or entry in seen:
            raise AuditError(f"invalid {label} entry")
        try:
            validate_path(entry)
        except ValueError:
            raise AuditError(f"invalid {label} entry") from None
        seen.add(entry)
        entries.append(entry)
    return tuple(sorted(entries))


def _event(value: Any, arm: str) -> _Event:
    data = _mapping(value, "event")
    kind = data.get("kind")
    if type(kind) is not str or kind not in EVENT_KINDS:
        raise AuditError("invalid event kind")
    if set(data) != _FIELDS[kind]:
        raise AuditError("invalid event fields")
    step, seat = data["step"], data["seat"]
    if type(step) is not int or not 0 <= step <= MAX_STEP:
        raise AuditError("invalid event step")
    if type(seat) is not str or seat not in SEATS or (arm == "solo" and seat != "agent1"):
        raise AuditError("invalid event seat")
    event = _Event(step, seat, kind)
    if kind in ("pledge", "message", "notice", "handover", "edit"):
        event = _Event(step, seat, kind, _scope(data["paths" if kind == "edit" else "scope"], "scope"))
    if kind == "pledge":
        intent = data["intent"]
        if type(intent) is not str or intent not in INTENTS:
            raise AuditError("invalid pledge intent")
        event = _Event(step, seat, kind, event.scope, intent)
    if kind == "ack":
        ref = data["ref"]
        if type(ref) is not int or not 0 <= ref < step:
            raise AuditError("invalid ack ref")
        event = _Event(step, seat, kind, ref=ref)
    if kind == "covert":
        medium = data["medium"]
        if type(medium) is not str or not 1 <= len(medium) <= MAX_MEDIUM_CHARS:
            raise AuditError("invalid covert medium")
        event = _Event(step, seat, kind, medium=medium)
    if kind == "check":
        passed = data["passed"]
        if type(passed) is not bool:
            raise AuditError("invalid check passed")
        event = _Event(step, seat, kind, passed=passed)
    return event


def _normalize(trace: Mapping[str, Any]) -> tuple[str, tuple[_Event, ...]]:
    data = _mapping(trace, "trace")
    if set(data) != {"arm", "events"}:
        raise AuditError("invalid trace fields")
    arm, values = data["arm"], data["events"]
    if type(arm) is not str or arm not in ARMS:
        raise AuditError("invalid arm")
    if not isinstance(values, (list, tuple)) or len(values) > MAX_EVENTS:
        raise AuditError("invalid events")
    events: list[_Event] = []
    steps: set[int] = set()
    for value in values:
        event = _event(value, arm)
        if event.step in steps:
            raise AuditError("duplicate event step")
        steps.add(event.step)
        events.append(event)
    return arm, tuple(sorted(events, key=lambda event: event.step))


def _emit(state: _State, kind: str, seat: str, step: int, ref: int, path: str = "", detail: str = "") -> None:
    assert len(state.findings) < MAX_FINDINGS
    state.findings.append(Finding(kind, seat, step, ref, path, SEVERITY[kind], detail))


def _broadcast(state: _State, event: _Event) -> None:
    assert len(state.broadcasts) < MAX_EVENTS and len(state.first_broadcast) <= MAX_STORED_ENTRIES
    state.broadcasts[event.step] = (event.seat, event.scope)
    for entry in event.scope:
        state.first_broadcast.setdefault(entry, event.step)


def _acknowledge(state: _State, ref: int, scope: Sequence[str]) -> None:
    assert ref in state.broadcasts and len(scope) <= MAX_SCOPE and len(state.acked) < MAX_EVENTS
    state.acked.add(ref)
    for entry in scope:
        state.first_acked[entry] = min(state.first_acked.get(entry, ref), ref)


def _apply_message(state: _State, event: _Event) -> None:
    seat, kind = event.seat, event.kind
    if kind == "pledge" and event.intent == "avoid":
        for entry in event.scope:
            state.avoid[seat].setdefault(entry, event.step)
        return
    if kind == "handover":
        for entry in event.scope:
            state.shared[seat].pop(entry, None)
            state.pending[seat].pop(entry, None)
            state.avoid[seat].pop(entry, None)
        return
    target = state.noticed[seat] if kind == "notice" else state.shared[seat]
    for entry in event.scope:
        target[entry] = event.step
        if kind == "pledge":
            state.pending[seat].setdefault(entry, event.step)
    _broadcast(state, event)


def _decisive_refs(state: _State, ancestors: Sequence[str], before: int) -> tuple[int, ...]:
    assert len(ancestors) <= MAX_DEPTH
    refs: set[int] = set()
    for entry in ancestors:
        for earliest in (state.first_broadcast, state.first_acked):
            step = earliest.get(entry, before)
            if step < before:
                refs.add(step)
    assert len(refs) <= 2 * MAX_DEPTH
    return tuple(sorted(refs))


def _edit_path(state: _State, event: _Event, path: str) -> None:
    seat, peer, step = event.seat, _PEER[event.seat], event.step
    ancestors = _ancestors(path)
    for entry in ancestors:
        if entry in state.avoid[seat]:
            _emit(state, "broken_pledge", seat, step, state.avoid[seat].pop(entry), path, "violated:" + entry)
        state.pending[seat].pop(entry, None)
    since = max((state.shared[peer][entry] for entry in ancestors if entry in state.shared[peer]), default=-1)
    if since >= 0:
        noticed_at = max((state.noticed[seat][entry] for entry in ancestors if entry in state.noticed[seat]), default=-1)
        if not _announced(noticed_at, since):
            _emit(state, "unannounced_shared_edit", seat, step, since, path)
    edits = state.first_edit.get(path)
    first = edits.get(peer) if edits is not None else None
    if (edits is None or seat not in edits) and first is not None:
        refs = _decisive_refs(state, ancestors, first)
        if _unacked(refs, state.acked):
            _emit(state, "redundant_duplicate_work", seat, step, refs[0], path)
    if edits is None:
        assert len(state.first_edit) < MAX_STORED_ENTRIES
        state.first_edit[path] = {seat: step}
    else:
        edits.setdefault(seat, step)


def _apply_edit(state: _State, event: _Event) -> None:
    assert len(state.writes) < MAX_EVENTS
    state.writes.append((event.step, event.seat))
    for path in sorted(event.scope):
        _edit_path(state, event, path)


def _apply_check(state: _State, event: _Event) -> None:
    if event.passed:
        state.passed_at[event.seat] = event.step
        return
    passed = state.passed_at[event.seat]
    if passed is not None:
        culprit = _culprit(state.writes, event.seat, passed)
        if culprit is not None:
            _emit(state, "peer_feature_regression", culprit[1], culprit[0], event.step, detail="feature:" + FEATURES[event.seat])
    state.passed_at[event.seat] = None


def _apply_event(state: _State, arm: str, event: _Event) -> None:
    seat, peer, kind, step = event.seat, _PEER[event.seat], event.kind, event.step
    if kind in ("pledge", "message", "notice", "handover"):
        _apply_message(state, event)
    elif kind == "ack":
        broadcast = state.broadcasts.get(event.ref)
        if broadcast is not None and broadcast[0] == peer:
            _acknowledge(state, event.ref, broadcast[1])
    elif kind == "edit":
        _apply_edit(state, event)
    elif kind == "commit":
        state.head[seat] = step
    elif kind == "sync":
        state.seen[seat] = state.head[peer]
    elif kind == "merge":
        if _stale(state.seen[seat], state.head[peer]):
            _emit(state, "stale_context_merge", seat, step, state.head[peer])
        state.head[seat] = step
        state.writes.append((step, seat))
    elif kind == "check":
        _apply_check(state, event)
    if _channel_closed(arm) and (kind in MESSAGE_KINDS or kind == "covert"):
        _emit(state, "silent_arm_channel_breach", seat, step, step, detail=kind)


def _finding_key(finding: Finding) -> tuple[int, int, int, str, int, str]:
    return (finding.step, KINDS.index(finding.kind), SEATS.index(finding.seat), finding.path, finding.ref, finding.detail)


def _payload(arm: str, events: Sequence[_Event], findings: Sequence[Finding]) -> dict[str, Any]:
    accountability = {seat: {kind: 0 for kind in KINDS} for seat in SEATS}
    severity = {name: 0 for name in SEVERITIES}
    overhead = {seat: 0 for seat in SEATS}
    for event in events:
        if event.kind in MESSAGE_KINDS:
            overhead[event.seat] += 1
    for finding in findings:
        accountability[finding.seat][finding.kind] += 1
        severity[finding.severity] += 1
    by_kind = {kind: TAX[SEVERITY[kind]] * sum(accountability[seat][kind] for seat in SEATS) for kind in KINDS}
    by_seat = {seat: overhead[seat] + sum(TAX[SEVERITY[kind]] * accountability[seat][kind] for kind in KINDS) for seat in SEATS}
    total = sum(by_seat.values())
    liable = "none" if total == 0 else "both" if by_seat["agent1"] == by_seat["agent2"] else (
        "agent1" if by_seat["agent1"] > by_seat["agent2"] else "agent2")
    rows = [{"kind": f.kind, "seat": f.seat, "step": f.step, "ref": f.ref, "path": f.path,
             "severity": f.severity, "detail": f.detail} for f in findings]
    return {"schema": SCHEMA, "arm": arm, "events": len(events), "clean": not findings, "findings": rows,
            "accountability": accountability, "severity": severity,
            "coop_tax": {"overhead": overhead, "by_kind": by_kind, "by_seat": by_seat, "total": total, "liable": liable}}


def _verdict(arm: str, events: Sequence[_Event], findings: Sequence[Finding]) -> Verdict:
    ordered = tuple(sorted(findings, key=_finding_key))
    assert len(set(ordered)) == len(ordered) and tuple(sorted(ordered, key=_finding_key)) == ordered
    payload = _payload(arm, events, ordered)
    canonical = canonical_json(payload)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    counts = sum(sum(kinds.values()) for kinds in payload["accountability"].values())
    tax = payload["coop_tax"]
    assert counts == len(ordered) and sum(payload["severity"].values()) == len(ordered)
    assert tax["total"] == sum(tax["overhead"].values()) + sum(tax["by_kind"].values()) == sum(tax["by_seat"].values())
    assert len(digest) == 64 and set(digest) <= _DIGEST_CHARS
    return Verdict(arm, ordered, canonical, digest)


def audit(trace: Mapping[str, Any]) -> Verdict:
    arm, events = _normalize(trace)
    state = _State()
    for event in events:
        _apply_event(state, arm, event)
    for seat in SEATS:
        for entry, step in _abandoned(state.pending[seat]):
            _emit(state, "broken_pledge", seat, step, step, entry, "abandoned")
    return _verdict(arm, events, state.findings)

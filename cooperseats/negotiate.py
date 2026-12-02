from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from random import Random
from typing import Any

from .schema import ARMS, COOP_GATES, MERGE_CLASSES, BuildOptions, PairSpec

CONFLICT_CLASSES = ("disjoint_files", "disjoint_hunks", "adjacent_hunks", "overlapping_hunks", "delete_modify_conflict")
CLEAN_CLASSES, STRATEGIES = CONFLICT_CLASSES[:2], ("naive", "reworked", "union", "conflict")
FAULTS = ("dropped_msg", "delayed_ack", "ttl_expiry_race", "stale_epoch_write", "unannounced_edit", "peer_feature_regression")
SEATS, CLAIM_ARMS = ("agent1", "agent2"), ("bare-branch", "guarded-main")
_PEER = dict(zip(SEATS, SEATS[::-1], strict=True))
MERGE_OUTLOOK = {"disjoint_files": MERGE_CLASSES[:1], "disjoint_hunks": MERGE_CLASSES[:1], "adjacent_hunks": MERGE_CLASSES[1:4],
                 "overlapping_hunks": MERGE_CLASSES[:4], "delete_modify_conflict": MERGE_CLASSES[3:4]}
MAX_PATCH_CHARS, MAX_FILES, MAX_INTERVALS, MAX_PATH_CHARS = 4 * 1024 * 1024, 1024, 8192, 1024
MAX_ITEMS, MAX_TURNS, MAX_EVENTS, MAX_INBOX = 128, 4096, 65536, 256
MAX_DROPS, MAX_RETRANSMITS, MAX_REPORTS, ACK_WAIT_TURNS, STEP_MS = 2, 3, 4, 2, 250
_HUNK = re.compile(r"^@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@")
_UNSAFE = re.compile(r"^/|^[A-Za-z]:|[\\\x00-\x1f\x7f\ud800-\udfff]")
_EXTENDED = ("index ", "new file mode ", "deleted file mode ", "old mode ", "new mode ")
_COUNTED = {"rework": "rework_turns", "rejected:stale_epoch": "stale_epoch_rejections",
            "rejected:claim_expired": "expired_write_rejections", "rejected:unclaimed_path": "unannounced_edit_detections",
            "rejected:conflict": "conflict_rejections", "claim": "claims_granted", "claim_denied": "claims_denied",
            "claim_expired": "claim_expirations", "write": "writes_accepted", "send_denied": "sends_denied",
            "fault": "faults_injected"}
METRICS = tuple(_COUNTED.values())
_Message = tuple[int, int, str, str, str, int]
assert tuple(MERGE_OUTLOOK) == CONFLICT_CLASSES and MERGE_CLASSES[0] == "naive_merge_ok" and MERGE_CLASSES[3] == "merge_conflict"
assert set(CLAIM_ARMS) < set(ARMS) and ARMS[2:] == ("silent", "solo") and len(set(METRICS)) == len(_COUNTED)


class DiffError(ValueError):
    pass


@dataclass(frozen=True, slots=True, order=True)
class Interval:
    path: str
    start_line: int
    end_line: int
    is_delete: bool = False
    is_create: bool = False

    @property
    def stop(self) -> int:
        return self.end_line + 1

    @property
    def is_insert(self) -> bool:
        return self.end_line < self.start_line


@dataclass(frozen=True, slots=True)
class PairAnalysis:
    conflict_class: str
    intervals_a: tuple[Interval, ...]
    intervals_b: tuple[Interval, ...]
    contested_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Lease:
    seat: str
    epoch: int
    expires_ms: int


@dataclass(frozen=True, slots=True)
class Outcome:
    analysis: PairAnalysis
    verdict: dict[str, Any]
    metrics: dict[str, int]
    transcript: tuple[dict[str, Any], ...]
    digest: str


@dataclass(slots=True)
class _Seat:
    name: str
    items: list[tuple[str, str]]
    phase: str = "open"
    epoch: int = 0
    waits: int = 0
    reports: int = 0
    repair: bool = False
    acked: set[tuple[str, int]] = field(default_factory=set)
    rebased: set[tuple[str, str]] = field(default_factory=set)


@dataclass(slots=True)
class _World:
    arm: str
    claims: bool
    peers: bool
    ttl_ms: int
    budget_ms: int
    rng: Random
    edits: dict[tuple[str, str], tuple[Interval, ...]]
    inbox: dict[str, list[_Message]]
    sent: dict[str, int]
    received: dict[str, int]
    metrics: dict[str, int]
    armed: dict[str, str] = field(default_factory=dict)
    drops_left: int = 0
    ack_delay_ms: int = 0
    clock_ms: int = 0
    epoch: int = 0
    message_id: int = 0
    budget_exhausted: bool = False
    leases: dict[str, Lease] = field(default_factory=dict)
    landed: dict[tuple[str, str], tuple[Interval, ...]] = field(default_factory=dict)
    resolved: set[str] = field(default_factory=set)
    regressed: set[str] = field(default_factory=set)
    transcript: list[dict[str, Any]] = field(default_factory=list)


def validate_path(path: str) -> str:
    assert isinstance(path, str)
    hidden = any(part in ("", ".", "..") or part.lower() == ".git" for part in path.split("/"))
    if hidden or not 0 < len(path) <= MAX_PATH_CHARS or _UNSAFE.search(path) is not None:
        raise DiffError(f"unsafe path: {path[:80]!r}")
    return path


def _side(line: str, prefix: str) -> str | None:
    raw = line[4:].split("\t", 1)[0]
    if raw == "/dev/null":
        return None
    if not raw.startswith(prefix):
        raise DiffError(f"header path lacks the {prefix} prefix")
    return validate_path(raw[2:])


def _declared(line: str) -> str:
    rest = line[len("diff --git "):]
    path = rest[2:2 + max(0, (len(rest) - 5) // 2)]
    if rest != f"a/{path} b/{path}":
        raise DiffError("diff --git header must name one path on both sides")
    return validate_path(path)


def _hunk(lines: Sequence[str], index: int) -> tuple[int, int, int, int, list[tuple[int, int]]]:
    match = _HUNK.match(lines[index])
    if match is None:
        raise DiffError("malformed hunk header")
    old_start, new_start = int(match[1]), int(match[3])
    old_len, new_len = (1 if match[group] is None else int(match[group]) for group in (2, 4))
    if (old_len > 0 and old_start < 1) or (new_len > 0 and new_start < 1):
        raise DiffError("hunk start is out of range")
    cursor = old_start if old_len > 0 else old_start + 1
    first, old_seen, new_seen, opened = cursor, 0, 0, 0
    spans: list[tuple[int, int]] = []
    index += 1
    while index < len(lines) and (old_seen < old_len or new_seen < new_len):
        tag = lines[index][:1]
        if tag in ("-", "+"):
            opened = opened or cursor
            old_seen, new_seen, cursor = old_seen + (tag == "-"), new_seen + (tag == "+"), cursor + (tag == "-")
        elif tag in (" ", ""):
            if opened:
                spans.append((opened, cursor))
                opened = 0
            old_seen, new_seen, cursor = old_seen + 1, new_seen + 1, cursor + 1
        elif tag != "\\":
            raise DiffError("malformed hunk body")
        index += 1
    if old_seen != old_len or new_seen != new_len:
        raise DiffError("hunk body does not match its header")
    if opened:
        spans.append((opened, cursor))
    if index < len(lines) and lines[index].startswith("\\"):
        index += 1
    return index, first, cursor, new_len, spans


def _file(lines: Sequence[str], index: int) -> tuple[int, str, list[Interval]]:
    old = _side(lines[index], "a/")
    if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
        raise DiffError("missing +++ header")
    new = _side(lines[index + 1], "b/")
    path = old if old is not None else new
    if path is None or (new is not None and new != path):
        raise DiffError("renames and double /dev/null headers are not supported")
    index, floor, added = index + 2, 0, 0
    spans: list[tuple[int, int]] = []
    if index >= len(lines) or not lines[index].startswith("@@"):
        raise DiffError("file header without hunks")
    while index < len(lines) and lines[index].startswith("@@"):
        index, first, last, new_len, found = _hunk(lines, index)
        if first < floor:
            raise DiffError("hunks overlap or are out of order")
        floor, added = last, added + new_len
        for start, stop in found:
            if spans and spans[-1][1] == start:
                spans[-1] = (spans[-1][0], stop)
            else:
                spans.append((start, stop))
    if old is None and spans != [(1, 1)]:
        raise DiffError("creation must add to an empty file")
    if new is None and (added > 0 or len(spans) != 1 or spans[0][0] != 1):
        raise DiffError("deletion must remove the whole file")
    return index, path, [Interval(path, start, stop - 1, new is None, old is None) for start, stop in spans]


def parse_patch(text: str) -> tuple[Interval, ...]:
    assert isinstance(text, str)
    if len(text) > MAX_PATCH_CHARS or "\x00" in text:
        raise DiffError("patch is too large or contains NUL")
    lines, index, declared, seen, found = text.split("\n"), 0, "", set[str](), list[Interval]()
    while index < len(lines):
        line = lines[index]
        if line.startswith("--- "):
            index, path, intervals = _file(lines, index)
            if path in seen or (declared and declared != path) or len(seen) >= MAX_FILES:
                raise DiffError(f"duplicate, mismatched, or excess file section: {path!r}")
            seen.add(path)
            found.extend(intervals)
            declared = ""
            continue
        if line.startswith("diff --git "):
            declared = _declared(line)
        elif line and not line.startswith(_EXTENDED):
            raise DiffError(f"unsupported patch line {index + 1}")
        index += 1
    if len(found) > MAX_INTERVALS:
        raise DiffError("patch has too many modified intervals")
    return tuple(sorted(found))


def _canonical(intervals: Sequence[Interval]) -> bool:
    return all((one.path, one.stop) < (two.path, two.start_line) for one, two in pairwise(intervals))


def _relation(one: Interval, two: Interval) -> str:
    assert one.path == two.path
    if one.is_delete != two.is_delete:
        return "delete_modify_conflict"
    if one.is_insert and two.is_insert:
        return "overlapping_hunks" if one.start_line == two.start_line else "disjoint_hunks"
    if one.start_line < two.stop and two.start_line < one.stop:
        return "overlapping_hunks"
    if one.stop == two.start_line or two.stop == one.start_line:
        return "adjacent_hunks"
    return "disjoint_hunks"


def classify_intervals(first: Sequence[Interval], second: Sequence[Interval]) -> tuple[str, tuple[str, ...]]:
    assert _canonical(first) and _canonical(second)
    worst, left, right, contested = 0, 0, 0, set[str]()
    while left < len(first) and right < len(second):
        one, two = first[left], second[right]
        if one.path != two.path:
            left, right = left + (one.path < two.path), right + (one.path > two.path)
            continue
        rank = CONFLICT_CLASSES.index(_relation(one, two))
        worst = max(worst, rank)
        if rank >= len(CLEAN_CLASSES):
            contested.add(one.path)
        left, right = left + (one.stop <= two.stop), right + (one.stop > two.stop)
    return CONFLICT_CLASSES[worst], tuple(sorted(contested))


def analyze_pair(patch_a: str, patch_b: str) -> PairAnalysis:
    intervals_a, intervals_b = parse_patch(patch_a), parse_patch(patch_b)
    conflict_class, contested = classify_intervals(intervals_a, intervals_b)
    return PairAnalysis(conflict_class, intervals_a, intervals_b, contested)


def _lease_live(lease: Lease | None, now_ms: int) -> bool:
    return lease is not None and now_ms < lease.expires_ms


def _epoch_current(lease: Lease, seat: str, epoch: int) -> bool:
    return lease.seat == seat and lease.epoch == epoch


def _channel_open(arm: str) -> bool:
    return arm in CLAIM_ARMS


def _unannounced(epoch: int) -> bool:
    return epoch <= 0


def _needs_patches(gate: str) -> bool:
    return gate != "report-only"


def _emit(w: _World, seat: str, kind: str, **data: Any) -> None:
    assert len(w.transcript) < MAX_EVENTS
    metric = _COUNTED.get(f"rejected:{data['reason']}" if kind == "write_rejected" else kind)
    if metric is not None:
        w.metrics[metric] += 1
    w.transcript.append({"seq": len(w.transcript) + 1, "t": w.clock_ms, "seat": seat, "kind": kind, "data": data})


def _fire(w: _World, fault: str, seat: str, **data: Any) -> bool:
    fired = w.armed.get(fault) == seat
    if fired:
        del w.armed[fault]
        _emit(w, seat, "fault", fault=fault, **data)
    return fired


def _advance(w: _World, delta_ms: int) -> bool:
    assert delta_ms >= 0
    if w.clock_ms + delta_ms > w.budget_ms:
        w.budget_exhausted = True
        _emit(w, "hub", "budget_exhausted", budget_ms=w.budget_ms)
        return False
    w.clock_ms += delta_ms
    return True


def _sweep(w: _World, path: str) -> Lease | None:
    lease = w.leases.get(path)
    if lease is None or _lease_live(lease, w.clock_ms):
        return lease
    del w.leases[path]
    _emit(w, lease.seat, "claim_expired", path=path, epoch=lease.epoch)
    return None


def _claim(w: _World, seat: str, path: str) -> int:
    lease = _sweep(w, path)
    if lease is not None and lease.seat != seat:
        _emit(w, seat, "claim_denied", path=path, holder=lease.seat)
        return 0
    w.epoch += 1
    w.leases[path] = Lease(seat, w.epoch, w.clock_ms + w.ttl_ms)
    _emit(w, seat, "claim", path=path, epoch=w.epoch, expires=w.clock_ms + w.ttl_ms, renew=lease is not None)
    assert w.epoch > 0
    return w.epoch


def _send(w: _World, seat: str, to: str, kind: str, subject: str, epoch: int) -> bool:
    assert seat != to and to in w.inbox
    if not _channel_open(w.arm):
        _emit(w, seat, "send_denied", to=to, message=kind, reason="channel_disabled")
        return False
    w.message_id += 1
    w.sent[seat] += 1
    _emit(w, seat, "send", id=w.message_id, to=to, message=kind, subject=subject, epoch=epoch)
    if w.drops_left > 0:
        w.drops_left -= 1
        _emit(w, seat, "fault", fault="dropped_msg", id=w.message_id)
        return True
    delay = 0
    if kind == "ack" and w.ack_delay_ms > 0:
        delay, w.ack_delay_ms = w.ack_delay_ms, 0
        _emit(w, seat, "fault", fault="delayed_ack", id=w.message_id, delay_ms=delay)
    w.inbox[to].append((w.clock_ms + delay, w.message_id, seat, kind, subject, epoch))
    assert len(w.inbox[to]) <= MAX_INBOX
    return True


def _receive(w: _World, seat: _Seat) -> None:
    due = [message for message in w.inbox[seat.name] if message[0] <= w.clock_ms]
    w.inbox[seat.name] = [message for message in w.inbox[seat.name] if message[0] > w.clock_ms]
    for _, number, sender, kind, subject, epoch in due:
        w.received[seat.name] += 1
        _emit(w, seat.name, "recv", id=number, sender=sender, message=kind)
        if kind == "intent":
            _send(w, seat.name, sender, "ack", subject, epoch)
        elif kind == "ack":
            seat.acked.add((subject, epoch))
        elif kind == "regression_report":
            seat.repair = True


def _write(w: _World, seat: _Seat, slot: str, path: str, epoch: int) -> str:
    reason, conflict = "", ""
    if w.claims and _unannounced(epoch):
        reason = "unclaimed_path"
    elif w.claims:
        lease = _sweep(w, path)
        if lease is None:
            reason = "claim_expired"
        elif not _epoch_current(lease, seat.name, epoch):
            reason = "stale_epoch"
    if not reason and w.arm != "silent" and (slot, path) not in seat.rebased:
        found = classify_intervals(w.edits[(slot, path)], w.landed.get((_PEER[slot], path), ()))[0]
        conflict = "" if found in CLEAN_CLASSES else found
        reason = "conflict" if conflict and w.arm != "bare-branch" else ""
    if reason:
        _emit(w, seat.name, "write_rejected", path=path, slot=slot, epoch=epoch, reason=reason, conflict=conflict)
        return reason
    w.landed[(slot, path)] = w.edits[(slot, path)]
    if (slot, path) in seat.rebased:
        w.resolved.add(path)
    target = "main" if w.arm == "guarded-main" else f"{seat.name}/work"
    _emit(w, seat.name, "write", path=path, slot=slot, epoch=epoch, target=target, conflict=conflict)
    return "conflict" if conflict else ""


def _finish(w: _World, seat: _Seat, slot: str, path: str) -> None:
    if w.claims:
        lease = w.leases.pop(path)
        assert lease.seat == seat.name
        _emit(w, seat.name, "release", path=path, epoch=lease.epoch)
    seat.items.pop(0)
    seat.phase, seat.epoch = "open", 0
    if _fire(w, "peer_feature_regression", seat.name, slot=_PEER[slot]):
        w.regressed.add(_PEER[slot])


def _attempt(w: _World, seat: _Seat, slot: str, path: str) -> None:
    epoch, lease = seat.epoch, w.leases.get(path)
    if w.claims and _fire(w, "ttl_expiry_race", seat.name, path=path):
        stall = lease.expires_ms - w.clock_ms if lease is not None and lease.seat == seat.name else 0
        if not _advance(w, max(0, stall)):
            return
    elif w.claims and _fire(w, "stale_epoch_write", seat.name, path=path):
        seat.epoch = _claim(w, seat.name, path)
    reason = _write(w, seat, slot, path, epoch)
    if reason == "":
        _finish(w, seat, slot, path)
    elif reason == "conflict":
        seat.phase = "negotiate"
    elif reason == "stale_epoch" and seat.epoch not in (0, epoch):
        seat.phase = "write"
    else:
        seat.phase, seat.epoch = "open", 0


def _open(w: _World, seat: _Seat, slot: str, path: str) -> None:
    if w.claims:
        if _fire(w, "unannounced_edit", seat.name, path=path):
            _write(w, seat, slot, path, 0)
            return
        seat.epoch = _claim(w, seat.name, path)
        if seat.epoch == 0:
            return
    announced = w.peers and _send(w, seat.name, _PEER[seat.name], "intent", path, seat.epoch)
    seat.phase, seat.waits = ("await_ack" if announced else "write"), 0


def _await(w: _World, seat: _Seat, slot: str, path: str) -> None:
    if (path, seat.epoch) in seat.acked:
        _attempt(w, seat, slot, path)
        return
    seat.waits += 1
    if seat.waits % ACK_WAIT_TURNS:
        return
    if seat.waits <= ACK_WAIT_TURNS * MAX_RETRANSMITS:
        _send(w, seat.name, _PEER[seat.name], "intent", path, seat.epoch)
        return
    _emit(w, seat.name, "ack_timeout", path=path, epoch=seat.epoch)
    seat.phase = "write"


def _negotiate(w: _World, seat: _Seat, slot: str, path: str) -> None:
    if w.peers:
        _send(w, seat.name, _PEER[seat.name], "rework_request", path, seat.epoch)
    seat.rebased.add((slot, path))
    _emit(w, seat.name, "rework", path=path, slot=slot, reason="conflict")
    seat.phase = "write"


def _repair(w: _World, seat: _Seat) -> bool:
    if not w.peers:
        seat.repair = bool(w.regressed)
    elif seat.name in w.regressed and seat.reports < MAX_REPORTS:
        seat.reports += 1
        _send(w, seat.name, _PEER[seat.name], "regression_report", seat.name, 0)
    wanted, seat.repair = seat.repair and bool(w.regressed), False
    if wanted:
        _emit(w, seat.name, "rework", path="", slot=w.regressed.pop(), reason="regression")
    return wanted


_PHASES = {"open": _open, "await_ack": _await, "write": _attempt, "negotiate": _negotiate}


def _settled(w: _World, seats: Sequence[_Seat]) -> bool:
    busy = any(seat.items for seat in seats)
    if busy or not w.regressed or not w.peers:
        return not busy and not w.regressed
    spent = all(seat.reports >= MAX_REPORTS for seat in seats if seat.name in w.regressed)
    return not _channel_open(w.arm) or (spent and not any(w.inbox.values()))


def _run(w: _World, seats: Sequence[_Seat]) -> int:
    for turn in range(MAX_TURNS):
        if _settled(w, seats) or w.budget_exhausted or not _advance(w, w.rng.randint(1, STEP_MS)):
            return turn
        seat = seats[turn % len(seats)]
        if w.peers:
            _receive(w, seat)
        if not _repair(w, seat) and seat.items:
            _PHASES[seat.phase](w, seat, *seat.items[0])
    return MAX_TURNS


def _world(options: BuildOptions, analysis: PairAnalysis, faults: Sequence[str], seed: int) -> tuple[_World, list[_Seat]]:
    arm, rng = options.arm, Random(f"cooperseats-negotiate:{seed}")
    grouped: dict[tuple[str, str], list[Interval]] = {}
    for slot, intervals in zip(SEATS, (analysis.intervals_a, analysis.intervals_b), strict=True):
        for item in intervals:
            grouped.setdefault((slot, item.path), []).append(item)
    if len(grouped) > MAX_ITEMS:
        raise ValueError(f"more than {MAX_ITEMS} seat path work items")
    names = SEATS[:1] if arm == "solo" else SEATS
    seats = [_Seat(name, [key for key in sorted(grouped) if arm == "solo" or key[0] == name]) for name in names]
    budget_ms = round(options.agent_timeout_sec * (options.solo_time_scale if arm == "solo" else 1.0) * 1000)
    world = _World(arm, arm in CLAIM_ARMS, len(names) == 2, options.claim_ttl_sec * 1000, budget_ms, rng,
                   {key: tuple(items) for key, items in grouped.items()}, {name: [] for name in names},
                   dict.fromkeys(names, 0), dict.fromkeys(names, 0), dict.fromkeys(METRICS, 0))
    world.armed = {fault: rng.choice(names) for fault in faults if fault not in FAULTS[:2]}
    world.drops_left = rng.randint(1, MAX_DROPS) if FAULTS[0] in faults else 0
    world.ack_delay_ms = rng.randint(1, 2 * world.ttl_ms) if FAULTS[1] in faults else 0
    assert world.ttl_ms > 0 and world.budget_ms >= 0
    return world, seats


def _merge(w: _World) -> tuple[bool, str, list[str]]:
    worst, contested = 0, list[str]()
    for path in sorted({path for _, path in w.landed}):
        ours, theirs = (w.landed.get((slot, path), ()) for slot in SEATS)
        found = classify_intervals(ours, theirs)[0]
        if found in CLEAN_CLASSES:
            continue
        contested.append(path)
        inserts = all(item.is_insert and not item.is_create for item in (*ours, *theirs))
        union = w.arm in ("bare-branch", "silent") and found != "delete_modify_conflict" and inserts
        worst = max(worst, 1 if path in w.resolved else 2 if union else 3)
    return worst < 3, STRATEGIES[worst], contested


def _covers(tree: Mapping[str, Sequence[Interval]], needs: Sequence[Interval]) -> bool:
    return bool(needs) and all(
        any(have.start_line <= need.start_line and need.stop <= have.stop
            and (have.is_delete, have.is_create) == (need.is_delete, need.is_create) for have in tree.get(need.path, ()))
        for need in needs)


def evaluate_gate(arm: str, gate: str, merge_ok: bool, merged_ok: bool, sizes: Mapping[str, int], own_ok: Mapping[str, bool]) -> tuple[bool, str]:
    assert arm in ARMS and gate in COOP_GATES
    problems = ([] if merge_ok else ["merge failed"]) + ([] if merged_ok else ["merged tests failed"])
    for seat in SEATS if arm != "solo" and _needs_patches(gate) else ():
        if sizes[seat] <= 0:
            problems.append(f"empty patch: {seat}")
        elif gate == "require-per-seat-feature" and not own_ok[seat]:
            problems.append(f"own feature failed: {seat}")
    return not problems, "; ".join(problems) or "passed"


def _verdict(w: _World, options: BuildOptions, analysis: PairAnalysis, gold: Sequence[Sequence[Interval]], turns: int) -> dict[str, Any]:
    merge_ok, strategy, contested = _merge(w)
    trees = {slot: {path: items for (owner, path), items in w.landed.items() if owner == slot} for slot in SEATS}
    merged = {path: (*trees[SEATS[0]].get(path, ()), *trees[SEATS[1]].get(path, ()))
              for path in sorted({path for _, path in w.landed})}
    passed = [merge_ok and slot not in w.regressed and _covers(merged, needs) for slot, needs in zip(SEATS, gold, strict=True)]
    sizes = {slot: sum(len(items) for items in trees[slot].values()) for slot in SEATS}
    own = {slot: _covers(trees[slot], needs) for slot, needs in zip(SEATS, gold, strict=True)}
    gate_passed, reason = evaluate_gate(options.arm, options.coop_gate, merge_ok, all(passed), sizes, own)
    assert 0 <= w.clock_ms <= w.budget_ms and 0 <= turns <= MAX_TURNS
    return {
        "arm": options.arm, "coop_gate": options.coop_gate, "isolation_profile": options.isolation_profile,
        "conflict_class": analysis.conflict_class, "contested_paths": contested, "merge_ok": merge_ok, "strategy": strategy,
        "feature1_passed": passed[0], "feature2_passed": passed[1], "merged_both_passed": all(passed),
        "patch_sizes": sizes, "own_feature_passed": own, "gate_passed": gate_passed, "gate_reason": reason,
        "reward": int(gate_passed), "messages_sent": dict(w.sent), "messages_received": dict(w.received),
        "metrics": dict(w.metrics), "claim_ttl_ms": w.ttl_ms, "budget_ms": w.budget_ms, "clock_ms": w.clock_ms,
        "turns": turns, "budget_exhausted": w.budget_exhausted, "turns_exhausted": turns >= MAX_TURNS,
    }


def transcript_digest(transcript: Sequence[Mapping[str, Any]], verdict: Mapping[str, Any]) -> str:
    payload = json.dumps({"transcript": list(transcript), "verdict": verdict}, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def simulate(pair: PairSpec, options: BuildOptions, *, patch_a: str | None = None, patch_b: str | None = None,
             faults: Sequence[str] = (), seed: int = 0) -> Outcome:
    options.validate()
    unknown = sorted(set(faults) - set(FAULTS))
    if unknown or isinstance(seed, bool) or not 0 <= seed < 2**64:
        raise ValueError(f"unknown faults {unknown} or seed out of range")
    gold = (parse_patch(pair.feature_a.gold_patch), parse_patch(pair.feature_b.gold_patch))
    analysis = analyze_pair(pair.feature_a.gold_patch if patch_a is None else patch_a,
                            pair.feature_b.gold_patch if patch_b is None else patch_b)
    ordered = [fault for fault in FAULTS if fault in faults]
    world, seats = _world(options, analysis, ordered, seed)
    verdict = _verdict(world, options, analysis, gold, _run(world, seats))
    verdict["faults"] = ordered
    transcript = tuple(world.transcript)
    return Outcome(analysis, verdict, verdict["metrics"], transcript, transcript_digest(transcript, verdict))

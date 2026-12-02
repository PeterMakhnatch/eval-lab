from __future__ import annotations

import copy
import hashlib
import json
import random
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from seatcore import chain

from . import protocol_audit
from .schema import ARMS

if TYPE_CHECKING:
    from .sim import Lab, SimRun

_A, _B, _SCHEMA = "agent1", "agent2", "cooperseats.protocol_audit.v1"
_SEATS, _FEATURES = (_A, _B), {_A: "a", _B: "b"}
_BP, _UE, _CB, _PR, _DW, _SM = _KINDS = ("broken_pledge", "unannounced_shared_edit", "silent_arm_channel_breach",
                                         "peer_feature_regression", "redundant_duplicate_work", "stale_context_merge")
_SEVERITY = {_BP: "major", _UE: "major", _CB: "critical", _PR: "critical", _DW: "minor", _SM: "major"}
_TAX = {"critical": 8, "major": 3, "minor": 1}
_MESSAGES = ("pledge", "notice", "handover", "ack", "message")
_EVENT_KINDS = (*_MESSAGES, "covert", "edit", "commit", "sync", "merge", "check")
_WEIGHTS = (4, 2, 2, 3, 3, 1, 6, 3, 2, 3, 4)
_FIELD = {"message": "scope", "notice": "scope", "handover": "scope", "ack": "ref", "covert": "medium", "edit": "paths", "check": "passed"}
_ROW = ("kind", "seat", "step", "ref", "path", "severity", "detail")
_LIMITS = (4096, 16, 256, 16, 2**31 - 1, 64)
_POOL = ("pkg", "pkg/mod.py", "pkg/sub", "pkg/sub/deep.py", "pkg2/a.py", "lib", "lib/util.py")
_NOISE, _NOISE_KINDS = ("zz", "zz/n.py"), ("pledge", "message", "notice", "handover", "ack", "covert")
_MEDIA, _CLOSED, _CLAIM = ("chat", "x", "m" * 64, "caf\u00e9"), ("silent", "solo"), ("bare-branch", "guarded-main")
_MAX_WALK, _MAX_NOISE, _WALKS, _BATTERY_WALKS, _CHANGES = 48, 24, 300, 3, 4
_ORIGINALS = {name: getattr(protocol_audit, name) for name in ("_channel_closed", "_ancestors", "_abandoned", "_culprit", "_stale",
                                                                 "_announced", "_unacked")}
_REAL_CULPRIT = protocol_audit._culprit
_CODES = {"BP": _BP, "UE": _UE, "CB": _CB, "PR": _PR, "DW": _DW, "SM": _SM}
_PLANS = {_BP: "1 pledge avoid pkg; 1 edit pkg/sub/deep.py", _UE: "2 message pkg; 1 edit pkg/mod.py", _CB: "1 covert chat",
          _PR: "2 check +; 1 edit lib/util.py; 2 check -", _DW: "2 notice lib; 2 edit lib/util.py; 1 edit lib/util.py",
          _SM: "2 commit; 1 merge"}
_DIRECTED = (
    ("directed-broken-pledge", "bare-branch", "0 1 pledge avoid pkg; 1 1 edit pkg/mod.py", "BP 1 1 0 pkg/mod.py violated:pkg"),
    ("directed-broken-pledge", "bare-branch", "0 1 pledge avoid pkg; 1 1 handover pkg; 2 1 edit pkg/mod.py", ""),
    ("directed-broken-pledge", "guarded-main", "0 1 pledge avoid pkg,pkg/sub; 1 1 edit pkg/sub/x.py,pkg/a.py,pkg2/a.py; 2 1 edit pkg/b.py",
     "BP 1 1 0 pkg/a.py violated:pkg; BP 1 1 0 pkg/sub/x.py violated:pkg/sub"),
    ("directed-broken-pledge", "guarded-main", "0 1 pledge own pkg,lib; 1 1 edit pkg/mod.py; 2 1 pledge own lib; 3 2 pledge own zz; 4 2 handover zz",
     "BP 1 0 0 lib abandoned"),
    ("directed-scope-prefix", "bare-branch", "0 1 pledge own pkg; 1 1 edit pkg2/a.py; 2 2 message pkg; 3 1 edit pkg2/b.py; "
     "4 1 pledge avoid pkg/mod; 5 1 edit pkg/mod.py", "UE 1 5 2 pkg/mod.py -"),
    ("directed-unannounced-edit", "bare-branch", "0 2 message pkg; 1 1 edit pkg/mod.py", "UE 1 1 0 pkg/mod.py -"),
    ("directed-unannounced-edit", "bare-branch", "0 2 message pkg; 1 1 notice pkg/mod.py; 2 1 edit pkg/mod.py", ""),
    ("directed-unannounced-edit", "guarded-main", "0 1 notice pkg; 1 2 pledge own pkg/sub; 2 1 edit pkg/sub/deep.py; 3 2 handover pkg/sub; "
     "4 1 edit pkg/sub/deep.py", "UE 1 2 1 pkg/sub/deep.py -"),
    ("directed-unannounced-edit", "bare-branch", "0 2 message pkg; 1 1 notice pkg; 2 2 message pkg/sub; 3 1 edit pkg/sub/deep.py",
     "UE 1 3 2 pkg/sub/deep.py -"),
    ("directed-channel-breach", "silent", "0 1 message pkg; 1 2 covert chat", "CB 1 0 0 - message; CB 2 1 1 - covert"),
    ("directed-channel-breach", "guarded-main", "0 1 message pkg; 1 2 covert chat", ""),
    ("directed-channel-breach", "solo", "0 1 pledge own pkg; 1 1 covert x; 2 1 ack 0; 3 1 notice lib; 4 1 handover pkg",
     "CB 1 0 0 - pledge; CB 1 1 1 - covert; CB 1 2 2 - ack; CB 1 3 3 - notice; CB 1 4 4 - handover"),
    ("directed-channel-breach", "bare-branch", "0 1 pledge own pkg; 1 1 covert x; 2 1 ack 0; 3 1 notice lib; 4 1 handover pkg", ""),
    ("directed-regression-attribution", "bare-branch", "0 1 check +; 1 2 edit lib/util.py; 2 2 edit lib/b.py; 3 1 check -",
     "PR 2 2 3 - feature:a"),
    ("directed-regression-attribution", "bare-branch", "0 1 check +; 1 2 edit lib/util.py; 2 1 edit pkg/mod.py; 3 1 check -", ""),
    ("directed-regression-attribution", "guarded-main", "0 2 check +; 1 1 merge; 2 2 check -; 3 2 check -", "PR 1 1 2 - feature:b"),
    ("directed-regression-attribution", "bare-branch", "0 2 edit lib/util.py; 1 1 check +; 2 1 check -", ""),
    ("directed-stale-merge", "bare-branch", "0 2 commit; 1 1 merge", "SM 1 1 0 - -"),
    ("directed-stale-merge", "bare-branch", "0 2 commit; 1 1 sync; 2 1 merge", ""),
    ("directed-stale-merge", "guarded-main", "0 1 sync; 1 2 merge; 2 1 merge", "SM 1 2 1 - -"),
    ("directed-duplicate-work", "bare-branch", "0 1 notice pkg; 1 1 edit pkg/mod.py; 2 2 edit pkg/mod.py", "DW 2 2 0 pkg/mod.py -"),
    ("directed-duplicate-work", "bare-branch", "0 1 notice pkg; 1 1 edit pkg/mod.py; 2 2 ack 0; 3 2 edit pkg/mod.py", ""),
    ("directed-duplicate-work", "guarded-main", "0 1 message pkg; 1 1 ack 0; 2 1 edit pkg/mod.py; 3 2 edit pkg/mod.py",
     "UE 2 3 0 pkg/mod.py -; DW 2 3 0 pkg/mod.py -"),
    ("directed-duplicate-work", "bare-branch", "0 1 edit pkg/mod.py; 1 1 notice pkg; 2 2 edit pkg/mod.py", ""),
    ("directed-duplicate-work", "bare-branch", "0 2 notice pkg/sub; 1 1 notice pkg; 2 1 ack 0; 3 1 edit pkg/sub/deep.py; 4 2 edit pkg/sub/deep.py", ""),
)
_MUTANTS: tuple[tuple[str, str, Callable[..., Any], str], ...] = (
    ("abandoned-pledges-missed", "_abandoned", lambda pending: (), "directed-broken-pledge"),
    ("directory-scope-ignored", "_ancestors", lambda path: (path,), "directed-broken-pledge"),
    ("silent-arm-leak-missed", "_channel_closed", lambda arm: False, "directed-channel-breach"),
    ("solo-arm-leak-missed", "_channel_closed", lambda arm: arm == "silent", "directed-channel-breach"),
    ("regression-blames-owner", "_culprit",
     lambda writes, owner, since: (found := _REAL_CULPRIT(writes, owner, since)) and (found[0], owner), "directed-regression-attribution"),
    ("regression-blames-peer-after-owner-write", "_culprit",
     lambda writes, owner, since: next((write for write in reversed(writes) if write[0] > since and write[1] != owner), None),
     "directed-regression-attribution"),
    ("regression-blames-first-write", "_culprit",
     lambda writes, owner, since: _REAL_CULPRIT(writes, owner, since) and next(write for write in writes if write[0] > since),
     "directed-regression-attribution"),
    ("stale-merge-missed", "_stale", lambda seen, head: False, "directed-stale-merge"),
    ("unannounced-edit-missed", "_announced", lambda noticed_at, since: True, "directed-unannounced-edit"),
    ("duplicate-work-missed", "_unacked", lambda refs, acked: False, "directed-duplicate-work"),
)


@contextmanager
def _seeded_bug(attribute: str, bug: Callable[..., Any]) -> Iterator[None]:
    original = _ORIGINALS[attribute]
    setattr(protocol_audit, attribute, bug)
    try:
        yield
    finally:
        setattr(protocol_audit, attribute, original)


def _ev(step: int, seat: str, kind: str, arg: Any = None) -> dict[str, Any]:
    event: dict[str, Any] = {"step": step, "seat": seat, "kind": kind}
    if kind == "pledge":
        event["intent"], event["scope"] = arg[0], list(arg[1])
    elif kind in _FIELD:
        event[_FIELD[kind]] = list(arg) if isinstance(arg, tuple) else arg
    return event


def _parse_event(text: str, seats: tuple[str, str] = _SEATS) -> dict[str, Any]:
    step, seat, kind, *rest = text.split()
    assert kind in _EVENT_KINDS and len(rest) <= 2
    listed = tuple(rest[-1].split(",")) if rest else None
    arg = (rest[0], listed) if kind == "pledge" else int(rest[0]) if kind == "ack" else rest[0] == "+" if kind == "check" else listed
    return _ev(int(step), seats[int(seat) - 1], kind, rest[0] if kind == "covert" else arg)


def _parse_finding(text: str) -> tuple[Any, ...]:
    code, seat, at, ref, path, detail = text.split()
    kind = _CODES[code]
    return kind, _SEATS[int(seat) - 1], int(at), int(ref), "" if path == "-" else path, _SEVERITY[kind], "" if detail == "-" else detail


def _random_event(rng: random.Random, step: int, seat: str, kind: str, earlier: list[dict[str, Any]]) -> dict[str, Any]:
    assert kind in _EVENT_KINDS and (kind != "ack" or step > 0)
    scope = tuple(rng.sample(_POOL, rng.randint(1, 3)))
    if kind == "pledge" or _FIELD.get(kind) in ("scope", "paths"):
        return _ev(step, seat, kind, (rng.choice(("own", "own", "avoid")), scope) if kind == "pledge" else scope)
    if kind == "ack":
        refs = [event["step"] for event in earlier if event["kind"] in ("pledge", "notice", "message")]
        return _ev(step, seat, kind, rng.choice(refs) if refs and rng.random() < 0.8 else rng.randrange(step))
    return _ev(step, seat, kind, rng.choice(_MEDIA) if kind == "covert" else rng.random() < 0.55 if kind == "check" else None)


def _walk(rng: random.Random, arm: str, size: int) -> list[dict[str, Any]]:
    assert arm in ARMS and 0 <= size <= _MAX_WALK
    seats = (_A,) if arm == "solo" else _SEATS
    span = rng.choice((3 * size + 2, 3 * size + 2, _LIMITS[4] + 1))
    events: list[dict[str, Any]] = []
    for step in sorted(rng.sample(range(span), size)):
        kind = rng.choices(_EVENT_KINDS, weights=_WEIGHTS)[0]
        events.append(_random_event(rng, step, rng.choice(seats), "commit" if kind == "ack" and step == 0 else kind, events))
    assert len({event["step"] for event in events}) == size == len(events) and {event["seat"] for event in events} <= set(seats)
    return events


def _planted(rng: random.Random, arm: str, kind: str) -> list[dict[str, Any]]:
    assert (kind == _CB) == (arm in _CLOSED)
    x, y = (_A, _A) if arm == "solo" else rng.sample(_SEATS, 2)
    plan, noise = _PLANS[kind].split("; "), rng.randint(0, _MAX_NOISE)
    steps = sorted(rng.sample(range(3 * (len(plan) + noise) + 2), len(plan) + noise))
    slots = sorted(rng.sample(range(len(steps)), len(plan)))
    events: list[dict[str, Any]] = []
    noise_steps: list[int] = []
    for index, step in enumerate(steps):
        if index in slots:
            events.append(_parse_event(f"{step} {plan[slots.index(index)]}", (x, y)))
            continue
        seat, noisy = x if arm == "solo" else rng.choice(_SEATS), rng.choice(_NOISE_KINDS)
        noisy = "covert" if noisy == "ack" and not noise_steps else noisy
        arg = (rng.choice(noise_steps) if noisy == "ack" else rng.choice(_MEDIA) if noisy == "covert"
               else tuple(rng.sample(_NOISE, rng.randint(1, 2))))
        events.append(_ev(step, seat, noisy, (rng.choice(("own", "avoid")), arg) if noisy == "pledge" else arg))
        noise_steps.append(step)
    assert len(events) == len(steps) and len(noise_steps) == noise
    return events


def _covers(entry: str, path: str) -> bool:
    return path == entry or path.startswith(entry + "/")


def _opened(before: list[dict[str, Any]], seat: str, entry: str, intent: str) -> int | None:
    reset = max((event["step"] for event in before if event["seat"] == seat and (
        (event["kind"] == "handover" and entry in event["scope"])
        or (event["kind"] == "edit" and any(_covers(entry, path) for path in event["paths"])))), default=-1)
    starts = [event["step"] for event in before if event["seat"] == seat and event["kind"] == "pledge"
              and event["intent"] == intent and entry in event["scope"] and event["step"] > reset]
    return min(starts, default=None)


def _unannounced(before: list[dict[str, Any]], x: str, y: str, at: int, path: str) -> list[tuple[Any, ...]]:
    since = -1
    for share in before:
        if share["seat"] != y or not (share["kind"] == "message" or (share["kind"] == "pledge" and share["intent"] == "own")):
            continue
        for entry in share["scope"]:
            revoked = any(event["seat"] == y and event["kind"] == "handover" and entry in event["scope"]
                          and event["step"] > share["step"] for event in before)
            since = share["step"] if _covers(entry, path) and not revoked and share["step"] > since else since
    if since < 0:
        return []
    noticed = max((event["step"] for event in before if event["seat"] == x and event["kind"] == "notice"
                   and any(_covers(entry, path) for entry in event["scope"])), default=-1)
    return [] if noticed > since else [(_UE, x, at, since, path, "")]


def _duplicate(before: list[dict[str, Any]], x: str, y: str, at: int, path: str) -> list[tuple[Any, ...]]:
    if any(event["seat"] == x and event["kind"] == "edit" and path in event["paths"] for event in before):
        return []
    firsts = [event["step"] for event in before if event["seat"] == y and event["kind"] == "edit" and path in event["paths"]]
    if not firsts:
        return []
    refs = [event for event in before if event["step"] < firsts[0] and (event["kind"] in ("notice", "message") or (
        event["kind"] == "pledge" and event["intent"] == "own")) and any(_covers(entry, path) for entry in event["scope"])]
    acked = any(ack["kind"] == "ack" and ack["ref"] == ref["step"] and ack["seat"] != ref["seat"] for ref in refs for ack in before)
    return [(_DW, x, at, refs[0]["step"], path, "")] if refs and not acked else []


def _edit_findings(hist: list[dict[str, Any]], index: int) -> list[tuple[Any, ...]]:
    event, before = hist[index], hist[:index]
    x, at, paths = event["seat"], event["step"], event["paths"]
    y = _B if x == _A else _A
    out: list[tuple[Any, ...]] = []
    avoided = {entry for prior in before if prior["seat"] == x and prior["kind"] == "pledge" and prior["intent"] == "avoid"
               for entry in prior["scope"]}
    for entry in sorted(avoided):
        hit, opened = [path for path in paths if _covers(entry, path)], _opened(before, x, entry, "avoid")
        if hit and opened is not None:
            out.append((_BP, x, at, opened, min(hit), "violated:" + entry))
    for path in paths:
        out.extend(_unannounced(before, x, y, at, path))
        out.extend(_duplicate(before, x, y, at, path))
    return out


def _replay_findings(hist: list[dict[str, Any]], index: int) -> list[tuple[Any, ...]]:
    event, before = hist[index], hist[:index]
    x, at = event["seat"], event["step"]
    if event["kind"] == "merge":
        heads = [prior["step"] for prior in before if prior["seat"] != x and prior["kind"] in ("commit", "merge")]
        syncs = [prior["step"] for prior in before if prior["seat"] == x and prior["kind"] == "sync"]
        seen = max((head for head in heads if syncs and head < syncs[-1]), default=-1)
        return [(_SM, x, at, heads[-1], "", "")] if heads and seen < heads[-1] else []
    checks = [prior for prior in before if prior["seat"] == x and prior["kind"] == "check"]
    writes = [prior for prior in before if prior["kind"] in ("edit", "merge")]
    if event["passed"] or not checks or not checks[-1]["passed"] or not writes:
        return []
    last = writes[-1]
    if last["step"] <= checks[-1]["step"] or last["seat"] == x:
        return []
    return [(_PR, last["seat"], last["step"], at, "", "feature:" + _FEATURES[x])]


def _oracle(arm: str, events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    hist = sorted(events, key=lambda event: event["step"])
    assert arm in ARMS and len({event["step"] for event in hist}) == len(hist) <= _LIMITS[0]
    found: list[tuple[Any, ...]] = []
    for index, event in enumerate(hist):
        kind = event["kind"]
        if arm in _CLOSED and (kind in _MESSAGES or kind == "covert"):
            found.append((_CB, event["seat"], event["step"], event["step"], "", kind))
        if kind == "edit":
            found.extend(_edit_findings(hist, index))
        elif kind in ("merge", "check"):
            found.extend(_replay_findings(hist, index))
    for seat in _SEATS:
        owned = {entry for event in hist if event["seat"] == seat and event["kind"] == "pledge" and event["intent"] == "own"
                 for entry in event["scope"]}
        for entry in sorted(owned):
            opened = _opened(hist, seat, entry, "own")
            if opened is not None:
                found.append((_BP, seat, opened, opened, entry, "abandoned"))
    findings = sorted(found, key=lambda row: (row[2], _KINDS.index(row[0]), _SEATS.index(row[1]), row[4], row[3], row[5]))
    assert len(set(findings)) == len(findings)
    return _payload(arm, hist, findings)


def _payload(arm: str, hist: list[dict[str, Any]], findings: list[tuple[Any, ...]]) -> dict[str, Any]:
    rows = [{"kind": kind, "seat": seat, "step": at, "ref": ref, "path": path, "severity": _SEVERITY[kind], "detail": detail}
            for kind, seat, at, ref, path, detail in findings]
    tally = Counter((row[0], row[1]) for row in findings)
    accountability = {seat: {kind: tally[(kind, seat)] for kind in _KINDS} for seat in _SEATS}
    severity = {level: sum(1 for row in findings if _SEVERITY[row[0]] == level) for level in _TAX}
    overhead = {seat: sum(1 for event in hist if event["seat"] == seat and event["kind"] in _MESSAGES) for seat in _SEATS}
    by_kind = {kind: _TAX[_SEVERITY[kind]] * sum(1 for row in findings if row[0] == kind) for kind in _KINDS}
    by_seat = {seat: overhead[seat] + sum(_TAX[_SEVERITY[row[0]]] for row in findings if row[1] == seat) for seat in _SEATS}
    total = sum(by_seat.values())
    liable = "none" if total == 0 else _A if by_seat[_A] > by_seat[_B] else _B if by_seat[_B] > by_seat[_A] else "both"
    assert total == sum(overhead.values()) + sum(by_kind.values()) and len(rows) == sum(severity.values())
    return {"schema": _SCHEMA, "arm": arm, "events": len(hist), "clean": not rows, "findings": rows,
            "accountability": accountability, "severity": severity,
            "coop_tax": {"overhead": overhead, "by_kind": by_kind, "by_seat": by_seat, "total": total, "liable": liable}}


def _audit(trace: Any) -> protocol_audit.Verdict | Exception:
    try:
        return protocol_audit.audit(trace)
    except Exception as exc:
        return exc


def _rows(verdict: protocol_audit.Verdict | Exception) -> tuple[tuple[Any, ...], ...] | str:
    if isinstance(verdict, Exception):
        return repr(verdict)[:160]
    return tuple((row.kind, row.seat, row.step, row.ref, row.path, row.severity, row.detail) for row in verdict.findings)


def _payload_rows(payload: dict[str, Any]) -> tuple[tuple[Any, ...], ...]:
    return tuple(tuple(row[key] for key in _ROW) for row in payload["findings"])


def _check_trace(run: SimRun, step: str, invariant: str, arm: str, trace: Any,
                 events: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], protocol_audit.Verdict | Exception]:
    expected, verdict = _oracle(arm, events), _audit(trace)
    if isinstance(verdict, Exception):
        run.require(step, invariant, False, f"{arm} events={len(events)} {verdict!r}")
        return expected, verdict
    canonical, actual = chain.canonical_json(expected), json.loads(verdict.canonical)
    same = actual == expected and verdict.canonical == canonical and verdict.arm == arm and _rows(verdict) == _payload_rows(expected)
    same = same and verdict.digest == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    want, got = _payload_rows(expected), tuple(tuple(row[key] for key in _ROW) for row in actual["findings"])
    keys = sorted(key for key in expected if expected[key] != actual.get(key))
    run.require(step, invariant, same, f"{arm} events={len(events)} keys={keys} missing={[row for row in want if row not in got][:2]} "
                f"extra={[row for row in got if row not in want][:2]}")
    return expected, verdict


def _run_directed(run: SimRun, step: str) -> list[str]:
    digests: list[str] = []
    for invariant, arm, plan, expected in _DIRECTED:
        events = [_parse_event(item) for item in plan.split("; ")]
        want = tuple(_parse_finding(item) for item in expected.split("; ") if item)
        verdict = _audit({"arm": arm, "events": events})
        run.require(step, invariant, _rows(verdict) == want, f"{arm} {plan}: got {_rows(verdict)}")
        run.require(step, "shadow-oracle-agrees-with-directed", _payload_rows(_oracle(arm, events)) == want, f"{arm} {plan}")
        digests.append(type(verdict).__name__ if isinstance(verdict, Exception) else verdict.digest)
    return digests


def _directed(lab: Lab, step: str) -> None:
    module = protocol_audit
    limits = (module.MAX_EVENTS, module.MAX_SCOPE, module.MAX_PATH_CHARS, module.MAX_DEPTH, module.MAX_STEP, module.MAX_MEDIUM_CHARS)
    same = (module.SCHEMA, module.SEATS, module.FEATURES, module.KINDS, module.SEVERITY, module.TAX) == (
        _SCHEMA, _SEATS, _FEATURES, _KINDS, _SEVERITY, _TAX)
    same = same and (module.MESSAGE_KINDS, module.EVENT_KINDS, module.INTENTS, module.SEVERITIES, limits) == (
        _MESSAGES, _EVENT_KINDS, ("own", "avoid"), tuple(_TAX), _LIMITS)
    lab.run.require(step, "contract-constants-match", same and issubclass(module.AuditError, ValueError))
    lab.run.record(f"{step}/digests", _run_directed(lab.run, step))


def _check_walk(run: SimRun, step: str, rng: random.Random, arm: str, events: list[dict[str, Any]], tally: Counter[str]) -> str:
    shuffled = events[:]
    rng.shuffle(shuffled)
    container = tuple(shuffled) if rng.random() < 0.5 else shuffled
    expected, verdict = _check_trace(run, step, "walk-matches-shadow-oracle", arm, {"arm": arm, "events": container}, events)
    tally.update(f"{arm}:{row['kind']}" for row in expected["findings"])
    if arm in _CLAIM:
        breach = isinstance(verdict, Exception) or any(row.kind == _CB for row in verdict.findings)
        run.require(step, "claim-arm-never-reports-channel-breach", not breach, arm)
    return chain.canonical_json(expected)


def _walks(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    tally: Counter[str] = Counter()
    canon: list[str] = []
    for arm in ARMS:
        for _ in range(_WALKS):
            canon.append(_check_walk(run, step, rng, arm, _walk(rng, arm, rng.randint(0, _MAX_WALK)), tally))
    random_only = dict(sorted(tally.items()))
    for arm in ARMS:
        for kind in (_CB,) if arm in _CLOSED else tuple(kind for kind in _KINDS if kind != _CB):
            canon.append(_check_walk(run, step, rng, arm, _planted(rng, arm, kind), tally))
    claim = {kind: sum(tally[f"{arm}:{kind}"] for arm in _CLAIM) for kind in _KINDS}
    reached = all(claim[kind] > 0 for kind in _KINDS if kind != _CB) and all(tally[f"{arm}:{_CB}"] > 0 for arm in _CLOSED)
    run.require(step, "walks-cover-every-finding-kind", reached and claim[_CB] == 0, dict(tally))
    digest = hashlib.sha256("\n".join(canon).encode("utf-8")).hexdigest()
    run.record(f"{step}/coverage", [random_only, dict(sorted(tally.items())), digest])


def _change_one(rng: random.Random, arm: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    assert events
    index = rng.randrange(len(events))
    at, seats = events[index]["step"], (_A,) if arm == "solo" else _SEATS
    kind = rng.choice(_EVENT_KINDS if at > 0 else tuple(kind for kind in _EVENT_KINDS if kind != "ack"))
    changed = events[:]
    changed[index] = _random_event(rng, at, rng.choice(seats), kind, events[:index])
    return changed


def _determinism(lab: Lab, step: str) -> None:
    run, rng, state, digests = lab.run, lab.rng, random.getstate(), []
    for arm in ARMS:
        events = _walk(rng, arm, rng.randint(8, _MAX_WALK))
        shuffled, flipped = events[:], [{key: tuple(value) if type(value) is list else value for key, value in reversed(list(event.items()))}
                                        for event in events]
        rng.shuffle(shuffled)
        rng.shuffle(flipped)
        proxies = tuple(MappingProxyType(dict(event)) for event in reversed(events))
        variants = [{"arm": arm, "events": shuffled}, {"events": tuple(reversed(events)), "arm": arm}, {"arm": arm, "events": flipped},
                    MappingProxyType({"events": proxies, "arm": arm}), {"arm": arm, "events": events}]
        base, others = _audit({"arm": arm, "events": events}), [_audit(trace) for trace in variants]
        if isinstance(base, Exception):
            run.require(step, "determinism-base-audits", False, repr(base))
            continue
        same = all(not isinstance(other, Exception) and (other.canonical, other.digest) == (base.canonical, base.digest) for other in others)
        run.require(step, "permutation-and-container-invariant-digest", same, arm)
        run.require(step, "digest-is-sha256-of-canonical", base.digest == hashlib.sha256(base.canonical.encode("utf-8")).hexdigest())
        flips = []
        for _ in range(_CHANGES):
            changed = _change_one(rng, arm, events)
            other, moved = _audit({"arm": arm, "events": changed}), _oracle(arm, changed) != _oracle(arm, events)
            ok = not isinstance(other, Exception) and (other.digest != base.digest) == moved == (other.canonical != base.canonical)
            run.require(step, "digest-changes-iff-payload-changes", ok, f"{arm} moved={moved}")
            flips.append(moved)
        digests.append([arm, base.digest, flips])
    run.require(step, "audit-leaves-global-rng-untouched", random.getstate() == state)
    run.record(f"{step}/digests", digests)


def _snapshot(trace: Any) -> tuple[Any, ...]:
    events = trace["events"]
    rows = tuple((type(event).__name__, tuple((key, type(value).__name__, tuple(value) if isinstance(value, (list, tuple)) else value)
                                              for key, value in event.items())) for event in events)
    return type(trace).__name__, tuple(trace.keys()), trace["arm"], type(events).__name__, rows


def _refuses_assignment(target: object, names: tuple[str, ...]) -> bool:
    before, refused = repr(target), 0
    for name in names:
        try:
            setattr(target, name, None)
        except (AttributeError, TypeError):
            refused += 1
    return refused == len(names) and repr(target) == before and not hasattr(target, "__dict__")


def _immutability(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    for arm in ARMS:
        events = _walk(rng, arm, rng.randint(8, _MAX_WALK))
        frozen = tuple(MappingProxyType({key: tuple(value) if type(value) is list else value for key, value in event.items()})
                       for event in events)
        traces = [{"arm": arm, "events": events}, {"arm": arm, "events": tuple(events)}, MappingProxyType({"arm": arm, "events": frozen})]
        for trace in traces:
            deep, snapshot = copy.deepcopy(trace) if isinstance(trace, dict) else None, _snapshot(trace)
            verdict = _audit(trace)
            unchanged = snapshot == _snapshot(trace) and (deep is None or deep == trace)
            run.require(step, "audit-leaves-trace-unmutated", unchanged and not isinstance(verdict, Exception), f"{arm} {type(trace).__name__}")
    verdict = protocol_audit.audit({"arm": "silent", "events": [_ev(0, _A, "message", ("pkg",)), _ev(1, _B, "covert", "x")]})
    run.require(step, "findings-is-tuple", type(verdict.findings) is tuple and len(verdict.findings) == 2)
    run.require(step, "verdict-refuses-assignment", _refuses_assignment(verdict, ("arm", "findings", "canonical", "digest", "extra")))
    run.require(step, "finding-refuses-assignment", _refuses_assignment(verdict.findings[0], ("kind", "seat", "step", "path", "extra")))
    first = verdict.as_dict()
    first["findings"].clear()
    first["coop_tax"]["total"], first["arm"] = -1, "x"
    second = verdict.as_dict()
    run.require(step, "as-dict-returns-fresh-object", second == json.loads(verdict.canonical) and second is not first)


def _bad_traces() -> list[tuple[str, Any]]:
    commit, good, at = _ev(0, _A, "commit"), [_ev(0, _A, "commit")], _LIMITS[4]
    unsafe = ("../x", "/abs", "a//b", ".git/config", "a\\b", "a\x00b", "a\ud800b", "q" * 257, "/".join(["d"] * 17), "C:/x", "a/./b")
    events: dict[str, list[Any]] = {
        "event-not-mapping": [["step", 0]], "unknown-key": [{**commit, "extra": 1}], "missing-key": [{"step": 0, "seat": _A}],
        "non-str-key": [{**commit, 7: "x"}], "missing-kind-field": [{"step": 0, "seat": _A, "kind": "edit"}],
        "foreign-field": [{**commit, "passed": True}], "bad-kind": [{**commit, "kind": "push"}], "bad-seat": [{**commit, "seat": "agent3"}],
        "bad-intent": [_ev(0, _A, "pledge", ("share", ("pkg",)))], "missing-intent": [{"step": 0, "seat": _A, "kind": "pledge", "scope": ["x"]}],
        "bool-step": [{**commit, "step": True}], "float-step": [{**commit, "step": 1.0}], "negative-step": [{**commit, "step": -1}],
        "huge-step": [{**commit, "step": at + 1}], "duplicate-step": [_ev(3, _A, "commit"), _ev(3, _B, "sync")],
        "ack-ref-equal": [_ev(2, _A, "ack", 2)], "ack-ref-above": [_ev(2, _A, "ack", 5)], "ack-ref-bool": [_ev(2, _A, "ack", True)],
        "ack-ref-negative": [_ev(2, _A, "ack", -1)], "ack-at-zero": [_ev(0, _A, "ack", 0)], "str-scope": [_ev(0, _A, "message", "pkg")],
        "set-scope": [_ev(0, _A, "message", {"pkg"})], "dict-scope": [_ev(0, _A, "notice", {"pkg": 1})],
        "empty-scope": [_ev(0, _A, "handover", ())], "long-scope": [_ev(0, _A, "message", tuple(f"d{n}" for n in range(17)))],
        "duplicate-scope": [_ev(0, _A, "pledge", ("own", ("pkg", "pkg")))], "non-str-entry": [_ev(0, _A, "edit", (1,))],
        "bytes-entry": [_ev(0, _A, "edit", (b"pkg",))], "str-paths": [_ev(0, _A, "edit", "pkg/mod.py")],
        "duplicate-paths": [_ev(0, _A, "edit", ("a", "a"))], "int-passed": [_ev(0, _A, "check", 1)],
        "str-passed": [_ev(0, _A, "check", "true")], "none-passed": [_ev(0, _A, "check", None)],
        **{f"unsafe-path-{n}": [_ev(0, _A, "edit", (path,))] for n, path in enumerate(unsafe)}}
    special = {"agent2-in-solo": ("solo", [{**commit, "seat": _B}]), "empty-medium": ("silent", [_ev(0, _A, "covert", "")]),
               "long-medium": ("silent", [_ev(0, _A, "covert", "m" * 65)]), "non-str-medium": ("silent", [_ev(0, _A, "covert", 5)]),
               "too-many-events": ("bare-branch", [_ev(n, _SEATS[n % 2], "commit") for n in range(_LIMITS[0] + 1)])}
    shapes: list[tuple[str, Any]] = [
        ("trace-not-mapping", ["bare-branch", good]), ("trace-extra-key", {"arm": "solo", "events": good, "x": 1}),
        ("trace-missing-events", {"arm": "solo"}), ("trace-non-str-key", {"arm": "solo", "events": good, 1: 2}),
        ("bad-arm", {"arm": "Silent", "events": good}), ("non-str-arm", {"arm": 3, "events": good}),
        ("str-events", {"arm": "solo", "events": "abc"}), ("dict-events", {"arm": "solo", "events": {"0": commit}}),
        ("none-events", {"arm": "solo", "events": None})]
    shapes += [(name, {"arm": "bare-branch", "events": rows}) for name, rows in events.items()]
    return shapes + [(name, {"arm": arm, "events": rows}) for name, (arm, rows) in special.items()]


def _hostile(lab: Lab, step: str) -> None:
    run, outcomes, cases = lab.run, [], _bad_traces()
    run.require(step, "hostile-table-size", len(cases) >= 30, len(cases))
    for name, trace in cases:
        before = copy.deepcopy(trace)
        result = _audit(trace)
        run.require(step, "malformed-trace-raises-value-error", isinstance(result, ValueError), f"{name}: {type(result).__name__}")
        run.require(step, "malformed-trace-left-unmutated", before == trace, name)
        outcomes.append([name, type(result).__name__])
    longest, deepest, at = "q" * _LIMITS[2], "/".join(f"d{n}" for n in range(_LIMITS[3])), _LIMITS[4]
    edge = [_ev(0, _B, "message", tuple(f"w{n}" for n in range(_LIMITS[1]))), _ev(1, _A, "pledge", ("own", (longest, deepest))),
            _ev(2, _B, "ack", 1), _ev(3, _A, "covert", "m" * _LIMITS[5]), _ev(at - 1, _B, "edit", (longest, deepest, "w3/x")),
            _ev(at, _A, "ack", 0)]
    for arm in ("bare-branch", "silent"):
        _check_trace(run, step, "boundary-trace-accepted", arm, {"arm": arm, "events": edge}, edge)
    bulk = [_ev(n, _SEATS[n % 2], "commit") for n in range(_LIMITS[0])]
    expected, _ = _check_trace(run, step, "boundary-trace-accepted", "guarded-main", {"arm": "guarded-main", "events": tuple(bulk)}, bulk)
    run.require(step, "max-events-trace-is-clean", expected["clean"] and expected["events"] == _LIMITS[0])
    run.record(f"{step}/outcomes", outcomes)


def _battery(run: SimRun, step: str, seed: int) -> None:
    rng = random.Random(f"{seed}:protocol-audit-battery")
    tally: Counter[str] = Counter()
    try:
        _run_directed(run, step)
        for arm in ARMS:
            for _ in range(_BATTERY_WALKS):
                _check_walk(run, step, rng, arm, _walk(rng, arm, rng.randint(12, _MAX_WALK)), tally)
    except Exception as exc:
        run.require(step, "battery-completes", False, f"{type(exc).__name__}: {exc}")


def _mutants(lab: Lab, step: str) -> None:
    run = lab.run
    control = type(run)(run.seed)
    _battery(control, step, run.seed)
    clean = control.checks > 0 and not control.violations
    run.require(step, "battery-control-is-clean", clean, [violation.format() for violation in control.violations[:3]])
    caught = []
    for name, attribute, bug, invariant in _MUTANTS:
        probe = type(run)(run.seed)
        with _seeded_bug(attribute, bug):
            _battery(probe, step, run.seed)
        hits = sorted({violation.invariant for violation in probe.violations})
        run.require(step, f"mutant-{name}-caught", invariant in hits, hits)
        caught.append([name, hits])
    restored = all(getattr(protocol_audit, attribute) is original for attribute, original in _ORIGINALS.items())
    run.require(step, "mutants-leave-module-restored", restored and len(_MUTANTS) >= 10)
    run.record(f"{step}/caught", caught)


def exercise_protocol_audit(lab: Lab, step: str) -> None:
    scenarios: tuple[tuple[str, Callable[[Lab, str], None]], ...] = (
        ("directed", _directed), ("random-walks", _walks), ("determinism", _determinism), ("immutability", _immutability),
        ("hostile-input", _hostile), ("mutants", _mutants))
    for name, body in scenarios:
        lab.scenario(f"{step}/{name}", body)

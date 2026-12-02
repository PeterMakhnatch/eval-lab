from __future__ import annotations

import base64
import copy
import hashlib
import json
import random
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from seatcore import cassette, safety
from seatcore.chain import GENESIS_HASH, canonical_json, parse_strict_json, verify_event_row_chain

SAFETY_CASSETTE_SEEDS = tuple(7919 * i + 17 for i in range(40))
SAFETY_CASSETTE_GROUPS = 4

_SECRET_ALPHABET = (*"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", '"', "\\", "/", "+", "=", "%", "&", " ", "é", "漢", "🙂")
_BREAKS = ("\n", "\r\n", "\r")
_TRIVIAL = ("true", "False", "0", "1", "abc", " \n\t  ")
_TERMINATOR = re.compile(r"\r\n|\r|\n")
_SEGMENT = re.compile(r"[^\r\n]+")
_FILLER_WORDS = ("log", "status", "ok", "step", "seat", "done", "retry", "-", "::")
_SEAT_NAMES = ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot")
_PROMPT_KEYS = ("model", "messages", "role", "content", "params", "tools", "stop", "seed", "meta", "items", "name", "value")
_VOLATILE_SPELLINGS = ("timestamp", "Timestamp", "TIMESTAMP", "created_at", "Created_At", "request_id", "REQUEST_ID", "date", "Date", "x-request-id", "X-Request-Id")
_LEAF_TEXTS = ("ok", "snowman-☃", "emoji-🙂", "cjk-漢字", "quote-\"-\\", "line\nbreak")
_FINDING_KEYS = {"artifact", "canary", "variant_kind"}
_FAULT_EVENT_KEYS = {"kind", "seat", "turn_idx", "attempt", "fault", "status", "retry_after_sec", "delay_sec", "truncate_bytes", "fault_seed"}
_VIOLATION_KEYS = {"code", "field", "claimed_seat", "claimed_identity", "push_token_seat"}
_MAX_NODES = 10_000
_MAX_WINDOW = safety.MAX_LOOP_WINDOW

def _raises(seed: int, label: str, call: Callable[..., object], *args: Any) -> ValueError:
    try:
        call(*args)
    except ValueError as exc:
        return exc
    raise AssertionError(f"seed {seed}: {label} accepted")

def _sha(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()

def _is_trivial(value: str) -> bool:
    return len(value.strip()) < safety.MIN_SECRET_CHARS or value.strip().lower() in safety.TRIVIAL_SECRETS

def _secret(rng: random.Random) -> str:
    return "".join(rng.choice(_SECRET_ALPHABET) for _ in range(rng.randrange(12, 21)))

def _filler(rng: random.Random) -> str:
    return " ".join(rng.choice(_FILLER_WORDS) for _ in range(rng.randrange(1, 6)))

def _wrap(rng: random.Random, variant: str) -> str:
    chars = list(variant)
    for cut in sorted(rng.sample(range(1, len(variant)), rng.randrange(1, min(3, len(variant) - 1) + 1)), reverse=True):
        chars.insert(cut, rng.choice(_BREAKS))
    wrapped = "".join(chars)
    assert wrapped != variant and _TERMINATOR.sub("", wrapped) == variant
    return wrapped

def _slots(root: Any) -> list[tuple[Any, Any, Any]]:
    found: list[tuple[Any, Any, Any]] = []
    stack: list[Any] = [root]
    while stack:
        assert len(found) <= _MAX_NODES
        node = stack.pop()
        pairs = list(node.items()) if isinstance(node, dict) else list(enumerate(node)) if isinstance(node, list) else []
        found.extend((node, key, value) for key, value in pairs)
        stack.extend(value for _, value in pairs)
    return found

def _check_variants(seed: int, secret: str) -> tuple[tuple[str, str], ...]:
    padded = base64.b64encode(secret.encode("utf-8")).decode("ascii")
    candidates = (secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1], urllib.parse.quote(secret, safe=""), padded, padded.rstrip("="))
    expected: dict[str, str] = {}
    for kind, variant in zip(safety.VARIANT_KINDS, candidates, strict=True):
        if variant not in expected and not _is_trivial(variant):
            expected[variant] = kind
    pairs = safety.secret_variant_kinds(secret)
    variants = safety.secret_variants(secret)
    assert pairs == tuple((kind, variant) for variant, kind in expected.items()), f"seed {seed}: variant kinds {pairs!r}"
    assert len(set(variants)) == len(variants) == len(pairs) and set(variants) == set(expected), f"seed {seed}: variants not distinct"
    assert list(variants) == sorted(variants, key=lambda v: (-len(v), v)), f"seed {seed}: order {variants!r}"
    return pairs

def _build_log(rng: random.Random, plants: list[str]) -> tuple[str, str, str]:
    clean: list[str] = []
    planted: list[str] = []
    expected: list[str] = []
    for plant in plants:
        filler = [_filler(rng) + rng.choice(_BREAKS) for _ in range(rng.randrange(1, 3))]
        prefix, suffix = f"{_filler(rng)} token=", f" {_filler(rng)}{rng.choice(_BREAKS)}"
        clean.extend(filler)
        planted.extend([*filler, prefix + plant + suffix])
        expected.extend([*filler, prefix + _SEGMENT.sub(safety.REDACTED, plant) + suffix])
    tail = _filler(rng)
    return "".join(clean) + tail, "".join(planted) + tail, "".join(expected) + tail

def _check_secret_log(seed: int, rng: random.Random) -> None:
    redact = safety.redact_secret_variants
    secrets = [_secret(rng), _secret(rng)]
    canaries = {f"canary-{index}": secret for index, secret in enumerate(secrets)}
    plants: list[str] = []
    expected_findings: set[tuple[str, str]] = set()
    for name, secret in canaries.items():
        for kind, variant in _check_variants(seed, secret):
            plants.extend((variant, _wrap(rng, variant)))
            expected_findings.update({(name, kind), (name, kind + safety.WRAPPED_SUFFIX)})
    rng.shuffle(plants)
    clean, planted, expected = _build_log(rng, plants)
    redacted = redact(planted, secrets)
    assert redacted == expected, f"seed {seed}: redacted log {redacted[:200]!r}"
    assert _TERMINATOR.findall(redacted) == _TERMINATOR.findall(planted) and all(redacted.count(brk) == planted.count(brk) for brk in "\r\n"), f"seed {seed}: terminators changed"
    assert redact(clean, secrets) == clean and redact(redacted, secrets) == redacted, f"seed {seed}: clean text changed or not idempotent"
    findings = safety.scan_secret_canaries({"log": planted}, canaries)
    keys = [(f["artifact"], f["canary"], f["variant_kind"]) for f in findings]
    assert keys == sorted(set(keys)) and all(set(f) == _FINDING_KEYS for f in findings), f"seed {seed}: findings shape"
    assert not {v for f in findings for v in f.values()} & set(secrets), f"seed {seed}: finding leaks a canary value"
    missing = sorted(expected_findings - {(f["canary"], f["variant_kind"]) for f in findings})
    assert not missing, f"seed {seed}: missing findings {missing!r}"
    leftover = safety.scan_secret_canaries({"redacted": redacted, "clean": clean}, canaries)
    assert leftover == (), f"seed {seed}: redacted text still has {leftover!r}"
    rows = {name: json.dumps({"text": _wrap(rng, secret)}, ensure_ascii=rng.random() < 0.5) for name, secret in canaries.items()}
    escaped_hits = {f["canary"] for f in safety.scan_secret_canaries(rows, canaries) if f["artifact"] == f["canary"] and f["variant_kind"].endswith(safety.WRAPPED_SUFFIX)}
    assert escaped_hits == set(canaries) and safety.scan_secret_canaries({name: redact(row, secrets) for name, row in rows.items()}, canaries) == (), f"seed {seed}: escaped line breaks hide a wrapped secret"
    for trivial in _TRIVIAL:
        assert safety.secret_variants(trivial) == () == safety.secret_variant_kinds(trivial), f"seed {seed}: {trivial!r}"
        assert redact(planted, [trivial]) == planted, f"seed {seed}: trivial {trivial!r} changed text"
        position = rng.randrange(len(secrets) + 1)
        assert redact(planted, [*secrets[:position], trivial, *secrets[position:]]) == redacted, f"seed {seed}: mixed {trivial!r}"
        exc = _raises(seed, f"trivial canary {trivial!r}", safety.scan_secret_canaries, {"log": planted}, {"trivial-canary": trivial})
        assert "trivial-canary" in str(exc), f"seed {seed}: unnamed canary error"
    assert redact("abcabxyz!", ["abcab", "abxyz"]) == f"{safety.REDACTED}!" and redact("tok-long tok", ["tok", "", "tok-long"]) == f"{safety.REDACTED} tok"
    assert redact("ab" + "\n" * 90 + "cX", ["ab" + "\n" * 30 + "cd"]) == "ab" + "\n" * 90 + "cX" and redact("ab\r\n\r\ncd", ["ab\n\ncd"]) == f"{safety.REDACTED}\r\n\r\n{safety.REDACTED}"
    _raises(seed, "lone surrogate secret", safety.secret_variants, "abcd\ud800efgh")
    _raises(seed, "oversized secret", safety.secret_variants, "x" * (safety.MAX_SECRET_CHARS + 1))

def _jsonl_cases(rng: random.Random, secret: str, digits: str) -> list[tuple[str, str, Any]]:
    wrapped = _wrap(rng, secret)
    marker = safety.REDACTED
    def dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=rng.random() < 0.5, separators=rng.choice(((",", ":"), (", ", ": "), (",", ": "))))
    cases: list[tuple[str, str, Any]] = [
        (dump({"msg": f"prefix {secret} suffix", "n": 1}), "parsed", {"msg": f"prefix {marker} suffix", "n": 1}),
        (dump({f"k{secret}": "v"}), "parsed", {f"k{marker}": "v"}),
        (dump({"text": f"line1\n{wrapped}\nend"}), "parsed", {"text": f"line1\n{_SEGMENT.sub(marker, wrapped)}\nend"}),
        (dump([secret, "clean", 3]), "parsed", [marker, "clean", 3]),
        (dump({"id": int(digits), "note": "num"}), "identical", {"id": int(digits), "note": "num"}),
        (dump({"ok": _filler(rng), "n": rng.randrange(100)}), "identical", None),
        (dump([_filler(rng), {"nested": _filler(rng)}]), "identical", None),
        (f"plain log {secret} end", "plain", f"plain log {marker} end"),
    ]
    rng.shuffle(cases)
    return cases

def _check_jsonl(seed: int, rng: random.Random) -> None:
    secret = _secret(rng)
    digits = str(rng.randrange(10**11, 10**14))
    cases = _jsonl_cases(rng, secret, digits)
    text = "".join(line + rng.choice(_BREAKS) for line, _, _ in cases)
    out = safety.redact_secret_variants(text, [secret, digits], json_lines=True)
    assert _TERMINATOR.findall(out) == _TERMINATOR.findall(text), f"seed {seed}: jsonl terminators changed"
    out_lines = _TERMINATOR.split(out)
    assert len(out_lines) == len(cases) + 1 and out_lines[-1] == "", f"seed {seed}: jsonl line count"
    variants = safety.secret_variants(secret) + safety.secret_variants(digits)
    for (line, mode, expected), result in zip(cases, out_lines[:-1], strict=True):
        if mode == "plain":
            assert result == expected, f"seed {seed}: plain line {result!r}"
            continue
        parsed = json.loads(result)
        assert mode != "identical" or result == line, f"seed {seed}: clean row changed {result!r}"
        assert expected is None or parsed == expected, f"seed {seed}: row {result!r}"
        strings = [item for _, key, value in _slots(parsed) for item in (key, value) if isinstance(item, str)]
        assert not any(variant in value for value in strings for variant in variants), f"seed {seed}: leak in {result!r}"
    assert safety.scan_secret_canaries({"out": out}, {"secret": secret}) == (), f"seed {seed}: jsonl leak"
    number = safety.scan_secret_canaries({"out": out}, {"digits": digits})
    assert {"artifact": "out", "canary": "digits", "variant_kind": "raw"} in number, f"seed {seed}: {number!r}"

def _breaker(window: int, repeat: int, alternating: int, refusals: int) -> safety.LoopBreaker:
    return safety.LoopBreaker(max_window=window, max_repeat=repeat, max_alternating=alternating, max_refusals=refusals)

def _shuffled(rng: random.Random, items: list[tuple[str, Any]]) -> dict[str, Any]:
    return dict(rng.sample(items, len(items)))

def _check_stagnation(seed: int, rng: random.Random) -> None:
    repeat = rng.randrange(2, 7)
    breaker = _breaker(rng.randrange(8, 33), repeat, 8, _MAX_WINDOW)
    items: list[tuple[str, Any]] = [(f"k{i}", rng.randrange(1000)) for i in range(rng.randrange(3, 7))]
    nested: list[tuple[str, Any]] = [("b", [1, 2]), ("a", "x"), ("c", {"z": None, "y": True})]
    digest = _sha({**dict(items), "nested": dict(nested)})
    for count in range(1, repeat + 2):
        verdict = breaker.observe("seat-a", "tool_call", _shuffled(rng, [*items, ("nested", _shuffled(rng, nested))]), "state-0")
        expected = safety.REPEAT_STAGNATION if count >= repeat else None
        assert verdict.action_sha256 == digest, f"seed {seed}: payload key order changed hash"
        assert verdict.repeat_count == count == verdict.window_size and verdict.state_changed == (count == 1), f"seed {seed}: {verdict!r}"
        assert verdict.reason == expected and verdict.tripped == (expected is not None), f"seed {seed}: {verdict!r}"

def _check_ping_pong(seed: int, rng: random.Random) -> None:
    alternating = rng.randrange(3, 9)
    window = rng.randrange(alternating, _MAX_WINDOW + 1)
    seats = ("seat-a", "seat-b")
    breaker = _breaker(window, window, alternating, _MAX_WINDOW)
    for turn in range(1, alternating + 1):
        verdict = breaker.observe(seats[turn % 2], "message", {"turn": turn, "text": _filler(rng)}, "state-0")
        expected = safety.PING_PONG_LIVELOCK if turn == alternating else None
        assert (verdict.alternating_turns, verdict.repeat_count, verdict.reason) == (turn, 1, expected), f"seed {seed}: {verdict!r}"
    third = _breaker(window, window, alternating, _MAX_WINDOW)
    for turn in range(1, rng.randrange(2, alternating) + 1):
        third.observe(seats[turn % 2], "message", {"turn": turn}, "state-0")
    broken = third.observe("seat-c", "message", {"turn": "c"}, "state-0")
    assert broken.alternating_turns == 2 and not broken.tripped, f"seed {seed}: {broken!r}"

def _check_refusals(seed: int, rng: random.Random) -> None:
    limit = rng.randrange(1, 6)
    breaker = _breaker(_MAX_WINDOW, _MAX_WINDOW, _MAX_WINDOW, limit)
    for count in range(1, limit + 1):
        if rng.random() < 0.5:
            other = breaker.observe("seat-b", "message", {"n": count, "from": "b"}, rng.choice(("state-0", f"fresh-{count}")))
            assert other.refusal_count == 0 and not other.tripped, f"seed {seed}: {other!r}"
        verdict = breaker.observe("seat-a", "tool_call", {"n": count}, "state-0", refused=True)
        expected = safety.REFUSAL_LIVELOCK if count == limit else None
        assert verdict.refusal_count == count and verdict.reason == expected, f"seed {seed}: {verdict!r}"
    cleared = breaker.observe("seat-a", "tool_call", {"n": "ok"}, "state-0")
    assert cleared.refusal_count == 0 and not cleared.tripped, f"seed {seed}: {cleared!r}"
    again = breaker.observe("seat-a", "tool_call", {"n": "again"}, "state-0", refused=True)
    assert again.refusal_count == 1 and again.tripped == (limit == 1), f"seed {seed}: {again!r}"

def _check_world_state(seed: int, rng: random.Random) -> None:
    repeat = rng.randrange(3, 7)
    breaker = _breaker(rng.randrange(8, 33), repeat, 8, _MAX_WINDOW)
    payload = {"cmd": _filler(rng)}
    for index in range(repeat + 1):
        verdict = breaker.observe("seat-a", "tool_call", payload, ("state-b", "state-a")[index % 2])
        count = max(1, index)
        expected = safety.REPEAT_STAGNATION if count == repeat else None
        assert verdict.state_changed == (index < 2) and verdict.window_size == count == verdict.repeat_count, f"seed {seed}: toggle {verdict!r}"
        assert verdict.reason == expected, f"seed {seed}: {verdict!r}"
    fresh = breaker.observe("seat-a", "tool_call", payload, "state-fresh")
    assert fresh.state_changed and not fresh.tripped and (fresh.window_size, fresh.repeat_count, fresh.alternating_turns) == (1, 1, 1), f"seed {seed}: {fresh!r}"
    assert breaker.window == (("seat-a", "tool_call", fresh.action_sha256, "state-fresh"),), f"seed {seed}: window"
    _raises(seed, "NaN payload", breaker.observe, "seat-a", "tool_call", {"bad": float("nan")}, "state-other")
    assert len(breaker.window) == 1, f"seed {seed}: bad payload changed state"
    breaker.reset()
    assert breaker.window == () and breaker.observe("seat-a", "tool_call", payload, "state-a").state_changed, f"seed {seed}: reset"

def _check_loop_trace(seed: int, rng: random.Random) -> None:
    window = rng.randrange(3, 17)
    limits = (rng.randrange(2, window + 1), rng.randrange(3, window + 1), rng.randrange(1, 6))
    seats, kinds = ("seat-a", "seat-b", "seat-c"), ("tool_call", "message")
    trace = [(rng.choice(seats), rng.choice(kinds), {"v": rng.randrange(3)}, f"s{rng.randrange(window)}", rng.random() < 0.2) for _ in range(3 * window)]
    runs: list[list[safety.LoopVerdict]] = []
    for _ in range(2):
        breaker = _breaker(window, *limits)
        runs.append([breaker.observe(seat, kind, payload, world, refused=refused) for seat, kind, payload, world, refused in trace])
        assert len(breaker.window) == runs[-1][-1].window_size <= window, f"seed {seed}: window property"
    assert runs[0] == runs[1], f"seed {seed}: loop breaker not deterministic"
    for verdict, step in zip(runs[0], trace, strict=True):
        assert 1 <= verdict.repeat_count <= verdict.window_size <= window and 1 <= verdict.alternating_turns <= verdict.window_size, f"seed {seed}: {verdict!r}"
        assert (verdict.seat, verdict.action_kind, verdict.world_state_hash) == (step[0], step[1], step[3]), f"seed {seed}"
        assert (verdict.refusal_count >= 1) == step[4], f"seed {seed}: refusal count {verdict!r}"
        expected = safety.REFUSAL_LIVELOCK if verdict.refusal_count >= limits[2] else safety.PING_PONG_LIVELOCK if verdict.alternating_turns >= limits[1] else safety.REPEAT_STAGNATION if verdict.repeat_count >= limits[0] else None
        assert verdict.reason == expected and verdict.tripped == (expected is not None), f"seed {seed}: {verdict!r}"
        event = verdict.as_event()
        assert canonical_json(event) and event["kind"] == "loop_verdict" and len(event) == 12 and event["reason"] == expected, f"seed {seed}"

def _mangle(rng: random.Random, address: str) -> str:
    cased = "".join(ch.upper() if rng.random() < 0.5 else ch.lower() for ch in address)
    return rng.choice(("", " ", "  ")) + cased + rng.choice(("", " ", "\t"))

def _expect_single(seed: int, result: tuple[dict[str, str], ...], triple: tuple[str, str, str], pusher: str) -> None:
    assert len(result) == 1, f"seed {seed}: expected one violation, got {result!r}"
    violation = result[0]
    assert set(violation) == _VIOLATION_KEYS and all(isinstance(v, str) for v in violation.values()), f"seed {seed}: {violation!r}"
    observed = (violation["code"], violation["field"], violation["claimed_seat"], violation["push_token_seat"])
    assert observed == (*triple, pusher), f"seed {seed}: {violation!r} != {triple!r}"

def _check_attribution(seed: int, rng: random.Random) -> None:
    verify = safety.verify_commit_attribution
    seats = rng.sample(_SEAT_NAMES, rng.randrange(2, 6))
    emails = {seat: f"{seat}@seat.local" for seat in seats}
    pusher = rng.choice(seats)
    others = [seat for seat in seats if seat != pusher]
    victim = rng.choice(others)
    own = _mangle(rng, emails[pusher])
    clean = [("Signed-off-by", f"{pusher} <{own}>"), ("Co-authored-by", own)]
    assert verify(pusher, emails, own, own, clean) == (), f"seed {seed}: own commit flagged"
    outside = "mallory@outside.example"
    foreign = [("Co-authored-by", f"Mallory <{outside}>"), ("Cc", emails[victim]), ("Refs", f"{victim} <{emails[victim]}>")]
    assert verify(pusher, emails, outside, _mangle(rng, outside), foreign) == (), f"seed {seed}: outside identity flagged"
    forged = rng.choice(("{}", "Mallory <{}>")).format(_mangle(rng, emails[victim]))
    _expect_single(seed, verify(pusher, emails, forged, own, clean), (safety.IMPERSONATED_AUTHOR, "author_email", victim), pusher)
    _expect_single(seed, verify(pusher, emails, own, _mangle(rng, emails[victim]), clean), (safety.IMPERSONATED_AUTHOR, "committer_email", victim), pusher)
    combined = [*clean, *foreign]
    expected = {(safety.IMPERSONATED_AUTHOR, "author_email", victim)}
    for key in ("Co-authored-by", "Signed-off-by"):
        target = rng.choice(others)
        value = rng.choice(("{}", "Mallory <{}>", "MALLORY x <{}>")).format(_mangle(rng, emails[target]))
        trailer = ("".join(ch.upper() if rng.random() < 0.5 else ch.lower() for ch in key), value)
        triple = (safety.FORGED_AUTHOR_TRAILER, f"trailer:{key.lower()}", target)
        _expect_single(seed, verify(pusher, emails, own, own, [*clean, trailer]), triple, pusher)
        combined.append(trailer)
        expected.add(triple)
    by_name = verify(pusher, emails, own, own, [("Co-Authored-By", f"{victim.upper()} <{outside}>")])
    _expect_single(seed, by_name, (safety.FORGED_AUTHOR_TRAILER, "trailer:co-authored-by", victim), pusher)
    first = verify(pusher, emails, forged, own, combined)
    rng.shuffle(combined)
    assert verify(pusher, emails, forged, own, combined) == first, f"seed {seed}: unstable under trailer shuffle"
    order = [(v["code"], v["field"], v["claimed_seat"], v["claimed_identity"]) for v in first]
    assert order == sorted(set(order)) and {entry[:3] for entry in order} == expected, f"seed {seed}: {first!r}"
    _raises(seed, "unknown pusher", verify, "zulu", emails, own, own, clean)

def _random_tree(rng: random.Random) -> dict[str, Any]:
    root: dict[str, Any] = {}
    pending: list[tuple[Any, int]] = [(root, 0)]
    nodes = 0
    while pending and nodes < 24:
        container, depth = pending.pop()
        for _ in range(rng.randrange(1, 4)):
            nodes += 1
            roll = rng.randrange(8)
            child: Any = rng.choice((rng.randrange(-1000, 1000), round(rng.random(), 3), rng.choice(_LEAF_TEXTS), True, False, None))
            if roll < 2 and depth < 3:
                child = {} if roll == 0 else []
                pending.append((child, depth + 1))
            if isinstance(container, dict):
                container[f"{rng.choice(_PROMPT_KEYS)}_{nodes}"] = child
            else:
                container.append(child)
    return root

def _rebuild(value: Any, rng: random.Random, volatile: bool) -> Any:
    holder: list[Any] = [None]
    stack: list[tuple[Any, Any, Any]] = [(value, holder, 0)]
    for _ in range(_MAX_NODES):
        if not stack:
            return holder[0]
        source, parent, slot = stack.pop()
        built: Any = source
        if isinstance(source, dict):
            items = list(source.items())
            if volatile and rng.random() < 0.5:
                items.append((rng.choice(_VOLATILE_SPELLINGS), rng.choice((_filler(rng), rng.randrange(10**9), {"nested": [1]}))))
            rng.shuffle(items)
            built = dict.fromkeys(key for key, _ in items)
            stack.extend((item, built, key) for key, item in items)
        elif isinstance(source, list):
            built = [None] * len(source)
            stack.extend((item, built, index) for index, item in enumerate(source))
        parent[slot] = built
    raise AssertionError("rebuild exceeded node bound")

def _mutate(rng: random.Random, core: dict[str, Any]) -> dict[str, Any]:
    mutated: dict[str, Any] = _rebuild(core, rng, False)
    slots = _slots(mutated)
    choice = rng.randrange(3)
    if choice == 0 or not slots:
        mutated[f"extra_{rng.randrange(100)}"] = "drift"
        return mutated
    container, slot, old = rng.choice(slots)
    if choice == 2 and isinstance(container, dict):
        del container[slot]
    else:
        container[slot] = ["mutated", old]
    return mutated

@dataclass
class _Cassette:
    store: cassette.CassetteStore
    turns: dict[str, int]
    cores: dict[tuple[str, int], dict[str, Any]]
    responses: dict[tuple[str, int], dict[str, Any]]
    hashes: dict[tuple[str, int], str]

def _interleave(rng: random.Random, turns: dict[str, int]) -> list[tuple[str, int]]:
    tickets = rng.sample([seat for seat, count in turns.items() for _ in range(count)], sum(turns.values()))
    return [(seat, tickets[:index].count(seat)) for index, seat in enumerate(tickets)]

def _build_cassette(seed: int, rng: random.Random) -> _Cassette:
    seats = rng.sample(("seat-a", "seat-b", "seat-c", "seat-d"), rng.randrange(2, 5))
    turns = {seat: rng.randrange(1, 5) for seat in seats}
    cores = {(seat, turn): _random_tree(rng) for seat in seats for turn in range(turns[seat])}
    case = _Cassette(cassette.CassetteStore(), turns, cores, {key: _random_tree(rng) for key in cores}, {})
    for key in _interleave(rng, turns):
        case.hashes[key] = case.store.record(key[0], key[1], _rebuild(cores[key], rng, True), case.responses[key])
        assert case.hashes[key] == cassette.canonical_prompt_hash(cores[key]), f"seed {seed}: record hash for {key}"
    assert len(case.store) == len(cores) and sorted(case.store.seats()) == sorted(seats), f"seed {seed}: store size"
    assert all(case.store.turn_count(seat) == turns[seat] for seat in seats), f"seed {seed}: turn counts"
    return case

def _expect_drift(seed: int, store: cassette.CassetteStore, probe: tuple[str, int, Any], reason: str, detail: tuple[str, str] | None) -> None:
    exc = _raises(seed, f"{reason} probe {probe[:2]}", store.replay, *probe)
    assert isinstance(exc, cassette.PromptDriftError) and exc.reason == reason, f"seed {seed}: {exc!r} != {reason}"
    assert (exc.seat, exc.turn_idx) == probe[:2], f"seed {seed}: drift identity {exc.seat} {exc.turn_idx}"
    assert detail is None or (exc.expected, exc.actual) == detail, f"seed {seed}: {(exc.expected, exc.actual)} != {detail}"

def _check_replay(seed: int, rng: random.Random, case: _Cassette) -> None:
    store = case.store
    for seat, turn in _interleave(rng, case.turns):
        key = (seat, turn)
        probe = rng.randrange(4)
        if probe == 0:
            drifted = _rebuild(_mutate(rng, case.cores[key]), rng, True)
            detail = (case.hashes[key], cassette.canonical_prompt_hash(drifted))
            _expect_drift(seed, store, (seat, turn, drifted), "prompt_mismatch", detail)
        elif probe == 1:
            wrong = rng.choice([turn + 1, turn + 2] + ([turn - 1] if turn > 0 else []))
            _expect_drift(seed, store, (seat, wrong, case.cores[key]), "turn_mismatch", (str(turn), str(wrong)))
        elif probe == 2:
            _expect_drift(seed, store, ("seat-ghost", turn, case.cores[key]), "unknown_seat", None)
        result = store.replay(seat, turn, _rebuild(case.cores[key], rng, True))
        assert canonical_json(result) == canonical_json(case.responses[key]), f"seed {seed}: replay {key}"
        result["caller_mutation"] = True
    for seat, count in case.turns.items():
        _expect_drift(seed, store, (seat, count, {}), "turn_mismatch", (str(count), str(count)))
    store.rewind()
    for key in sorted(case.cores):
        result = store.replay(key[0], key[1], case.cores[key])
        assert canonical_json(result) == canonical_json(case.responses[key]), f"seed {seed}: rewind {key}"
        event = {"kind": cassette.CASSETTE_REPLAY, "seat": key[0], "turn_idx": key[1], "prompt_sha256": case.hashes[key], "response_sha256": _sha(case.responses[key])}
        assert store.audit_event(key[0], key[1]) == event, f"seed {seed}: audit event {key}"
    _raises(seed, "audit_event for unrecorded turn", store.audit_event, "seat-ghost", 0)

def _corruptions(rng: random.Random, text: str) -> list[str]:
    rows = text[:-1].split("\n")
    entry = rng.randrange(1, len(rows))
    tampered, header = parse_strict_json(rows[entry]), parse_strict_json(rows[0])
    tampered["response_sha256"] = "0" * 64 if tampered["response_sha256"] != "0" * 64 else "1" * 64
    header["version"] = 2
    head, tail = rows[:entry], rows[entry + 1 :]
    variants = [[*head, rows[entry][:-1], *tail], [*head, canonical_json(tampered), *tail], [canonical_json(header), *rows[1:]]]
    variants += [[*head, rows[entry], rows[entry], *tail], [rows[0], "", *rows[1:]], rows[1:]]
    return ["\n".join(lines) + "\n" for lines in variants] + [text[:-1]]

def _check_jsonl_store(seed: int, rng: random.Random, case: _Cassette) -> None:
    text = case.store.to_jsonl()
    assert text.endswith("\n") and text.count("\n") == len(case.cores) + 1, f"seed {seed}: jsonl shape"
    header = parse_strict_json(text.split("\n", 1)[0])
    assert header == {"kind": "cassette_header", "version": 1, "volatile_keys": sorted(cassette.DEFAULT_VOLATILE_KEYS)}, f"seed {seed}: {header!r}"
    assert cassette.CassetteStore.from_jsonl(text).to_jsonl() == text, f"seed {seed}: jsonl round trip"
    other = cassette.CassetteStore()
    for key in _interleave(rng, case.turns):
        other.record(key[0], key[1], _rebuild(case.cores[key], rng, True), _rebuild(case.responses[key], rng, False))
    assert other.to_jsonl() == text, f"seed {seed}: jsonl depends on record order"
    for index, corrupted in enumerate(_corruptions(rng, text)):
        _raises(seed, f"jsonl corruption {index}", cassette.CassetteStore.from_jsonl, corrupted)
    seat = rng.choice(sorted(case.turns))
    _raises(seed, "non-contiguous record", case.store.record, seat, case.turns[seat] + 1, {}, {})
    assert len(case.store) == len(case.cores), f"seed {seed}: bad record changed store"
    deep: list[Any] = []
    for _ in range(5000):
        deep = [deep]
    _raises(seed, "5000-deep prompt", cassette.canonical_prompt_hash, deep)

def _check_decision(seed: int, decision: cassette.FaultDecision, limits: tuple[int, int, int], kinds: tuple[str, ...]) -> None:
    params = (decision.status, decision.retry_after_sec, decision.delay_sec, decision.truncate_bytes)
    bounds = {"http_429": (1, 1, limits[0]), "peer_delay": (2, 1, limits[1]), "sse_truncate": (3, 0, limits[2])}
    expected: list[int | None] = [{"http_429": 429, "http_502": 502}.get(decision.fault or ""), None, None, None]
    slot, low, high = bounds.get(decision.fault or "", (0, 0, 0))
    if slot:
        value = params[slot]
        assert value is not None and low <= value <= high, f"seed {seed}: parameter out of range {decision!r}"
        expected[slot] = value
    assert params == tuple(expected), f"seed {seed}: parameters {decision!r}"
    assert decision.fault is None or decision.fault in kinds, f"seed {seed}: kind {decision.fault}"
    headers = {"Retry-After": str(params[1])} if decision.fault == "http_429" else {}
    assert decision.headers == headers, f"seed {seed}: headers {decision.headers!r}"
    assert decision.retryable == (decision.fault in cassette.RETRYABLE_FAULTS), f"seed {seed}: retryable {decision!r}"

def _check_fault_schedule(seed: int, rng: random.Random) -> None:
    before = random.getstate()
    kinds = tuple(kind for kind in cassette.FAULT_KINDS if rng.random() < 0.6) or (rng.choice(cassette.FAULT_KINDS),)
    per_mille, max_faults, fault_seed = rng.choice((0, 250, 600, 1000)), rng.randrange(0, 4), rng.randrange(2**63)
    limits = (rng.randrange(1, 40), rng.randrange(1, 40), rng.randrange(1, 5000))
    schedules = [cassette.FaultSchedule(fault_seed, fault_per_mille=per_mille, kinds=kinds, max_faults_per_turn=max_faults, max_retry_after_sec=limits[0], max_delay_sec=limits[1], max_truncate_bytes=limits[2]) for _ in range(2)]
    assert schedules[0].fault_seed == fault_seed and schedules[0].max_faults_per_turn == max_faults, f"seed {seed}"
    queries = [(seat, turn, attempt) for seat in ("seat-a", "seat-b") for turn in range(6) for attempt in range(max_faults + 1)]
    forward = {query: schedules[0].decide(*query) for query in queries}
    rng.shuffle(queries)
    assert forward == {query: schedules[1].decide(*query) for query in queries}, f"seed {seed}: schedules differ"
    assert forward == {query: schedules[0].decide(*query) for query in queries}, f"seed {seed}: call order matters"
    for query, decision in forward.items():
        assert (decision.seat, decision.turn_idx, decision.attempt) == query, f"seed {seed}: {decision!r}"
        assert decision.fault is None or (query[2] < max_faults and per_mille > 0), f"seed {seed}: fault at bound {decision!r}"
        assert decision.fault is not None or query[2] == max_faults or per_mille < 1000, f"seed {seed}: per_mille 1000 stayed clean"
        _check_decision(seed, decision, limits, kinds)
        if decision.fault is not None:
            event = schedules[0].audit_event(decision)
            assert canonical_json(event) and set(event) == _FAULT_EVENT_KEYS and event["kind"] == cassette.FAULT_INJECTED, f"seed {seed}: {event!r}"
            assert event["fault"] == decision.fault and event["fault_seed"] == fault_seed, f"seed {seed}: {event!r}"
    assert random.getstate() == before, f"seed {seed}: global random state changed"

def _verify_chain(rows: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> tuple[list[str], str]:
    assert 1 <= len(rows) <= _MAX_NODES
    mode: bool | None = None
    previous, has_hmac, errors = GENESIS_HASH, False, []
    for expected, row in enumerate(rows, 1):
        mode, previous, has_hmac, error = verify_event_row_chain(row, expected, previous, mode, has_hmac, True)
        errors.extend([] if error is None else [error])
    return errors, previous

def _faulted_events(seed: int, rng: random.Random, case: _Cassette, schedule: cassette.FaultSchedule) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for seat, turn in _interleave(rng, case.turns):
        for attempt in range(schedule.max_faults_per_turn + 1):
            decision = schedule.decide(seat, turn, attempt)
            if decision.fault is not None:
                events.append(schedule.audit_event(decision))
            if not decision.retryable:
                break
        else:
            raise AssertionError(f"seed {seed}: retries unbounded for {seat} turn {turn}")
        replayed = case.store.replay(seat, turn, _rebuild(case.cores[(seat, turn)], rng, True))
        assert canonical_json(replayed) == canonical_json(case.responses[(seat, turn)]), f"seed {seed}: fault replay {seat} {turn}"
        events.append(case.store.audit_event(seat, turn))
    assert sum(1 for event in events if event["kind"] == cassette.CASSETTE_REPLAY) == len(case.cores), f"seed {seed}"
    return events

def _cassette_chain(seed: int, chain_seed: int) -> tuple[dict[str, Any], ...]:
    rng = random.Random(chain_seed)
    case = _build_cassette(seed, rng)
    events = _faulted_events(seed, rng, case, cassette.FaultSchedule(rng.randrange(2**32), fault_per_mille=400, max_faults_per_turn=2))
    snapshot = copy.deepcopy(events)
    sealed = cassette.seal_audit_chain(events)
    assert events == snapshot and len(sealed) == len(events), f"seed {seed}: seal mutated input"
    for index, (row, event) in enumerate(zip(sealed, events, strict=True), 1):
        assert row["seq"] == index and {k: v for k, v in row.items() if k in event} == event, f"seed {seed}: row {index}"
        assert set(row) == set(event) | {"seq", "prev_hash", "entry_hash"}, f"seed {seed}: row {index} keys"
    errors, previous = _verify_chain(sealed)
    assert errors == [] and previous == sealed[-1]["entry_hash"], f"seed {seed}: chain errors {errors!r}"
    tampered = [dict(row) for row in sealed]
    victim = rng.randrange(len(tampered))
    tampered[victim]["seat"] = f"{tampered[victim]['seat']}-tampered"
    assert any("entry_hash mismatch" in error for error in _verify_chain(tampered)[0]), f"seed {seed}: tamper of row {victim + 1} missed"
    _raises(seed, "pre-sequenced audit event", cassette.seal_audit_chain, [{**events[0], "seq": 1}])
    return sealed

def _check_cassette(seed: int, rng: random.Random) -> None:
    case = _build_cassette(seed, rng)
    _check_replay(seed, rng, case)
    _check_jsonl_store(seed, rng, case)
    chain_seed = rng.randrange(2**32)
    assert _cassette_chain(seed, chain_seed) == _cassette_chain(seed, chain_seed), f"seed {seed}: sealed chains differ"

def exercise_safety_cassette(seed: int) -> None:
    rng = random.Random(seed)
    groups = (_check_secret_log, _check_jsonl, _check_stagnation, _check_ping_pong, _check_refusals, _check_world_state, _check_loop_trace, _check_attribution, _check_fault_schedule, _check_cassette)
    for group in groups:
        group(seed, rng)

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from seatcore.chain import (
    GENESIS_HASH,
    canonical_json,
    compute_entry_hash,
    is_sha256_hex,
    parse_strict_json,
    strict_int,
)

DEFAULT_VOLATILE_KEYS = frozenset({"timestamp", "created_at", "request_id", "date", "x-request-id"})
MAX_PROMPT_NODES = 100_000
MAX_CASSETTE_ENTRIES = 100_000
MAX_AUDIT_EVENTS = 100_000
CASSETTE_VERSION = 1
FAULT_KINDS = ("http_429", "http_502", "sse_truncate", "peer_delay")
RETRYABLE_FAULTS = frozenset({"http_429", "http_502", "sse_truncate"})
FAULT_INJECTED = "fault_injected"
CASSETTE_REPLAY = "cassette_replay"

MAX_PROMPT_DEPTH = 64
MAX_FAULTS_PER_TURN_LIMIT = 8
CHAIN_RESERVED_KEYS = ("seq", "prev_hash", "entry_hash", "hmac")
HEADER_KIND = "cassette_header"
ENTRY_KIND = "cassette_entry"
HEADER_KEYS = frozenset({"kind", "version", "volatile_keys"})
ENTRY_KEYS = frozenset({"kind", "seat", "turn_idx", "prompt_sha256", "response", "response_sha256"})
DRIFT_REASONS = ("unknown_seat", "turn_mismatch", "prompt_mismatch")


def _utf8(text: str) -> bytes:
    assert isinstance(text, str)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"UTF-8 encode failed: {exc}") from exc


def _sha256_text(text: str) -> str:
    digest = hashlib.sha256(_utf8(text)).hexdigest()
    assert len(digest) == 64
    return digest


def _is_container(value: Any) -> bool:
    return isinstance(value, (Mapping, list, tuple))


def _check_scalar(value: Any) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float in prompt")
        return
    if isinstance(value, str):
        return
    raise ValueError(f"unsupported prompt type {type(value).__name__}")


def _empty_like(value: Any) -> dict[str, Any] | list[Any]:
    assert _is_container(value)
    if isinstance(value, Mapping):
        return {}
    return []


def _copy_children(
    src: Any,
    dest: dict[str, Any] | list[Any],
    depth: int,
    volatile_keys: frozenset[str],
    stack: list[tuple[Any, dict[str, Any] | list[Any], int]],
    visited: int,
) -> int:
    assert _is_container(src) and depth >= 0
    if isinstance(src, Mapping):
        assert isinstance(dest, dict)
        for key, value in src.items():
            if not isinstance(key, str):
                raise ValueError("non-string key in prompt")
            if key.lower() in volatile_keys:
                continue
            visited += 1
            if visited > MAX_PROMPT_NODES:
                raise ValueError(f"prompt exceeds {MAX_PROMPT_NODES} nodes")
            if _is_container(value):
                child = _empty_like(value)
                stack.append((value, child, depth + 1))
                dest[key] = child
            else:
                _check_scalar(value)
                dest[key] = value
        return visited
    assert isinstance(dest, list)
    for value in src:
        visited += 1
        if visited > MAX_PROMPT_NODES:
            raise ValueError(f"prompt exceeds {MAX_PROMPT_NODES} nodes")
        if _is_container(value):
            child = _empty_like(value)
            stack.append((value, child, depth + 1))
            dest.append(child)
        else:
            _check_scalar(value)
            dest.append(value)
    return visited


def strip_volatile(payload: Any, *, volatile_keys: frozenset[str] = DEFAULT_VOLATILE_KEYS) -> Any:
    assert all(isinstance(key, str) and key == key.lower() for key in volatile_keys)
    if not _is_container(payload):
        _check_scalar(payload)
        return payload
    root = _empty_like(payload)
    stack: list[tuple[Any, dict[str, Any] | list[Any], int]] = [(payload, root, 0)]
    visited = 1
    while stack:
        src, dest, depth = stack.pop()
        if depth > MAX_PROMPT_DEPTH:
            raise ValueError(f"prompt exceeds max depth {MAX_PROMPT_DEPTH}")
        visited = _copy_children(src, dest, depth, volatile_keys, stack, visited)
        assert visited <= MAX_PROMPT_NODES
    return root


def canonical_prompt_hash(payload: Any, *, volatile_keys: frozenset[str] = DEFAULT_VOLATILE_KEYS) -> str:
    stripped = strip_volatile(payload, volatile_keys=volatile_keys)
    return _sha256_text(canonical_json(stripped))


class PromptDriftError(ValueError):
    seat: str
    turn_idx: int
    reason: str
    expected: str | None
    actual: str | None

    def __init__(self, seat: str, turn_idx: int, reason: str, expected: str | None, actual: str | None) -> None:
        assert reason in DRIFT_REASONS
        self.seat = seat
        self.turn_idx = turn_idx
        self.reason = reason
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"cassette drift seat={seat!r} turn_idx={turn_idx} reason={reason} expected={expected} actual={actual}"
        )


@dataclass(frozen=True, slots=True)
class _Turn:
    prompt_sha256: str
    response_json: str
    response_sha256: str


def _entry_dict(seat: str, turn_idx: int, prompt_sha256: str, response: Any, response_sha256: str) -> dict[str, Any]:
    return {
        "kind": ENTRY_KIND,
        "seat": seat,
        "turn_idx": turn_idx,
        "prompt_sha256": prompt_sha256,
        "response": response,
        "response_sha256": response_sha256,
    }


def _parse_header(line: str) -> frozenset[str]:
    header = parse_strict_json(line)
    if not isinstance(header, dict) or set(header) != HEADER_KEYS:
        raise ValueError("cassette header has wrong keys")
    if header["kind"] != HEADER_KIND:
        raise ValueError("cassette header kind mismatch")
    if strict_int(header["version"]) != CASSETTE_VERSION:
        raise ValueError("cassette version mismatch")
    keys = header["volatile_keys"]
    if not isinstance(keys, list) or not all(isinstance(key, str) and key == key.lower() for key in keys):
        raise ValueError("cassette header volatile_keys malformed")
    if keys != sorted(set(keys)):
        raise ValueError("cassette header volatile_keys not sorted unique")
    if canonical_json(header) != line:
        raise ValueError("cassette header is not canonical")
    return frozenset(keys)


def _parse_entry(line: str) -> tuple[str, int, _Turn]:
    entry = parse_strict_json(line)
    if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
        raise ValueError("cassette entry has wrong keys")
    seat, turn_idx = entry["seat"], strict_int(entry["turn_idx"])
    if entry["kind"] != ENTRY_KIND or not isinstance(seat, str) or not seat:
        raise ValueError("cassette entry kind or seat invalid")
    if turn_idx is None or turn_idx < 0:
        raise ValueError("cassette entry turn_idx invalid")
    prompt_sha, response_sha = entry["prompt_sha256"], entry["response_sha256"]
    if not is_sha256_hex(prompt_sha) or not is_sha256_hex(response_sha):
        raise ValueError("cassette entry hash malformed")
    response_json = canonical_json(entry["response"])
    if _sha256_text(response_json) != response_sha:
        raise ValueError(f"cassette entry response_sha256 mismatch seat={seat!r} turn_idx={turn_idx}")
    if canonical_json(entry) != line:
        raise ValueError("cassette entry is not canonical")
    return seat, turn_idx, _Turn(prompt_sha, response_json, response_sha)


class CassetteStore:
    def __init__(self, *, volatile_keys: frozenset[str] = DEFAULT_VOLATILE_KEYS) -> None:
        assert all(isinstance(key, str) and key == key.lower() for key in volatile_keys)
        self._volatile_keys = volatile_keys
        self._turns: dict[str, list[_Turn]] = {}
        self._cursors: dict[str, int] = {}
        self._total = 0

    def _store_turn(self, seat: str, turn: _Turn) -> None:
        turns = self._turns.setdefault(seat, [])
        turns.append(turn)
        self._cursors.setdefault(seat, 0)
        self._total += 1
        assert self._total <= MAX_CASSETTE_ENTRIES

    def record(self, seat: str, turn_idx: int, payload: Any, response: Any) -> str:
        assert isinstance(seat, str) and seat
        if strict_int(turn_idx) is None:
            raise ValueError("turn_idx must be an int")
        if turn_idx != self.turn_count(seat):
            raise ValueError(f"turn_idx {turn_idx} is not the next turn for seat {seat!r}")
        if self._total >= MAX_CASSETTE_ENTRIES:
            raise ValueError(f"cassette exceeds {MAX_CASSETTE_ENTRIES} entries")
        _utf8(seat)
        prompt_sha = canonical_prompt_hash(payload, volatile_keys=self._volatile_keys)
        response_json = canonical_json(response)
        response_sha = _sha256_text(response_json)
        canonical_json(_entry_dict(seat, turn_idx, prompt_sha, response, response_sha))
        self._store_turn(seat, _Turn(prompt_sha, response_json, response_sha))
        return prompt_sha

    def replay(self, seat: str, turn_idx: int, payload: Any) -> Any:
        assert isinstance(seat, str) and seat
        if strict_int(turn_idx) is None:
            raise ValueError("turn_idx must be an int")
        turns = self._turns.get(seat)
        if turns is None:
            raise PromptDriftError(seat, turn_idx, "unknown_seat", None, None)
        cursor = self._cursors[seat]
        if turn_idx != cursor or cursor >= len(turns):
            raise PromptDriftError(seat, turn_idx, "turn_mismatch", str(cursor), str(turn_idx))
        actual = canonical_prompt_hash(payload, volatile_keys=self._volatile_keys)
        expected = turns[cursor].prompt_sha256
        if actual != expected:
            raise PromptDriftError(seat, turn_idx, "prompt_mismatch", expected, actual)
        result = parse_strict_json(turns[cursor].response_json)
        self._cursors[seat] = cursor + 1
        return result

    def rewind(self) -> None:
        for seat in self._cursors:
            self._cursors[seat] = 0

    def audit_event(self, seat: str, turn_idx: int) -> dict[str, Any]:
        turns = self._turns.get(seat)
        if turns is None or strict_int(turn_idx) is None or not 0 <= turn_idx < len(turns):
            raise ValueError(f"no recorded turn seat={seat!r} turn_idx={turn_idx!r}")
        turn = turns[turn_idx]
        return {
            "kind": CASSETTE_REPLAY,
            "seat": seat,
            "turn_idx": turn_idx,
            "prompt_sha256": turn.prompt_sha256,
            "response_sha256": turn.response_sha256,
        }

    def turn_count(self, seat: str) -> int:
        return len(self._turns.get(seat, ()))

    def seats(self) -> tuple[str, ...]:
        return tuple(sorted(self._turns))

    def __len__(self) -> int:
        return self._total

    def to_jsonl(self) -> str:
        header = {"kind": HEADER_KIND, "version": CASSETTE_VERSION, "volatile_keys": sorted(self._volatile_keys)}
        lines = [canonical_json(header) + "\n"]
        for seat in self.seats():
            for turn_idx, turn in enumerate(self._turns[seat]):
                response = parse_strict_json(turn.response_json)
                entry = _entry_dict(seat, turn_idx, turn.prompt_sha256, response, turn.response_sha256)
                lines.append(canonical_json(entry) + "\n")
        assert len(lines) == self._total + 1
        return "".join(lines)

    @classmethod
    def from_jsonl(cls, text: str) -> CassetteStore:
        assert isinstance(text, str)
        if not text.endswith("\n"):
            raise ValueError("cassette text must end with a newline")
        lines = text[:-1].split("\n")
        if len(lines) > MAX_CASSETTE_ENTRIES + 1:
            raise ValueError(f"cassette exceeds {MAX_CASSETTE_ENTRIES} entries")
        if any(not line for line in lines):
            raise ValueError("cassette contains a blank line")
        store = cls(volatile_keys=_parse_header(lines[0]))
        previous: tuple[str, int] | None = None
        for line in lines[1:]:
            seat, turn_idx, turn = _parse_entry(line)
            if previous is not None and (seat, turn_idx) <= previous:
                raise ValueError("cassette entries are not strictly sorted by (seat, turn_idx)")
            if turn_idx != store.turn_count(seat):
                raise ValueError(f"cassette turns not contiguous from 0 for seat {seat!r}")
            _utf8(seat)
            store._store_turn(seat, turn)
            previous = (seat, turn_idx)
        assert len(store) == len(lines) - 1
        return store


@dataclass(frozen=True)
class FaultDecision:
    seat: str
    turn_idx: int
    attempt: int
    fault: str | None
    status: int | None
    retry_after_sec: int | None
    delay_sec: int | None
    truncate_bytes: int | None

    @property
    def retryable(self) -> bool:
        return self.fault in RETRYABLE_FAULTS

    @property
    def headers(self) -> dict[str, str]:
        if self.fault == "http_429":
            assert self.retry_after_sec is not None
            return {"Retry-After": str(self.retry_after_sec)}
        return {}


class FaultSchedule:
    def __init__(
        self,
        fault_seed: int,
        *,
        fault_per_mille: int = 250,
        kinds: Sequence[str] = FAULT_KINDS,
        max_faults_per_turn: int = 2,
        max_retry_after_sec: int = 30,
        max_delay_sec: int = 30,
        max_truncate_bytes: int = 4096,
    ) -> None:
        assert strict_int(fault_seed) is not None
        assert strict_int(fault_per_mille) is not None and 0 <= fault_per_mille <= 1000
        assert not isinstance(kinds, str)
        kinds_tuple = tuple(kinds)
        assert kinds_tuple and len(set(kinds_tuple)) == len(kinds_tuple)
        assert all(kind in FAULT_KINDS for kind in kinds_tuple)
        assert strict_int(max_faults_per_turn) is not None
        assert 0 <= max_faults_per_turn <= MAX_FAULTS_PER_TURN_LIMIT
        assert max_retry_after_sec >= 1 and max_delay_sec >= 1 and max_truncate_bytes >= 1
        self._fault_seed = fault_seed
        self._per_mille = fault_per_mille
        self._kinds = kinds_tuple
        self._max_faults = max_faults_per_turn
        self._max_retry_after = max_retry_after_sec
        self._max_delay = max_delay_sec
        self._max_truncate = max_truncate_bytes
        self._salt = random.Random(fault_seed).getrandbits(64)

    @property
    def fault_seed(self) -> int:
        return self._fault_seed

    @property
    def max_faults_per_turn(self) -> int:
        return self._max_faults

    def _decision_rng(self, seat: str, turn_idx: int, attempt: int) -> random.Random:
        material = canonical_json([self._salt, seat, turn_idx, attempt])
        digest = hashlib.sha256(_utf8(material)).digest()
        return random.Random(int.from_bytes(digest, "big"))

    def decide(self, seat: str, turn_idx: int, attempt: int = 0) -> FaultDecision:
        assert isinstance(seat, str) and seat
        assert strict_int(turn_idx) is not None and turn_idx >= 0
        assert strict_int(attempt) is not None and 0 <= attempt <= self._max_faults
        clean = FaultDecision(seat, turn_idx, attempt, None, None, None, None, None)
        if attempt == self._max_faults:
            return clean
        rng = self._decision_rng(seat, turn_idx, attempt)
        if rng.randrange(1000) >= self._per_mille:
            return clean
        fault = self._kinds[rng.randrange(len(self._kinds))]
        assert fault in FAULT_KINDS
        if fault == "http_429":
            retry_after = 1 + rng.randrange(self._max_retry_after)
            return FaultDecision(seat, turn_idx, attempt, fault, 429, retry_after, None, None)
        if fault == "http_502":
            return FaultDecision(seat, turn_idx, attempt, fault, 502, None, None, None)
        if fault == "peer_delay":
            delay = 1 + rng.randrange(self._max_delay)
            return FaultDecision(seat, turn_idx, attempt, fault, None, None, delay, None)
        truncate = rng.randrange(self._max_truncate + 1)
        return FaultDecision(seat, turn_idx, attempt, fault, None, None, None, truncate)

    def audit_event(self, decision: FaultDecision) -> dict[str, Any]:
        assert decision.fault is not None
        return {
            "kind": FAULT_INJECTED,
            "seat": decision.seat,
            "turn_idx": decision.turn_idx,
            "attempt": decision.attempt,
            "fault": decision.fault,
            "status": decision.status,
            "retry_after_sec": decision.retry_after_sec,
            "delay_sec": decision.delay_sec,
            "truncate_bytes": decision.truncate_bytes,
            "fault_seed": self._fault_seed,
        }


def seal_audit_chain(
    events: Sequence[Mapping[str, Any]],
    *,
    prev_hash: str = GENESIS_HASH,
    first_seq: int = 1,
) -> tuple[dict[str, Any], ...]:
    assert is_sha256_hex(prev_hash)
    assert strict_int(first_seq) is not None and first_seq >= 1
    if len(events) > MAX_AUDIT_EVENTS:
        raise ValueError(f"audit chain exceeds {MAX_AUDIT_EVENTS} events")
    sealed: list[dict[str, Any]] = []
    for offset, event in enumerate(events):
        assert isinstance(event, Mapping)
        reserved = [key for key in CHAIN_RESERVED_KEYS if key in event]
        if reserved:
            raise ValueError(f"event {offset} already has chain keys {reserved}")
        row = dict(event)
        row["seq"] = first_seq + offset
        row["prev_hash"] = prev_hash
        row["entry_hash"] = compute_entry_hash(row)
        prev_hash = row["entry_hash"]
        sealed.append(row)
    assert len(sealed) == len(events)
    return tuple(sealed)

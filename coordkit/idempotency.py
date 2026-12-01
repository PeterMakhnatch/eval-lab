from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .codec import Reject, canonical_json, clean_str, is_sha256_hex, strict_int

IDEMPOTENCY_HEADER = "x-idempotency-key"
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
WAL_VERSION = 1


def clean_key(raw: Any) -> str | None:
    value = raw
    if isinstance(value, (list, tuple)):
        if len(value) != 1 or not isinstance(value[0], str):
            return None
        value = value[0]
    return value if isinstance(value, str) and KEY_RE.fullmatch(value) is not None else None


def _component(raw: Any) -> str:
    value = clean_str(raw, 256)
    assert value is not None and value == raw
    return value


@dataclass(frozen=True)
class _Entry:
    body_sha256: str
    status: int
    response_text: str
    seq: int


class IdempotencyCache:
    def __init__(self, max_keys_per_seat: int = 1024, max_seats: int = 4096):
        clean_max_keys = strict_int(max_keys_per_seat)
        clean_max_seats = strict_int(max_seats)
        assert clean_max_keys is not None and 1 <= clean_max_keys <= 1_000_000
        assert clean_max_seats is not None and 1 <= clean_max_seats <= 1_000_000
        self.max_keys_per_seat = clean_max_keys
        self.max_seats = clean_max_seats
        self._seats: dict[str, dict[tuple[str, str, str], _Entry]] = {}

    def lookup(self, seat, method, route, key, body_sha256) -> tuple[int, dict[str, Any], int] | None:
        clean_idem = clean_key(key)
        if clean_idem is None:
            raise Reject(400, "invalid_idempotency_key")
        entry_key = (_component(seat), _component(method), _component(route), clean_idem)
        entry = self._seats.get(entry_key[0], {}).get(entry_key[1:])
        if entry is None:
            return None
        if entry.body_sha256 != body_sha256:
            raise Reject(409, "idempotency_key_conflict", first_seq=entry.seq)
        response = json.loads(entry.response_text)
        assert isinstance(response, dict)
        return entry.status, response, entry.seq

    def store(self, seat, method, route, key, body_sha256, status, response, seq) -> None:
        clean_seat = _component(seat)
        clean_method = _component(method)
        clean_route = _component(route)
        clean_idem = clean_key(key)
        clean_status = strict_int(status)
        clean_seq = strict_int(seq)
        assert clean_idem is not None
        assert is_sha256_hex(body_sha256)
        assert clean_status is not None and 100 <= clean_status <= 599
        assert isinstance(response, dict)
        assert clean_seq is not None and clean_seq >= 1
        response_text = canonical_json(response)
        entry_key = (clean_method, clean_route, clean_idem)
        entries = self._seats.get(clean_seat)
        assert entries is None or entry_key not in entries
        if entries is None:
            assert len(self._seats) < self.max_seats
            entries = {}
            self._seats[clean_seat] = entries
        entries[entry_key] = _Entry(body_sha256, clean_status, response_text, clean_seq)
        eviction_count = max(0, len(entries) - self.max_keys_per_seat)
        assert eviction_count <= self.max_keys_per_seat + 1
        for _ in range(eviction_count):
            oldest = min(entries, key=lambda item: (entries[item].seq, item))
            del entries[oldest]
        assert len(entries) <= self.max_keys_per_seat

    def size(self, seat: str) -> int:
        return len(self._seats.get(_component(seat), {}))

    def to_wal(self) -> dict[str, Any]:
        seats: dict[str, Any] = {}
        for seat in sorted(self._seats):
            entries = self._seats[seat]
            ordered = sorted(entries, key=lambda item: (entries[item].seq, item))
            seats[seat] = [
                {
                    "method": method,
                    "route": route,
                    "key": key,
                    "body_sha256": entries[(method, route, key)].body_sha256,
                    "status": entries[(method, route, key)].status,
                    "response": json.loads(entries[(method, route, key)].response_text),
                    "seq": entries[(method, route, key)].seq,
                }
                for method, route, key in ordered
            ]
        return {"version": WAL_VERSION, "seats": seats}

    snapshot = to_wal

    @classmethod
    def from_wal(cls, doc: Any, max_keys_per_seat: int = 1024) -> IdempotencyCache:
        try:
            cache = cls(max_keys_per_seat=max_keys_per_seat)
            assert isinstance(doc, dict) and set(doc) == {"version", "seats"}
            assert strict_int(doc["version"]) == WAL_VERSION and not isinstance(doc["version"], bool)
            raw_seats = doc["seats"]
            assert isinstance(raw_seats, dict) and len(raw_seats) <= cache.max_seats
            for raw_seat, raw_entries in raw_seats.items():
                seat = _component(raw_seat)
                assert isinstance(raw_entries, list) and len(raw_entries) <= cache.max_keys_per_seat
                entries: dict[tuple[str, str, str], _Entry] = {}
                for raw_entry in raw_entries:
                    assert isinstance(raw_entry, dict)
                    assert set(raw_entry) == {"method", "route", "key", "body_sha256", "status", "response", "seq"}
                    method = _component(raw_entry["method"])
                    route = _component(raw_entry["route"])
                    key = clean_key(raw_entry["key"])
                    body_hash = raw_entry["body_sha256"]
                    status = strict_int(raw_entry["status"])
                    seq = strict_int(raw_entry["seq"])
                    response = raw_entry["response"]
                    assert key is not None and key == raw_entry["key"]
                    assert is_sha256_hex(body_hash)
                    assert status is not None and 100 <= status <= 599
                    assert isinstance(response, dict)
                    assert seq is not None and seq >= 1
                    entry_key = (method, route, key)
                    assert entry_key not in entries
                    entries[entry_key] = _Entry(body_hash, status, canonical_json(response), seq)
                cache._seats[seat] = entries
            return cache
        except (AssertionError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("invalid_idempotency_wal") from exc

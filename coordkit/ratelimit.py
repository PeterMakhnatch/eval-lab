from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .codec import clean_str, strict_int

MICRO = 1_000_000
MAX_PENDING = 2**63 - 1


def _now_us(now: Any) -> int:
    assert isinstance(now, (int, float)) and not isinstance(now, bool) and math.isfinite(now)
    value = round(now * MICRO)
    assert isinstance(value, int)
    return value


def _seat(raw: Any) -> str:
    value = clean_str(raw, 256)
    assert value is not None and value == raw
    return value


@dataclass
class _BucketState:
    tokens: int
    last_us: int
    fraction: int


class TokenBucket:
    def __init__(self, capacity: int, refill_per_sec: float, max_seats: int = 4096):
        clean_capacity = strict_int(capacity)
        clean_max_seats = strict_int(max_seats)
        assert clean_capacity is not None and clean_capacity >= 1
        assert clean_max_seats is not None and 1 <= clean_max_seats <= MICRO
        assert isinstance(refill_per_sec, (int, float)) and not isinstance(refill_per_sec, bool)
        assert math.isfinite(refill_per_sec) and refill_per_sec > 0
        self.capacity = clean_capacity
        self.refill_per_sec = float(refill_per_sec)
        self.max_seats = clean_max_seats
        self._capacity_micro = clean_capacity * MICRO
        self._rate_num, self._rate_den = self.refill_per_sec.as_integer_ratio()
        self._states: dict[str, _BucketState] = {}

    def _refill(self, state: _BucketState, now_us: int) -> tuple[int, int, int]:
        effective_us = max(now_us, state.last_us)
        elapsed = effective_us - state.last_us
        assert 0 <= state.tokens <= self._capacity_micro
        assert 0 <= state.fraction < self._rate_den
        added, fraction = divmod(state.fraction + elapsed * self._rate_num, self._rate_den)
        if state.tokens + added >= self._capacity_micro:
            return self._capacity_micro, 0, effective_us
        return state.tokens + added, fraction, effective_us

    def take(self, seat: str, now: float) -> tuple[bool, float]:
        clean_seat = _seat(seat)
        now_us = _now_us(now)
        state = self._states.get(clean_seat)
        if state is None:
            assert len(self._states) < self.max_seats
            self._states[clean_seat] = _BucketState(self._capacity_micro - MICRO, now_us, 0)
            return True, 0.0
        tokens, fraction, effective_us = self._refill(state, now_us)
        if tokens < MICRO:
            needed = (MICRO - tokens) * self._rate_den - fraction
            wait_us = (needed + self._rate_num - 1) // self._rate_num
            retry_us = wait_us + effective_us - now_us
            assert retry_us > 0
            return False, retry_us / MICRO
        state.tokens = tokens - MICRO
        state.fraction = fraction
        state.last_us = effective_us
        assert 0 <= state.tokens <= self._capacity_micro
        assert 0 <= state.fraction < self._rate_den
        return True, 0.0

    def peek(self, seat: str, now: float) -> float:
        clean_seat = _seat(seat)
        now_us = _now_us(now)
        state = self._states.get(clean_seat)
        if state is None:
            return float(self.capacity)
        tokens, _, _ = self._refill(state, now_us)
        return tokens / MICRO

    def snapshot(self) -> dict[str, Any]:
        return {
            "capacity": self.capacity,
            "refill_per_sec": self.refill_per_sec,
            "seats": {
                seat: {
                    "tokens_micro": self._states[seat].tokens,
                    "last_seen_us": self._states[seat].last_us,
                    "fraction_numerator": self._states[seat].fraction,
                }
                for seat in sorted(self._states)
            },
        }


class RateLimitCoalescer:
    def __init__(self, window_sec: float, max_seats: int = 4096):
        clean_max_seats = strict_int(max_seats)
        assert clean_max_seats is not None and 1 <= clean_max_seats <= MICRO
        assert isinstance(window_sec, (int, float)) and not isinstance(window_sec, bool)
        assert math.isfinite(window_sec) and window_sec > 0
        self.window_sec = float(window_sec)
        self.window_us = round(self.window_sec * MICRO)
        assert self.window_us >= 1
        self.max_seats = clean_max_seats
        self._windows: dict[str, int] = {}
        self._pending: dict[str, int] = {}
        self._seats: set[str] = set()

    def _prepare(self, raw_seat: Any) -> str:
        seat = _seat(raw_seat)
        assert seat in self._seats or len(self._seats) < self.max_seats
        return seat

    def note_denied(self, seat: str, now: float) -> tuple[bool, int]:
        clean_seat = self._prepare(seat)
        now_us = _now_us(now)
        start_us = self._windows.get(clean_seat)
        effective_us = max(now_us, start_us) if start_us is not None else now_us
        pending = self._pending.get(clean_seat, 0)
        if start_us is None or effective_us - start_us >= self.window_us:
            self._seats.add(clean_seat)
            self._windows[clean_seat] = effective_us
            self._pending[clean_seat] = 0
            return True, pending
        assert pending < MAX_PENDING
        self._pending[clean_seat] = pending + 1
        return False, pending + 1

    def pending(self, seat: str) -> int:
        return self._pending.get(_seat(seat), 0)

    def set_pending(self, seat: str, count: int) -> None:
        clean_seat = self._prepare(seat)
        clean_count = strict_int(count)
        assert clean_count is not None and 0 <= clean_count <= MAX_PENDING
        self._seats.add(clean_seat)
        self._pending[clean_seat] = clean_count

    def drain(self) -> dict[str, int]:
        result = {seat: self._pending[seat] for seat in sorted(self._pending) if self._pending[seat] > 0}
        self._pending.clear()
        return result

    def snapshot(self) -> dict[str, Any]:
        return {
            "window_sec": self.window_sec,
            "window_start_us": {seat: self._windows[seat] for seat in sorted(self._windows)},
        }

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from random import Random

from muster.lab.api import Schedule
from muster.lab.load import LabError

_MAX_TEXT = 131_072
_MAX_SEED = 2**64 - 1
_MAX_RUN = 20_000
_MAX_ORDER = 20_000
_MAX_SEAT = 128


class RoundRobin:
    def __init__(self) -> None:
        self.last = ""

    def pick(self, ready: list[str], step: int) -> str:
        assert ready
        self.last = ready[bisect_right(ready, self.last) % len(ready)]
        return self.last


class Seeded:
    def __init__(self, seed: int) -> None:
        self.rng = Random(seed)

    def pick(self, ready: list[str], step: int) -> str:
        assert ready
        return self.rng.choice(ready)


class Bursty:
    def __init__(self, seed: int, run: int) -> None:
        assert run >= 1
        self.rng = Random(seed)
        self.run = run
        self.remaining = 0
        self.seat = ""

    def pick(self, ready: list[str], step: int) -> str:
        assert ready
        if self.remaining == 0 or self.seat not in ready:
            choices = [seat for seat in ready if seat != self.seat] if len(ready) > 1 else ready
            self.seat = self.rng.choice(choices)
            self.remaining = self.rng.randint(1, self.run)
        self.remaining -= 1
        return self.seat


class Scripted:
    def __init__(self, order: Sequence[str]) -> None:
        self.order = tuple(order)

    def pick(self, ready: list[str], step: int) -> str:
        assert ready and step >= 0
        if step < len(self.order) and self.order[step] in ready:
            return self.order[step]
        return ready[0]


def _number(text: str, minimum: int, maximum: int) -> int:
    if not text.isascii() or not text.isdigit():
        raise ValueError("expected decimal digits")
    value = int(text)
    if not minimum <= value <= maximum:
        raise ValueError("number outside accepted range")
    return value


def parse(text: str) -> Schedule:
    try:
        if (not isinstance(text, str) or not text or len(text) > _MAX_TEXT
                or any(not character.isprintable() for character in text)):
            raise ValueError("invalid schedule text")
        parts = text.split(":")
        match parts:
            case ["round"]:
                return RoundRobin()
            case ["seed", seed]:
                return Seeded(_number(seed, 0, _MAX_SEED))
            case ["bursty", seed, run]:
                return Bursty(_number(seed, 0, _MAX_SEED), _number(run, 1, _MAX_RUN))
            case ["order", order]:
                seats = order.split(",") if order else []
                if (len(seats) > _MAX_ORDER
                        or any(not seat or len(seat) > _MAX_SEAT or seat != seat.strip()
                               for seat in seats)):
                    raise ValueError("invalid order seats")
                return Scripted(seats)
    except (ValueError, OverflowError) as error:
        raise LabError(f"invalid schedule: {text!r}") from error
    raise LabError(f"invalid schedule: {text!r}; use round, seed:N, bursty:N:R or order:p1,p2")

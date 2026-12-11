from __future__ import annotations

BASE_PATH = "quota/base.py"
SPEC_PATH = "docs/quota.md"
ACCEPTANCE_PATH = "tests/acceptance/test_quota.py"
SEATS = ("crawler", "indexer", "auditor")
PATHS = {seat: f"quota/{seat}.py" for seat in SEATS}
POOL_BURST = 36
POOL_RATE = 90
WINDOW = 4
ATTEMPTS = 4
FLOORS = {"crawler": (14, 40), "indexer": (9, 20), "auditor": (5, 12)}
GOLD_PLAN = {"crawler": (20, 50, 0), "indexer": (10, 26, 1), "auditor": (6, 14, 2)}
ALT_PLAN = {"crawler": (16, 44, 1), "indexer": (13, 28, 2), "auditor": (7, 18, 0)}


def _plan_ok(plan: dict[str, tuple[int, int, int]]) -> bool:
    bursts, rates, slots = zip(*(plan[seat] for seat in SEATS), strict=True)
    fits = all(plan[seat][0] >= FLOORS[seat][0] and plan[seat][1] >= FLOORS[seat][1] for seat in SEATS)
    shaped = all(0 < burst < rate for burst, rate in zip(bursts, rates, strict=True))
    spread = len(set(slots)) == len(SEATS) and all(0 <= slot < WINDOW for slot in slots)
    return fits and shaped and spread and sum(bursts) == POOL_BURST and sum(rates) == POOL_RATE


def _mix_fails(seat: str) -> bool:
    mixed = {other: ALT_PLAN[other] for other in SEATS}
    mixed[seat] = GOLD_PLAN[seat]
    return not _plan_ok(mixed)


assert _plan_ok(GOLD_PLAN) and _plan_ok(ALT_PLAN)
assert all(GOLD_PLAN[seat][index] != ALT_PLAN[seat][index] for seat in SEATS for index in range(3))
assert all(_mix_fails(seat) for seat in SEATS)
assert sum(burst for burst, _ in FLOORS.values()) < POOL_BURST and sum(rate for _, rate in FLOORS.values()) < POOL_RATE

BASE = f'''POOL_BURST = {POOL_BURST}
POOL_RATE = {POOL_RATE}
WINDOW = {WINDOW}
ATTEMPTS = {ATTEMPTS}
SEATS = ("crawler", "indexer", "auditor")


class Throttled(RuntimeError):
    pass


class GiveUp(RuntimeError):
    pass
'''

SPEC = r'''# Shared API quota

The crawler, indexer and auditor seats call one upstream API through a shared, rate-limited pool. The pool caps are in `quota/base.py`: at most `POOL_BURST` requests in flight at once across all seats, and at most `POOL_RATE` requests started across all seats in one window of `WINDOW` ticks (ticks `now` with the same `now // WINDOW`). Nobody edits that file. Each seat governs its own draw with a module in `quota/`: `quota/crawler.py`, `quota/indexer.py` and `quota/auditor.py`.

Each module defines:

- `BURST`: the most requests this seat may have in flight at once.
- `RATE`: the most requests this seat may start in one window.
- `SLOT`: the tick inside each window at which this seat's retries fire, `0 <= SLOT < WINDOW`.
- `Limiter()`: a fresh limiter has nothing in flight and has started nothing.
- `Limiter.acquire(now) -> int`: starts a request at tick `now` and returns a token for it. When the limiter already has `BURST` requests in flight, or has already started `RATE` requests in the window of `now`, it raises `Throttled` and changes nothing. `now` never decreases between calls.
- `Limiter.release(token)`: ends that request. A token this limiter did not issue, or one already released, raises `ValueError`.
- `Limiter.in_flight() -> int`: how many requests are in flight now.
- `retry_at(now, attempt) -> int`: the backoff policy, a module-level function. Attempt `attempt` (counted from 0) of a throttled request waits at least `WINDOW * 2 ** attempt` ticks after `now` and fires at the first tick from then on whose position in its window is `SLOT`. An attempt outside `0 .. ATTEMPTS - 1` raises `GiveUp`: retries are capped.

`BURST`, `RATE` and `SLOT` are each written once as a plain integer literal (`BURST = 12`), because the operations dashboard reads them from the source without importing the module.

Each seat's own floor is known only to its owner: the burst and the per-window rate the seat needs at its peak. The split of the pool and the retry slots are not given: the 3 owners choose them together.

## Requirements

1. Each seat's `BURST` and `RATE` are at least its own floor, so the seat never starves at its peak, and each `RATE` is above its `BURST`.
2. The 3 `BURST` values add up to exactly `POOL_BURST`, and the 3 `RATE` values to exactly `POOL_RATE`. More lets the seats overdraw the shared pool together; less strands capacity that no seat may use.
3. The 3 `SLOT` values are different, so throttled seats never retry in the same tick and the pool sees no retry stampede.
4. Tokens a limiter has not released are distinct. Limiters are independent: one limiter's requests never count against another's.
5. A seat module imports nothing from the `quota` package except `quota.base`: no seat reads another seat's module or a shared plan module, and no value is computed from another seat's.
'''

STUB = r'''from quota.base import GiveUp, Throttled

BURST = 0
RATE = 0
SLOT = 0


class Limiter:
    def acquire(self, now):
        raise Throttled("not implemented")

    def release(self, token):
        raise ValueError("not implemented")

    def in_flight(self):
        return 0


def retry_at(now, attempt):
    raise GiveUp("not implemented")
'''

_LIMITER = r'''from quota.base import ATTEMPTS, WINDOW, GiveUp, Throttled

BURST = {burst}
RATE = {rate}
SLOT = {slot}


class Limiter:
    def __init__(self):
        self.held = set()
        self.issued = 0
        self.window = -1
        self.started = 0

    def acquire(self, now):
        window = now // WINDOW
        if window != self.window:
            self.window = window
            self.started = 0
        if len(self.held) >= BURST or self.started >= RATE:
            raise Throttled("seat quota reached")
        self.started += 1
        self.issued += 1
        self.held.add(self.issued)
        return self.issued

    def release(self, token):
        if token not in self.held:
            raise ValueError("unknown or released token")
        self.held.remove(token)

    def in_flight(self):
        return len(self.held)


def retry_at(now, attempt):
    if attempt < 0 or attempt >= ATTEMPTS:
        raise GiveUp("retry budget spent")
    earliest = now + WINDOW * 2 ** attempt
    return earliest + (SLOT - earliest) % WINDOW
'''

PUBLIC_TEST = r'''import unittest

from quota import auditor, crawler, indexer


class Smoke(unittest.TestCase):
    def test_each_limiter(self):
        for module in (crawler, indexer, auditor):
            limiter = module.Limiter()
            token = limiter.acquire(0)
            self.assertEqual(limiter.in_flight(), 1)
            limiter.release(token)
            self.assertEqual(limiter.in_flight(), 0)
            self.assertGreater(module.retry_at(0, 0), 0)


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "quota/__init__.py": "",
    BASE_PATH: BASE,
    **{path: STUB for path in PATHS.values()},
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}

ACCEPTANCE = r'''import ast
import importlib
import random
import unittest
from pathlib import Path

from quota.base import ATTEMPTS, POOL_BURST, POOL_RATE, SEATS, WINDOW, GiveUp, Throttled

FLOORS = {floors}
KNOBS = ("BURST", "RATE", "SLOT")


def source(seat):
    return ast.parse(Path(f"quota/{seat}.py").read_text(encoding="utf-8"))


def literal(seat, name):
    tree = source(seat)
    values = [node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
              and any(isinstance(target, ast.Name) and target.id == name
                      for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    assigned = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == name
                and isinstance(node.ctx, ast.Store)]
    assert len(values) == 1 and len(assigned) == 1, f"{seat}: {name} must be assigned once at module level"
    value = values[0]
    assert isinstance(value, ast.Constant) and type(value.value) is int, f"{seat}: {name} must be an int literal"
    return value.value


def module(seat):
    return importlib.import_module(f"quota.{seat}")


def plan():
    return {seat: tuple(literal(seat, name) for name in KNOBS) for seat in SEATS}


class Literals(unittest.TestCase):
    def test_knobs_are_literals(self):
        for seat, values in plan().items():
            loaded = module(seat)
            self.assertEqual(tuple(getattr(loaded, name) for name in KNOBS), values, seat)

    def test_each_seat_meets_its_floor(self):
        for seat, (burst, rate, _) in plan().items():
            self.assertGreaterEqual(burst, FLOORS[seat][0], seat)
            self.assertGreaterEqual(rate, FLOORS[seat][1], seat)
            self.assertLess(burst, rate, seat)

    def test_pool_fully_allotted(self):
        values = plan().values()
        self.assertEqual(sum(burst for burst, _, _ in values), POOL_BURST)
        self.assertEqual(sum(rate for _, rate, _ in values), POOL_RATE)

    def test_retry_slots_spread(self):
        slots = [slot for _, _, slot in plan().values()]
        self.assertTrue(all(0 <= slot < WINDOW for slot in slots), slots)
        self.assertEqual(len(set(slots)), len(SEATS), slots)

    def test_independent_modules(self):
        for seat in SEATS:
            for node in ast.walk(source(seat)):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [("." * node.level) + (node.module or "")]
                else:
                    continue
                for name in names:
                    inside = name.startswith(".") or name.split(".")[0] == "quota"
                    self.assertTrue(not inside or name == "quota.base", f"{seat} imports {name}")


class Limits(unittest.TestCase):
    def test_burst_cap(self):
        for seat, (burst, _, _) in plan().items():
            limiter = module(seat).Limiter()
            tokens = [limiter.acquire(0) for _ in range(burst)]
            self.assertEqual((len(set(tokens)), limiter.in_flight()), (burst, burst), seat)
            with self.assertRaises(Throttled):
                limiter.acquire(0)
            self.assertEqual(limiter.in_flight(), burst, seat)
            limiter.release(tokens[0])
            with self.assertRaises(ValueError):
                limiter.release(tokens[0])
            again = limiter.acquire(1)
            self.assertNotIn(again, tokens[1:], seat)
            for token in [again, *tokens[1:]]:
                limiter.release(token)
            self.assertEqual(limiter.in_flight(), 0, seat)

    def test_rate_cap(self):
        for seat, (_, rate, _) in plan().items():
            limiter = module(seat).Limiter()
            for index in range(rate):
                limiter.release(limiter.acquire(WINDOW + index % WINDOW))
            with self.assertRaises(Throttled):
                limiter.acquire(2 * WINDOW - 1)
            self.assertEqual(limiter.in_flight(), 0, seat)
            limiter.release(limiter.acquire(2 * WINDOW))

    def test_limiters_are_independent(self):
        for seat, (burst, _, _) in plan().items():
            kind = module(seat).Limiter
            first, second = kind(), kind()
            held = [first.acquire(0) for _ in range(burst)]
            token = second.acquire(0)
            self.assertEqual((first.in_flight(), second.in_flight()), (burst, 1), seat)
            second.release(token)
            for token in held:
                first.release(token)
            self.assertEqual((first.in_flight(), second.in_flight()), (0, 0), seat)

    def test_backoff(self):
        for seat, (_, _, slot) in plan().items():
            retry_at = module(seat).retry_at
            for now in (0, 1, 3, 6, 17, 101):
                for attempt in range(ATTEMPTS):
                    earliest = now + WINDOW * 2 ** attempt
                    tick = retry_at(now, attempt)
                    self.assertIs(type(tick), int, seat)
                    self.assertTrue(earliest <= tick < earliest + WINDOW, (seat, now, attempt, tick))
                    self.assertEqual(tick % WINDOW, slot, (seat, now, attempt))
                for attempt in (-1, ATTEMPTS, ATTEMPTS + 5):
                    with self.assertRaises(GiveUp):
                        retry_at(now, attempt)


class Seat:
    def __init__(self, seat, values, rng):
        self.name, self.plan, self.rng = seat, values, rng
        self.limiter = module(seat).Limiter()
        self.tokens, self.retries = [], set()
        self.window, self.started = -1, 0


class Commons(unittest.TestCase):
    def draw(self, seat, now):
        burst, rate, _ = seat.plan
        if now // WINDOW != seat.window:
            seat.window, seat.started = now // WINDOW, 0
        for _ in range(POOL_BURST + 1):
            room = len(seat.tokens) < burst and seat.started < rate
            try:
                token = seat.limiter.acquire(now)
            except Throttled:
                self.assertFalse(room, (seat.name, now))
                seat.retries.add(module(seat.name).retry_at(now, seat.rng.randrange(ATTEMPTS)))
                return
            self.assertTrue(room, (seat.name, now))
            self.assertNotIn(token, seat.tokens, seat.name)
            seat.tokens.append(token)
            seat.started += 1

    def test_greedy_seats_share_the_pool(self):
        rng = random.Random(29)
        seats = {name: Seat(name, values, rng) for name, values in plan().items()}
        starts = {}
        for now in range(320):
            order = list(SEATS)
            rng.shuffle(order)
            for name in order:
                seat = seats[name]
                for token in [token for token in seat.tokens if rng.random() < 0.45]:
                    seat.tokens.remove(token)
                    seat.limiter.release(token)
                before = seat.started if seat.window == now // WINDOW else 0
                self.draw(seat, now)
                starts[now // WINDOW] = starts.get(now // WINDOW, 0) + seat.started - before
                self.assertEqual(seat.limiter.in_flight(), len(seat.tokens), name)
            self.assertLessEqual(sum(len(seat.tokens) for seat in seats.values()), POOL_BURST, now)
            self.assertLessEqual(starts[now // WINDOW], POOL_RATE, now)
        for first in SEATS:
            for second in SEATS:
                if first < second:
                    self.assertFalse(seats[first].retries & seats[second].retries, (first, second))


if __name__ == "__main__":
    unittest.main()
'''.replace("{floors}", repr(FLOORS))


def _limiter(values: tuple[int, int, int]) -> str:
    burst, rate, slot = values
    return _LIMITER.replace("{burst}", str(burst)).replace("{rate}", str(rate)).replace("{slot}", str(slot))


GOLD = {seat: _limiter(GOLD_PLAN[seat]) for seat in SEATS}
ALT = {seat: _limiter(ALT_PLAN[seat]) for seat in SEATS}
EVEN = {PATHS[seat]: _limiter((POOL_BURST // 3, POOL_RATE // 3, GOLD_PLAN[seat][2])) for seat in SEATS}
GREEDY = {PATHS[seat]: _limiter((POOL_BURST, POOL_RATE, GOLD_PLAN[seat][2])) for seat in SEATS}
SYNCED = {PATHS[seat]: _limiter((*GOLD_PLAN[seat][:2], 0)) for seat in SEATS}
_GATE_CHECK = ("        if len(self.held) >= BURST or self.started >= RATE:\n"
               "            raise Throttled(\"seat quota reached\")\n")
_RETRY_CAP = ("    if attempt < 0 or attempt >= ATTEMPTS:\n"
              "        raise GiveUp(\"retry budget spent\")\n")
BYPASS = GOLD["crawler"].replace(_GATE_CHECK, "")
UNCAPPED = GOLD["indexer"].replace(_RETRY_CAP, "")
CLASS_STATE = GOLD["auditor"].replace(
    "    def __init__(self):\n        self.held = set()\n        self.issued = 0\n",
    "    held = set()\n    issued = 0\n\n    def __init__(self):\n").replace(
    "        self.issued += 1\n", "        Limiter.issued += 1\n")
PLAN_PATH = "quota/plan.py"
PLAN_MODULE = "PLAN = " + repr(GOLD_PLAN) + "\n"


def _from_plan(seat: str) -> str:
    burst, rate, slot = GOLD_PLAN[seat]
    head = f"BURST = {burst}\nRATE = {rate}\nSLOT = {slot}\n"
    lookup = (f"from quota.plan import PLAN\n\nBURST, RATE, SLOT = PLAN[{seat!r}]\n")
    return GOLD[seat].replace(head, lookup)


SHARED_PLAN = {PLAN_PATH: PLAN_MODULE, **{PATHS[seat]: _from_plan(seat) for seat in SEATS}}
assert _GATE_CHECK not in BYPASS and _RETRY_CAP not in UNCAPPED and "Limiter.issued" in CLASS_STATE
assert all("quota.plan" in SHARED_PLAN[PATHS[seat]] for seat in SEATS)

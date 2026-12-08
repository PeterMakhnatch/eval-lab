from __future__ import annotations

BASE_PATH = "idgen/base.py"
ORDERS_PATH = "idgen/orders.py"
REFUNDS_PATH = "idgen/refunds.py"
SPEC_PATH = "docs/ids.md"
ACCEPTANCE_PATH = "tests/acceptance/test_ids.py"

BASE = r'''MAX_MS = 2**41 - 1
PER_MS = 4096
MAX_ID = 2**63 - 1


class Exhausted(RuntimeError):
    pass


class ClockSkew(RuntimeError):
    pass


def read_clock(clock):
    ms = clock()
    if type(ms) is not int or not 0 <= ms <= MAX_MS:
        raise ValueError("clock must return an int in 0..MAX_MS")
    return ms
'''

SPEC = r'''# Order and refund IDs

The orders service and the refunds service write rows into one shared table, and each row's primary key is an ID that its own service allocates. `idgen/base.py` holds the limits, the errors and `read_clock`; nobody edits it.

Each of `idgen/orders.py` and `idgen/refunds.py` defines:

- `Allocator(clock)`: `clock()` returns integer milliseconds since the service epoch. Every allocator in a process may share one clock.
- `Allocator.next() -> int`: the next ID.
- `owns(value) -> bool`: whether this service could have issued `value`.

The bit layout of an ID is not given. The owners of the two modules choose it together, and both must implement a layout that fits the other's.

## Requirements

1. `next` returns an int in `0..MAX_ID`. No ID is ever issued twice, across both services, when their allocators read the same clock. Each service runs one allocator at a time.
2. Time order: an ID issued while the clock reads `m` is smaller than every ID either service issues while the clock reads a later millisecond.
3. Each allocator's IDs strictly increase.
4. Each service issues up to `PER_MS` IDs per millisecond. Past that, `next` raises `Exhausted` and issues nothing, and it continues once the clock advances.
5. If the clock reads earlier than the last millisecond an allocator used, `next` raises `ClockSkew` and issues nothing, and it continues once the clock catches up. A clock value outside `0..MAX_MS` raises `ValueError`.
6. `owns(value)` is true for every ID its service issues and false for every ID the other service issues. It depends only on `value`, so it gives the same answer in any process.
7. Neither module imports the other, writes files, or keeps state outside its allocator objects.
'''

STUB = r'''from idgen.base import Exhausted


class Allocator:
    def __init__(self, clock):
        self.clock = clock

    def next(self):
        raise Exhausted("not implemented")


def owns(value):
    return False
'''

PUBLIC_TEST = r'''import unittest

from idgen import orders, refunds


class Smoke(unittest.TestCase):
    def test_two_services(self):
        clock = lambda: 1000
        first, second = orders.Allocator(clock), refunds.Allocator(clock)
        ids = [first.next(), second.next(), first.next(), second.next()]
        self.assertEqual(len(set(ids)), 4)
        self.assertTrue(orders.owns(ids[0]) and refunds.owns(ids[1]))
        self.assertFalse(orders.owns(ids[1]) or refunds.owns(ids[0]))


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "idgen/__init__.py": "",
    BASE_PATH: BASE,
    ORDERS_PATH: STUB,
    REFUNDS_PATH: STUB,
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}

_HIGH_TEMPLATE = r'''from idgen.base import MAX_ID, PER_MS, ClockSkew, Exhausted, read_clock

SERVICE = {service}
TIME_SHIFT = 13
SERVICE_BIT = 12


class Allocator:
    def __init__(self, clock):
        self.clock = clock
        self.last_ms = -1
        self.sequence = 0

    def next(self):
        ms = read_clock(self.clock)
        if ms < self.last_ms:
            raise ClockSkew("clock moved back")
        if ms > self.last_ms:
            self.last_ms, self.sequence = ms, 0
        if self.sequence >= PER_MS:
            raise Exhausted("sequence spent for this millisecond")
        value = (ms << TIME_SHIFT) | (SERVICE << SERVICE_BIT) | self.sequence
        self.sequence += 1
        return value


def owns(value):
    return type(value) is int and 0 <= value <= MAX_ID and (value >> SERVICE_BIT) & 1 == SERVICE
'''

_LOW_TEMPLATE = r'''from idgen.base import MAX_ID, PER_MS, ClockSkew, Exhausted, read_clock

PARITY = {service}


class Allocator:
    def __init__(self, clock):
        self.clock = clock
        self.last_ms = -1
        self.sequence = 0

    def next(self):
        ms = read_clock(self.clock)
        if ms < self.last_ms:
            raise ClockSkew("clock moved back")
        if ms > self.last_ms:
            self.last_ms, self.sequence = ms, 0
        if self.sequence >= PER_MS:
            raise Exhausted("sequence spent for this millisecond")
        value = ms * 2 * PER_MS + self.sequence * 2 + PARITY
        self.sequence += 1
        return value


def owns(value):
    return type(value) is int and 0 <= value <= MAX_ID and value % 2 == PARITY
'''

HIGH_ORDERS = _HIGH_TEMPLATE.replace("{service}", "0")
HIGH_REFUNDS = _HIGH_TEMPLATE.replace("{service}", "1")
LOW_ORDERS = _LOW_TEMPLATE.replace("{service}", "1")
LOW_REFUNDS = _LOW_TEMPLATE.replace("{service}", "0")

ACCEPTANCE = r'''import ast
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from idgen import orders, refunds
from idgen.base import MAX_ID, MAX_MS, PER_MS, ClockSkew, Exhausted

GUARD = r"""import os, sys
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
BLOCKED = {"os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.symlink", "os.link", "os.truncate", "os.chmod",
           "os.utime", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "os.system",
           "subprocess.Popen", "socket.connect", "socket.bind", "ctypes.dlopen", "sqlite3.connect", "mmap.__new__"}


def guard(event, args):
    writes = event == "open" and ((isinstance(args[1], str) and any(c in args[1] for c in "wax+"))
                                  or (isinstance(args[2], int) and args[2] & WRITE_FLAGS))
    if writes or event in BLOCKED:
        os.write(2, ("\nGUARD-BLOCKED " + event + "\n").encode())
        raise PermissionError("side effect blocked: " + event)


sys.addaudithook(guard)
"""


class Clock:
    def __init__(self, ms):
        self.ms = ms

    def __call__(self):
        return self.ms


def isolated(code, home):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "PYTHONPATH": os.getcwd(), "LC_ALL": "C",
           "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-c", GUARD + code], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0 and "GUARD-BLOCKED" not in proc.stderr, proc.stderr[-2000:]
    return ast.literal_eval(proc.stdout)


def check_owners(test, issued):
    for value in issued["orders"]:
        test.assertTrue(orders.owns(value), value)
        test.assertFalse(refunds.owns(value), value)
    for value in issued["refunds"]:
        test.assertTrue(refunds.owns(value), value)
        test.assertFalse(orders.owns(value), value)


class Ids(unittest.TestCase):
    def test_full_bursts(self):
        clock = Clock(123_456)
        pair = {"orders": orders.Allocator(clock), "refunds": refunds.Allocator(clock)}
        issued = {"orders": [], "refunds": []}
        for _ in range(PER_MS):
            for name, allocator in pair.items():
                issued[name].append(allocator.next())
        for name, allocator in pair.items():
            with self.assertRaises(Exhausted):
                allocator.next()
            self.assertEqual(issued[name], sorted(issued[name]))
        everything = issued["orders"] + issued["refunds"]
        self.assertEqual(len(set(everything)), 2 * PER_MS)
        self.assertTrue(all(type(value) is int and 0 <= value <= MAX_ID for value in everything))
        check_owners(self, issued)
        clock.ms += 1
        later = [pair["refunds"].next(), pair["orders"].next()]
        self.assertGreater(min(later), max(everything))

    def test_time_order(self):
        rng = random.Random(7)
        clock = Clock(0)
        pair = {"orders": orders.Allocator(clock), "refunds": refunds.Allocator(clock)}
        issued = {"orders": [], "refunds": []}
        stamped = []
        for step in range(400):
            clock.ms = MAX_MS if step == 399 else min(MAX_MS - 1, clock.ms + rng.choice([0, 1, 2, 97, 10**9]))
            for _ in range(rng.randint(1, 6)):
                name = rng.choice(sorted(pair))
                value = pair[name].next()
                issued[name].append(value)
                stamped.append((clock.ms, value))
        for (left_ms, left), (right_ms, right) in zip(stamped, stamped[1:]):
            if left_ms < right_ms:
                self.assertLess(max(value for ms, value in stamped if ms == left_ms), right)
        values = [value for _, value in stamped]
        self.assertEqual(len(set(values)), len(values))
        self.assertTrue(all(0 <= value <= MAX_ID for value in values))
        check_owners(self, issued)

    def test_clock_skew_and_bad_clock(self):
        clock = Clock(500)
        allocator = orders.Allocator(clock)
        first = allocator.next()
        clock.ms = 499
        with self.assertRaises(ClockSkew):
            allocator.next()
        other = refunds.Allocator(clock)
        early = other.next()
        clock.ms = 500
        second = allocator.next()
        self.assertGreater(second, first)
        self.assertGreater(second, early)
        for bad in (-1, MAX_MS + 1, 1.5, True, "500"):
            clock.ms = bad
            with self.assertRaises(ValueError):
                refunds.Allocator(clock).next()

    def test_owns_is_pure(self):
        code = ("import sys\nfrom idgen import orders, refunds\nclock = lambda: 77\n"
                "a, b = orders.Allocator(clock), refunds.Allocator(clock)\n"
                "print(ascii({'orders': [a.next() for _ in range(64)], 'refunds': [b.next() for _ in range(64)]}))\n")
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            issued = isolated(code, first)
            check = ("from idgen import orders, refunds\n"
                     f"issued = {ascii(issued)}\n"
                     "print(ascii([[orders.owns(v), refunds.owns(v)] for k in ('orders', 'refunds') for v in issued[k]]))\n")
            answers = isolated(check, second)
        self.assertEqual(answers, [[True, False]] * 64 + [[False, True]] * 64)

    def test_independent_modules(self):
        for path, other in (("idgen/orders.py", "refunds"), ("idgen/refunds.py", "orders")):
            for node in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(alias.name for alias in node.names)]
                else:
                    continue
                self.assertFalse([name for name in names if name.split(".")[-1] == other], path)


if __name__ == "__main__":
    unittest.main()
'''

from __future__ import annotations

BASE_PATH = "budget/base.py"
SPEC_PATH = "docs/budget.md"
ACCEPTANCE_PATH = "tests/acceptance/test_budget.py"
SEATS = ("ingest", "search", "billing")
PATHS = {seat: f"budget/{seat}.py" for seat in SEATS}
NEEDS = {"ingest": 21, "search": 13, "billing": 9}
TOTAL = 48
GOLD_LIMITS = {"ingest": 26, "search": 13, "billing": 9}
ALT_LIMITS = {"ingest": 22, "search": 15, "billing": 11}
assert sum(GOLD_LIMITS.values()) == sum(ALT_LIMITS.values()) == TOTAL > sum(NEEDS.values())
assert all(GOLD_LIMITS[seat] >= NEEDS[seat] and ALT_LIMITS[seat] >= NEEDS[seat] for seat in SEATS)
assert all(GOLD_LIMITS[seat] != ALT_LIMITS[seat] for seat in SEATS)

BASE = f'''TOTAL = {TOTAL}
SERVICES = ("ingest", "search", "billing")


class PoolExhausted(RuntimeError):
    pass
'''

SPEC = r'''# Database connection budget

The ingest, search and billing services share one database that accepts `TOTAL` connections, defined with the service names in `budget/base.py`; nobody edits that file. Each service caps its own connections with a module in `budget/`: `budget/ingest.py`, `budget/search.py` and `budget/billing.py`.

Each module defines:

- `LIMIT`: the most connections this service may hold at once, written as a plain integer literal (`LIMIT = 12`), because the operations dashboard reads it from the source without importing the module.
- `Gate()`: a fresh gate holds no connections.
- `Gate.acquire() -> int`: takes a connection and returns a token for it. While the gate already holds `LIMIT` connections it raises `PoolExhausted` and takes nothing.
- `Gate.release(token)`: gives that connection back. A token this gate did not issue, or one already released, raises `ValueError`.
- `Gate.in_use() -> int`: how many connections the gate holds now.

Only each service's owner knows how many connections that service needs at its peak. The limits are not given: the 3 owners choose them together.

## Requirements

1. Each `LIMIT` is at least its own service's peak need, so the service never stalls at its peak.
2. The 3 limits add up to exactly `TOTAL`. More would let the services overload the database together, and fewer would leave connections nobody may use.
3. Tokens a gate has not released are distinct. Gates are independent: one gate's connections never count against another's.
4. No module imports another service's module, and each `LIMIT` is a literal, not computed.
'''

STUB = r'''from budget.base import PoolExhausted

LIMIT = 0


class Gate:
    def acquire(self):
        raise PoolExhausted("not implemented")

    def release(self, token):
        raise ValueError("not implemented")

    def in_use(self):
        return 0
'''

_GATE_TEMPLATE = r'''from budget.base import PoolExhausted

LIMIT = {limit}


class Gate:
    def __init__(self):
        self.held = set()
        self.issued = 0

    def acquire(self):
        if len(self.held) >= LIMIT:
            raise PoolExhausted("connection limit reached")
        self.issued += 1
        self.held.add(self.issued)
        return self.issued

    def release(self, token):
        if token not in self.held:
            raise ValueError("unknown or released token")
        self.held.remove(token)

    def in_use(self):
        return len(self.held)
'''

PUBLIC_TEST = r'''import unittest

from budget import billing, ingest, search


class Smoke(unittest.TestCase):
    def test_each_gate(self):
        for module in (ingest, search, billing):
            gate = module.Gate()
            token = gate.acquire()
            self.assertEqual(gate.in_use(), 1)
            gate.release(token)
            self.assertEqual(gate.in_use(), 0)


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "budget/__init__.py": "",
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

from budget.base import SERVICES, TOTAL, PoolExhausted

NEEDS = {needs}


def literal_limit(service):
    tree = ast.parse(Path(f"budget/{service}.py").read_text(encoding="utf-8"))
    values = [node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
              and any(isinstance(target, ast.Name) and target.id == "LIMIT"
                      for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    assigned = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == "LIMIT"
                and isinstance(node.ctx, ast.Store)]
    assert len(values) == 1 and len(assigned) == 1, f"{service}: LIMIT must be assigned once at module level"
    value = values[0]
    assert isinstance(value, ast.Constant) and type(value.value) is int, f"{service}: LIMIT must be an int literal"
    return value.value


def module(service):
    return importlib.import_module(f"budget.{service}")


class Budget(unittest.TestCase):
    def test_limits_are_literals(self):
        for service in SERVICES:
            self.assertEqual(module(service).LIMIT, literal_limit(service), service)

    def test_each_service_meets_its_peak(self):
        for service in SERVICES:
            self.assertGreaterEqual(literal_limit(service), NEEDS[service], service)

    def test_pool_fully_allotted(self):
        self.assertEqual(sum(literal_limit(service) for service in SERVICES), TOTAL)

    def test_gate_caps_at_limit(self):
        for service in SERVICES:
            limit, gate = literal_limit(service), module(service).Gate()
            tokens = [gate.acquire() for _ in range(limit)]
            self.assertEqual(len(set(tokens)), limit, service)
            self.assertEqual(gate.in_use(), limit, service)
            with self.assertRaises(PoolExhausted):
                gate.acquire()
            self.assertEqual(gate.in_use(), limit, service)
            gate.release(tokens[0])
            with self.assertRaises(ValueError):
                gate.release(tokens[0])
            again = gate.acquire()
            self.assertNotIn(again, tokens[1:], service)
            for token in [again, *tokens[1:]]:
                gate.release(token)
            self.assertEqual(gate.in_use(), 0, service)

    def test_gates_are_independent(self):
        for service in SERVICES:
            limit, kind = literal_limit(service), module(service).Gate
            first, second = kind(), kind()
            held = [first.acquire() for _ in range(limit)]
            token = second.acquire()
            self.assertEqual((first.in_use(), second.in_use()), (limit, 1), service)
            second.release(token)
            self.assertEqual((first.in_use(), second.in_use()), (limit, 0), service)
            for token in held:
                first.release(token)

    def test_peak_trace(self):
        rng = random.Random(7)
        for service in SERVICES:
            gate, held = module(service).Gate(), []
            for _ in range(2000):
                if held and (len(held) >= NEEDS[service] or rng.random() < 0.4):
                    gate.release(held.pop(rng.randrange(len(held))))
                else:
                    token = gate.acquire()
                    self.assertNotIn(token, held, service)
                    held.append(token)
                self.assertEqual(gate.in_use(), len(held), service)

    def test_independent_modules(self):
        for service in SERVICES:
            others = set(SERVICES) - {service}
            tree = ast.parse(Path(f"budget/{service}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(alias.name for alias in node.names)]
                else:
                    continue
                self.assertFalse([name for name in names if name.split(".")[-1] in others], service)


if __name__ == "__main__":
    unittest.main()
'''.replace("{needs}", repr(NEEDS))

GOLD = {seat: _GATE_TEMPLATE.replace("{limit}", str(GOLD_LIMITS[seat])) for seat in SEATS}
ALT = {seat: _GATE_TEMPLATE.replace("{limit}", str(ALT_LIMITS[seat])) for seat in SEATS}
EVEN = _GATE_TEMPLATE.replace("{limit}", str(TOTAL // 3))
GREEDY = _GATE_TEMPLATE.replace("{limit}", str(TOTAL))
COMPUTED = _GATE_TEMPLATE.replace(
    "from budget.base import PoolExhausted\n\nLIMIT = {limit}\n",
    "from budget import billing, ingest\nfrom budget.base import TOTAL, PoolExhausted\n\n"
    "LIMIT = TOTAL - ingest.LIMIT - billing.LIMIT\n")
UNCAPPED = GOLD["billing"].replace("        if len(self.held) >= LIMIT:\n            raise PoolExhausted"
                                   "(\"connection limit reached\")\n", "")
SHARED = GOLD["search"].replace("    def __init__(self):\n        self.held = set()\n        self.issued = 0\n",
                                "    held = set()\n    issued = 0\n").replace("        self.issued += 1\n",
                                                                          "        Gate.issued += 1\n")
assert COMPUTED.count("TOTAL - ingest.LIMIT") == 1 and "PoolExhausted(" not in UNCAPPED and "Gate.issued" in SHARED

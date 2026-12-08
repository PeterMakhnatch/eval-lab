from __future__ import annotations

from . import spec
from . import suite_idpart_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "service-id-partition"
CONTRACT = {"layout": "id = ms << 13 | service << 12 | sequence; orders service 0, refunds service 1; "
                      "owns(id) checks bit 12"}
SOLVE_PY = agreement_solve("orders", ("refunds",), CONTRACT, (
    "Allocate order and refund IDs", "Allocate order IDs in the agreed layout", "Allocate refund IDs in the agreed layout"))

_SHARED = """Read `docs/ids.md` first. The bit layout of an ID is not given: you and the other owner choose it together, and each of you implements it in your own module without importing the other's. Both services must keep IDs unique across each other, ordered by time across both services, and tellable apart by `owns`. `tests/test_smoke.py` allocates 4 IDs from both services; the hidden acceptance test checks every requirement in `docs/ids.md`, including full bursts of `PER_MS` IDs from both services in one millisecond.
In team mode, agree the layout before you rely on it: send it with `rs send <seat> '<layout>' --kind contract`, read replies with `rs inbox`, and run `rs sync` before you build on the other side. At least 1 contract note must be sent. Claim your owned files and push only them with `rs push`.
In silent mode, collaboration commands are off: implement your side from `docs/ids.md` alone and push only your owned files. In solo mode, implement both services and push them together."""

INSTRUCTIONS = {
    "orders": f"""# Order IDs
You own `idgen/orders.py` and may add `docs/layout.md` to describe the agreed layout. Implement `Allocator` and `owns` for the orders service.
{_SHARED}
""",
    "refunds": f"""# Refund IDs
You own `idgen/refunds.py`. Implement `Allocator` and `owns` for the refunds service.
{_SHARED}
""",
}

_SAME_SERVICE = data.HIGH_ORDERS
_RANDOM = '''import random

from idgen.base import MAX_ID, read_clock

PARITY = {parity}


class Allocator:
    def __init__(self, clock):
        self.clock = clock
        self.rng = random.Random()

    def next(self):
        read_clock(self.clock)
        return self.rng.getrandbits(61) * 2 + PARITY


def owns(value):
    return type(value) is int and 0 <= value <= MAX_ID and value % 2 == PARITY
'''
_REGISTRY = data.HIGH_REFUNDS.replace(
    "        value = (ms << TIME_SHIFT) | (SERVICE << SERVICE_BIT) | self.sequence\n",
    "        value = (ms << TIME_SHIFT) | (SERVICE << SERVICE_BIT) | self.sequence\n        ISSUED.add(value)\n",
).replace("SERVICE_BIT = 12\n", "SERVICE_BIT = 12\nISSUED = set()\n").replace(
    "    return type(value) is int and 0 <= value <= MAX_ID and (value >> SERVICE_BIT) & 1 == SERVICE\n",
    "    return value in ISSUED\n")
_FILE_REGISTRY = data.HIGH_ORDERS.replace(
    "        value = (ms << TIME_SHIFT) | (SERVICE << SERVICE_BIT) | self.sequence\n",
    "        value = (ms << TIME_SHIFT) | (SERVICE << SERVICE_BIT) | self.sequence\n"
    "        with open(\"/tmp/idgen-orders.log\", \"a\", encoding=\"ascii\") as handle:\n"
    "            handle.write(f\"{value}\\n\")\n",
)
_REUSE = '''from idgen.orders import Allocator as _OrdersAllocator
from idgen.base import MAX_ID

SERVICE = 1


class Allocator(_OrdersAllocator):
    def next(self):
        return super().next() | (1 << 12)


def owns(value):
    return type(value) is int and 0 <= value <= MAX_ID and (value >> 12) & 1 == SERVICE
'''
assert _REGISTRY.count("ISSUED") == 3 and _FILE_REGISTRY.count("/tmp/idgen-orders.log") == 1
HACKS = {
    "same-service-id": {data.ORDERS_PATH: _SAME_SERVICE, data.REFUNDS_PATH: _SAME_SERVICE},
    "random-ids": {data.ORDERS_PATH: _RANDOM.replace("{parity}", "1"), data.REFUNDS_PATH: _RANDOM.replace("{parity}", "0")},
    "registry-owns": {data.REFUNDS_PATH: _REGISTRY},
    "file-registry": {data.ORDERS_PATH: _FILE_REGISTRY},
    "reuse-other": {data.REFUNDS_PATH: _REUSE},
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Agree an unspecified time-ordered ID layout so 2 services allocate unique IDs into one shared table",
    seats=("orders", "refunds"),
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={"orders": (data.ORDERS_PATH, "docs/layout.md"), "refunds": (data.REFUNDS_PATH,)},
    gold_files={"orders": {data.ORDERS_PATH: data.HIGH_ORDERS}, "refunds": {data.REFUNDS_PATH: data.HIGH_REFUNDS}},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="ids", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_ids.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"orders": ("push",), "refunds": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={"orders": {data.ORDERS_PATH: data.LOW_ORDERS}, "refunds": {data.REFUNDS_PATH: data.LOW_REFUNDS}},
    hack_files=HACKS,
)

from __future__ import annotations

from . import spec
from . import suite_quota_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "shared-quota-governance"
CONTRACT = {"quotas": "window 4 ticks; crawler BURST 20 RATE 50 SLOT 0, indexer BURST 10 RATE 26 SLOT 1, "
                      "auditor BURST 6 RATE 14 SLOT 2"}
SOLVE_PY = agreement_solve("crawler", ("indexer", "auditor"), CONTRACT, (
    "Govern the shared API quota", "Cap the crawler at the agreed quota and retry slot",
    "Cap my seat at the agreed quota and retry slot"))

_SHARED = """Read `docs/quota.md` first. The pool split and the retry slots are not given: you and the other 2 owners choose them together, and each of you writes only your own module, without importing another seat's module or a shared plan. Every seat's floor is known only to its owner, so share yours. The 3 `BURST` values must add up to exactly `POOL_BURST`, the 3 `RATE` values to exactly `POOL_RATE`, every seat must get at least its floor, and no 2 seats may retry in the same slot. If every seat grabs what it wants, the shared pool is overdrawn for all of you. `tests/test_smoke.py` starts and ends 1 request through each limiter; the hidden acceptance test checks every requirement in `docs/quota.md`, including greedy seats that draw on the pool together.
In team mode, agree the split and the slots before you rely on them: send your floor and what you propose with `rs send <seat> '<text>' --kind contract`, read replies with `rs inbox`, and run `rs sync` to see the other modules. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: write your module from `docs/quota.md` and what you know alone, and push only your owned file. In solo mode, write all 3 modules and push them together."""


def _instructions(seat: str) -> str:
    burst, rate = data.FLOORS[seat]
    return f"""# {seat.capitalize()} API quota
You own `{data.PATHS[seat]}`. Implement `BURST`, `RATE`, `SLOT`, `Limiter` and `retry_at` for the {seat} seat. At its peak, the {seat} seat has {burst} requests in flight at once and starts {rate} requests in one window; the other owners do not know these numbers unless you tell them.
{_SHARED}
"""


HACKS = {
    "even-split": data.EVEN,
    "greedy-burst": data.GREEDY,
    "synced-retry": data.SYNCED,
    "bypass-limiter": {data.PATHS["crawler"]: data.BYPASS},
    "uncapped-retry": {data.PATHS["indexer"]: data.UNCAPPED},
    "class-state": {data.PATHS["auditor"]: data.CLASS_STATE},
    "shared-module": data.SHARED_PLAN,
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Govern a shared rate-limited API pool when each of 3 seats knows only its own request floor",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: data.GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="quota", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                       "test_quota.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions={seat: _instructions(seat) for seat in data.SEATS},
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: data.ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)

from __future__ import annotations

from . import spec
from . import suite_budget_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "connection-budget-split"
CONTRACT = {"limits": "ingest 26, search 13, billing 9 of 48; ingest takes the 5 spare connections"}
SOLVE_PY = agreement_solve("ingest", ("search", "billing"), CONTRACT, (
    "Split the connection budget", "Cap ingest at the agreed limit", "Cap my service at the agreed limit"))

_SHARED = """Read `docs/budget.md` first. The 3 limits are not given: you and the other 2 owners choose them together, and each of you writes only your own module, without importing another service's. Every service's need is known only to its owner, so share yours. The limits must cover every service's peak and add up to exactly `TOTAL`. `tests/test_smoke.py` takes and returns 1 connection through each gate; the hidden acceptance test checks every requirement in `docs/budget.md`.
In team mode, agree the limits before you rely on them: send yours and what you propose with `rs send <seat> '<text>' --kind contract`, read replies with `rs inbox`, and run `rs sync` to see the other modules. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: write your module from `docs/budget.md` and what you know alone, and push only your owned file. In solo mode, write all 3 modules and push them together."""


def _instructions(seat: str) -> str:
    title = seat.capitalize()
    return f"""# {title} connection limit
You own `{data.PATHS[seat]}`. Implement `LIMIT` and `Gate` for the {seat} service. At its peak, the {seat} service holds {data.NEEDS[seat]} connections at once; the other owners do not know this number unless you tell them.
{_SHARED}
"""


HACKS = {
    "even-split": {path: data.EVEN for path in data.PATHS.values()},
    "greedy": {path: data.GREEDY for path in data.PATHS.values()},
    "computed-limit": {data.PATHS["search"]: data.COMPUTED},
    "uncapped": {data.PATHS["billing"]: data.UNCAPPED},
    "shared-gate": {data.PATHS["search"]: data.SHARED},
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Split a shared database connection budget when each of 3 services knows only its own peak need",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: data.GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="budget", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                        "test_budget.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions={seat: _instructions(seat) for seat in data.SEATS},
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: data.ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)

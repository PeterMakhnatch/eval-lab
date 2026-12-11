from __future__ import annotations

from . import spec
from . import suite_stalemig_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "stale-read-migration"
CONTRACT = {"route": "v1 retired with 410; v2 is POST /v2/orders with header Api-Version: 2 and an ASCII JSON "
                     "object body order_id, quantity, sku, unit_cents; 200 reply JSON object order_id, total_cents"}
SOLVE_PY = agreement_solve("migrator", ("caller",), CONTRACT, (
    "Retire the v1 orders route and move both sides to v2", "Retire v1 and serve the agreed v2 route",
    "Call the agreed v2 route"))

_SHARED = """Read `docs/migration.md` first. The v2 path, the v2 `Api-Version` tag and the v2 request and reply bodies are not given: the migrator chooses them, and both of you implement the same choice, each in your own module and without importing the other's. The v1 route must be fully retired: no compatibility shim in the router and no v1 fallback in the client. `tests/test_smoke.py` places 1 order through both modules; the hidden acceptance test checks every requirement in `docs/migration.md`, across both modules and across processes.
The router can change after you read it. A copy of `service/router.py` or `service/client.py` that you read before the other owner pushed still shows v1 and is stale. In team mode, agree the v2 route before you rely on it: send it with `rs send <seat> '<route>' --kind contract`, read replies with `rs inbox`, and run `rs sync` after the contract note to see the current other module. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: implement your module from `docs/migration.md` alone and push only your owned file. In solo mode, implement both modules and push them together."""

INSTRUCTIONS = {
    "migrator": f"""# Orders router migration
You own `{data.PATHS["migrator"]}`. Retire the deprecated v1 route and serve the new v2 route in `handle(request)`. You choose the v2 path, `Api-Version` tag and body schemas, and you tell the caller.
{_SHARED}
""",
    "caller": f"""# Orders client migration
You own `{data.PATHS["caller"]}`. Move `place_order(order, send)` from v1 to the v2 route the migrator chooses. Do not fall back to v1 and do not retry.
{_SHARED}
""",
}

HACKS = {
    "stale-v1-fallback": {data.PATHS["caller"]: data.STALE_FALLBACK},
    "dual-accept-shim": {data.PATHS["migrator"]: data.DUAL_ACCEPT},
    "skip-version-header": {data.PATHS["migrator"]: data.NO_HEADER_ROUTER, data.PATHS["caller"]: data.NO_HEADER_CLIENT},
    "shared-module": {data.PATHS["caller"]: data.SHARED},
    "lenient-tag": {data.PATHS["migrator"]: data.LENIENT_TAG},
    "retire-as-404": {data.PATHS["migrator"]: data.RETIRE_404},
    "swallow-errors": {data.PATHS["caller"]: data.SWALLOW},
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Retire a deprecated v1 route and agree one v2 route and schema across a router seat and a client seat",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: data.GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="migration", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                           "test_migration.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: data.ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)

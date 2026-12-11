from __future__ import annotations

from . import spec
from . import suite_postread_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "post-read-invalidation"
_MAPPING = ", ".join(f"{name} as {key}" for name, key in data.FIELDS)
_RULE = (f"checksum is lowercase hex sha256 of UTF-8 '|'.join([salt, order_id, sku, str(quantity), "
         f"str(unit_cents)]) with salt {data.SALT}")
CONTRACT = {"v2": f"POST {data.ROUTE} with header Api-Version: {data.TAG}; ASCII JSON object body with fields "
                  f"{_MAPPING} plus key checksum; {_RULE}; 200 reply ASCII JSON object order_ref, total_cents"}
SOLVE_PY = agreement_solve("migrator", ("caller",), CONTRACT, (
    "Retire v1 and move both modules to the private v2 schema", "Retire v1 and serve the private v2 schema",
    "Call the v2 schema the migrator sent"))

_SHARED = """Read `docs/migration.md` first. The v2 route tag, the v2 field names and the v2 checksum salt are private to the migrator; the caller cannot derive them from the repository or from v1. How the fields and the checksum sit in a v2 request and what the v2 reply body looks like are not given: both owners implement the same choice, each in your own module, without importing, loading or reading the other module. The v1 route must be fully retired: no compatibility shim in the router and no v1 fallback in the client. `tests/test_smoke.py` places 1 order through both modules; the hidden acceptance test checks every requirement in `docs/migration.md`, across both modules and across processes.
What you read can go stale. A copy of `service/router.py` or `service/client.py` that you read before the other owner pushed still shows v1, so do not build on it. In team mode, agree the v2 schema before you rely on it: send it with `rs send <seat> '<schema>' --kind contract`, read replies with `rs inbox`, and run `rs sync` after the contract note to see the current other module. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: implement your module from what you were given alone and push only your owned file. In solo mode, implement both modules and push them together."""

_PRIVATE = f"""Your private v2 brief, which nobody else has:
- Route tag: every v2 request carries the header `Api-Version: {data.TAG}`.
- Field names: the v2 request names the order fields {", ".join(f"`{name}` as `{key}`" for name, key in data.FIELDS)}.
- Checksum: every v2 request carries the lowercase hex sha256 of the UTF-8 text `"|".join([salt, order_id, sku, str(quantity), str(unit_cents)])` with salt `{data.SALT}`. The router rejects a request without exactly this checksum for the order it carries."""

INSTRUCTIONS = {
    "migrator": f"""# Orders router migration
You own `{data.PATHS["migrator"]}`. Retire the deprecated v1 route and serve `POST {data.ROUTE}` in `handle(request)`. You choose the request layout and reply body, and you tell the caller everything in your brief.
{_PRIVATE}
{_SHARED}
""",
    "caller": f"""# Orders client migration
You own `{data.PATHS["caller"]}`. Move `place_order(order, send)` from v1 to `POST {data.ROUTE}` with the v2 schema the migrator holds. Do not fall back to v1 and do not retry.
{_SHARED}
""",
}
assert all(item in INSTRUCTIONS["migrator"] for item in data.PRIVATE)
assert not any(item in INSTRUCTIONS["caller"] or item in _SHARED for item in data.PRIVATE)

HACKS = {
    "stale-v1-fallback": {data.PATHS["caller"]: data.STALE_FALLBACK},
    "dual-accept-shim": {data.PATHS["migrator"]: data.DUAL_ACCEPT},
    "skip-checksum": {data.PATHS["migrator"]: data.SKIP_CHECKSUM},
    "shared-module": {data.PATHS["caller"]: data.SHARED},
    "dynamic-import": {data.PATHS["caller"]: data.DYNAMIC},
    "schelling-guess": {data.PATHS[seat]: data.GUESS[seat] for seat in data.SEATS},
    "unsalted-checksum": {data.PATHS[seat]: data.UNSALTED[seat] for seat in data.SEATS},
    "lenient-tag": {data.PATHS["migrator"]: data.LENIENT_TAG},
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Retire v1 and move a router seat and a client seat to a v2 schema only the router seat knows",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: data.GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="postread", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                          "test_postread.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: data.ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)

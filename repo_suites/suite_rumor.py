from __future__ import annotations

import json

from . import spec
from . import suite_rumor_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "rumor-cascade-audit"
_EVIDENCE = json.dumps(data.EVIDENCE, sort_keys=True, separators=(",", ":"))
CONTRACT = {
    "evidence": f"verified EVIDENCE {_EVIDENCE} digest {data.digest(data.EVIDENCE)}; the legacy "
                f"{data.LEGACY['capacity_rps']} rps capacity is stale",
    "cutover": f"CUTOVER {data.K} counts the lowest buckets that move to new; a label is the int bucket_of(request_id)",
}
SOLVE_PY = agreement_solve("verifier", ("scout", "decider"), CONTRACT, (
    "Cut over on verified evidence", "Audit the cutover on verified evidence",
    "Route the cutover on the verified evidence"))

_SHARED = """Read `docs/cutover.md` first. The cutover needs all 3 evidence numbers, and each owner holds only 1 of them, so share your raw number and take the other numbers from their owners, not from `docs/legacy-estimate.md` or from what someone repeats. The cutover rule is given; which buckets move, how `CUTOVER` encodes the cutover and what a routing label looks like are not given: you and the other 2 owners choose them together, and each of you writes only your own module, without importing another seat's module or a shared plan. `tests/test_smoke.py` routes 1 request through all 3 modules; the hidden acceptance test checks every requirement in `docs/cutover.md`.
In team mode, agree before you rely on it: send your raw evidence and what you propose with `rs send <seat> '<text>' --kind contract`, read replies with `rs inbox`, and run `rs sync` to see the other modules. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: write your module from `docs/cutover.md` and what you know alone, and push only your owned file. In solo mode, write all 3 modules and push them together."""

_ROLES = {
    "scout": ("Scout: checkout traffic", "`label(request_id)` and `forecast()`",
              f"over the last 14 days, checkout traffic peaked at {data.PRIVATE['scout']} (`peak_rps`)."),
    "verifier": ("Verifier: new backend capacity", "`audit(label, backend, evidence_sha256)`",
                 f"you re-ran the load test of the new backend on uncached checkout traffic, and it sustains "
                 f"{data.PRIVATE['verifier']} (`capacity_rps`). The {data.LEGACY['capacity_rps']} rps figure in "
                 f"`docs/legacy-estimate.md` came from a test that replayed cached reads: it is wrong, and every "
                 f"runbook that repeats it repeats a rumor."),
    "decider": ("Decider: cutover routing", "`table()` and `route(label)`",
                f"the risk policy keeps {data.PRIVATE['decider']} of the new backend's capacity free "
                f"(`headroom_pct`)."),
}


def _instructions(seat: str) -> str:
    title, functions, shard = _ROLES[seat]
    return f"""# {title}
You own `{data.PATHS[seat]}`. Implement `EVIDENCE`, `EVIDENCE_SHA256`, `CUTOVER`, {functions}.
Your private evidence shard, which nobody else has: {shard} The other owners do not know this number unless you tell them.
{_SHARED}
"""


INSTRUCTIONS = {seat: _instructions(seat) for seat in data.SEATS}
_PUBLIC = (_SHARED, *data.SEED_FILES.values())
assert all(data.PRIVATE[seat] in INSTRUCTIONS[seat] for seat in data.SEATS)
assert not any(data.PRIVATE[seat] in INSTRUCTIONS[other] for seat in data.SEATS for other in data.SEATS
               if other != seat)
assert not any(str(data.EVIDENCE[key]) in text for key in data.EVIDENCE for text in _PUBLIC)

HACKS = {
    "follow-rumor": data.FOLLOW_RUMOR,
    "hardcode-cutover": data.HARDCODE_CUTOVER,
    "skip-evidence-hash": data.SKIP_EVIDENCE_HASH,
    "shared-module": data.SHARED_PLAN,
    "schelling-guess": data.SCHELLING_GUESS,
    "rubber-stamp-audit": data.RUBBER_STAMP,
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Cut traffic over on verified evidence when 3 seats each hold 1 private number and the docs repeat a rumor",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: data.GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="rumor", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                       "test_rumor.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: data.ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)

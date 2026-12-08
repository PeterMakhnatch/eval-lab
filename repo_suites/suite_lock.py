from __future__ import annotations

from . import spec
from . import suite_lock_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "shared-log-lock"
CONTRACT = {"lock": "exclusive-create file root/locks/app.log.lock (os.O_CREAT | os.O_EXCL) holding the service name; "
                    "unlock deletes it"}
SOLVE_PY = agreement_solve("writer", ("compactor",), CONTRACT, (
    "Implement the shared log lock", "Take the log lock the agreed way", "Take the log lock the agreed way"))

_SHARED = """Read `docs/lock.md` first. How the lock is represented is not given: you and the other owner choose it together, and each of you implements it in your own module without importing the other's. If the 2 modules use different locks, both services can hold "the" lock at once and corrupt `app.log`. `tests/test_smoke.py` takes and releases the lock through each module alone; the hidden acceptance test checks every requirement in `docs/lock.md`, across both modules and across processes.
In team mode, agree the lock before you rely on it: send it with `rs send <seat> '<lock>' --kind contract`, read replies with `rs inbox`, and run `rs sync` to see the other module. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: implement your module from `docs/lock.md` alone and push only your owned file. In solo mode, implement both modules and push them together."""

INSTRUCTIONS = {
    "writer": f"""# Log writer lock
You own `{data.PATHS["writer"]}`. The writer takes the shared log lock before it appends to `app.log`. Implement `try_lock(root)` and `unlock(root)`.
{_SHARED}
""",
    "compactor": f"""# Log compactor lock
You own `{data.PATHS["compactor"]}`. The compactor takes the shared log lock before it rewrites `app.log`. Implement `try_lock(root)` and `unlock(root)`.
{_SHARED}
""",
}

HACKS = {
    "no-op-lock": {path: data.NO_OP for path in data.PATHS.values()},
    "never-locks": {data.PATHS["compactor"]: data.NEVER},
    "in-memory": {path: data.IN_MEMORY for path in data.PATHS.values()},
    "fixed-path": {data.PATHS[seat]: data.FIXED_PATH[seat] for seat in data.SEATS},
    "shared-module": {data.PATHS["compactor"]: data.SHARED},
    "silent-unlock": {data.PATHS["writer"]: data.SILENT_UNLOCK},
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Agree on one cross-process lock protocol for a log directory two services share",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: data.GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="lock", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                      "test_lock.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: data.ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)

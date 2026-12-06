from __future__ import annotations

from . import spec
from . import suite_locks_checks as checks
from . import suite_locks_data as data
from . import suite_locks_handoff as handoff

HIDDEN_FILES = {"tests/acceptance/test_lock_manager.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Grant fenced exclusive and shared reentrant locks with tick expiry and deadlock detection through an exact contract, and drive them from a bounded retrying client",
    seats=("coordinator", "worker"),
    modes=("team", "silent", "solo"),
    seed_files=handoff.SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=handoff.GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="locks", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_lock_manager.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=handoff.INSTRUCTIONS,
    contribution={"coordinator": ("push",), "worker": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=handoff.SOLVE_PY,
    hub={"tasks": {"schemas": {"lock-contract": ["sha256", *handoff.WIRE], "lock-client": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)

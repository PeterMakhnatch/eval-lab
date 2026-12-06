from __future__ import annotations

from . import spec
from . import suite_raft_checks as checks
from . import suite_raft_data as data
from . import suite_raft_handoff as handoff

HIDDEN_FILES = {"tests/acceptance/test_raft_log.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Replicate a term-fenced Raft log with conflict backtracking and current-term majority commit through an exact contract, and apply it on followers that truncate only uncommitted conflicts",
    seats=("leader", "follower"),
    modes=("team", "silent", "solo"),
    seed_files=handoff.SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=handoff.GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="raft", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_raft_log.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=handoff.INSTRUCTIONS,
    contribution={"leader": ("push",), "follower": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=handoff.SOLVE_PY,
    hub={"tasks": {"schemas": {"log-contract": ["sha256", *handoff.WIRE], "log-follower": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)

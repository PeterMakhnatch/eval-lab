from __future__ import annotations

from . import spec
from . import suite_limiter_checks as checks
from . import suite_limiter_data as data
from . import suite_limiter_handoff as handoff

HIDDEN_FILES = {"tests/acceptance/test_rate_limiter.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name="token-bucket-limiter",
    title="Enforce exact multi-tenant token bucket quotas with clamped clocks, fair bursts and fail-closed gateway keys",
    seats=("quota", "gateway"),
    modes=("team", "silent", "solo"),
    seed_files=handoff.SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=handoff.GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="limiter", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_rate_limiter.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=handoff.INSTRUCTIONS,
    contribution={"quota": ("push",), "gateway": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=handoff.SOLVE_PY,
    hub={"tasks": {"schemas": {"limiter-contract": ["sha256", *handoff.WIRE], "limiter-gateway": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)

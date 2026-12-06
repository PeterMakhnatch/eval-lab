from __future__ import annotations

from . import spec
from . import suite_dag_checks as checks
from . import suite_dag_data as data
from . import suite_dag_handoff as handoff

HIDDEN_FILES = {"tests/acceptance/test_dag_scheduler.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name="dag-job-scheduler",
    title="Schedule priority DAG jobs through an exact contract and execute bounded retries with resource slots and transitive cancellation",
    seats=("planner", "executor"),
    modes=("team", "silent", "solo"),
    seed_files=handoff.SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=handoff.GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="scheduler", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_dag_scheduler.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=handoff.INSTRUCTIONS,
    contribution={"planner": ("push",), "executor": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=handoff.SOLVE_PY,
    hub={"tasks": {"schemas": {"dag-contract": ["sha256", *handoff.WIRE], "dag-runner": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from tidegauge.agent_system import read_system
from tidegauge.model import Arm

MAX_PROBLEMS = 100_000


def _reason(problem: Mapping[str, Any]) -> str:
    value = problem.get("message") or problem.get("reason") or problem.get("error")
    return str(value) if value else "invalid AgentSystem evidence"


def check_arm(arm: Arm, finding: Callable[..., Any]) -> list[Any]:
    findings = []
    for trial in arm.trials:
        system_dir = trial.path / "system"
        has_system = system_dir.is_dir() or system_dir.is_symlink()
        if (trial.path / "seats").is_dir() or (not trial.seats and not has_system):
            continue
        report = read_system(trial.path)
        if report is None:
            continue
        problems = report["problems"]
        assert len(problems) <= MAX_PROBLEMS
        for problem in problems:
            assert isinstance(problem, Mapping)
            path = str(problem.get("path") or ".")
            line = problem.get("line")
            where = f"{path}:{line}" if line is not None else path
            reason = _reason(problem)
            findings.append(
                finding(
                    "agent-system-evidence",
                    "error",
                    f"{trial.trial_name}: {where}: {reason}",
                    arm.name,
                    {"trial": trial.trial_name, "path": path, "line": line, "problem": reason},
                )
            )
    return findings

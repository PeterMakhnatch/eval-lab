from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from tidegauge.agent_system import read_system
from tidegauge.atif import unlisted_seat_logs
from tidegauge.model import Arm, Trial

MAX_PROBLEMS = 100_000


def _reason(problem: Mapping[str, Any]) -> str:
    value = problem.get("message") or problem.get("reason") or problem.get("error")
    return str(value) if value else "invalid AgentSystem evidence"


def _unlisted_logs(trial: Trial, arm: str, finding: Callable[..., Any]) -> list[Any]:
    if not trial.seats:
        return []
    names = unlisted_seat_logs(trial.path, trial.seats)
    detail = {"trial": trial.trial_name, "path": str(trial.path), "reward": trial.reward}
    if names is None:
        return [finding(
            "seat-log-scan-incomplete", "warn",
            f"Could not check all seat logs in {trial.trial_name}. Check directory access, links and size.",
            arm, detail,
        )]
    if not names:
        return []
    listed = ", ".join(ascii(name) for name in names[:8])
    return [finding(
        "unlisted-seat-logs", "warn",
        f"Trial {trial.trial_name} has agent files for seats outside the recorded roster ({listed}). "
        "Check whether the verifier used files from an earlier run.",
        arm, {**detail, "reported_seats": list(trial.seats), "unlisted_seats": list(names)},
    )]


_LABELS = {
    "missing_seats": "Missing results",
    "extra_seats": "Unexpected seats",
    "duplicate_participants": "Duplicate participant names",
    "duplicate_seat_results": "Duplicate seat results",
    "conflicting_participants": "Participant lists disagree",
    "malformed": "Invalid roster entries",
}


def _roster_finding(trial: Trial, arm: str, finding: Callable[..., Any]) -> Any:
    assert trial.roster_issues and trial.roster_issues.keys() <= _LABELS.keys()
    parts = []
    for key, values in trial.roster_issues.items():
        listed = ", ".join(values[:8]) + (", …" if len(values) > 8 else "")
        parts.append(f"{_LABELS[key]} ({listed})")
    return finding(
        "roster-mismatch",
        "warn",
        f"Trial {trial.trial_name} has inconsistent seat evidence. {'. '.join(parts)}. "
        "Treat the full team as unmeasured. The recorded reward is unchanged.",
        arm,
        {
            "trial": trial.trial_name,
            "path": str(trial.path),
            "reward": trial.reward,
            "valid": trial.valid,
            "unmeasured": True,
            **{k: list(v) for k, v in trial.roster_issues.items()},
        },
    )


def check_arm(arm: Arm, finding: Callable[..., Any]) -> list[Any]:
    findings = []
    for trial in arm.trials:
        if trial.roster_issues:
            findings.append(_roster_finding(trial, arm.name, finding))
        system_dir = trial.path / "system"
        has_system = system_dir.is_dir() or system_dir.is_symlink()
        if (trial.path / "seats").is_dir():
            findings.extend(_unlisted_logs(trial, arm.name, finding))
            continue
        if not trial.seats and not has_system:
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

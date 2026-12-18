from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands.audit import build, text
from tidegauge.health import trial_faults, unmeasured
from tidegauge.load import load_arm
from tidegauge.roster import MAX_SEATS
from tidegauge.sim_fixture import AGENT, START, USAGE, write_json

Require = Callable[[str, str, bool, str], None]
Report = Callable[..., dict[str, Any] | None]
_UNSAFE = "../untrusted-name"
_OMIT = object()


@dataclass(frozen=True)
class Case:
    name: str
    participants: Any
    results: Any
    issues: dict[str, list[str]] = field(default_factory=dict)
    sidecar: Any = _OMIT
    reward: float = 1.0


def _cases(rng: Random) -> list[Case]:
    names = [f"seat-{i}" for i in range(rng.randint(2, 5))]
    rng.shuffle(names)
    members = [dict(AGENT, seat=n) for n in names[:-1]] + [{"seat": names[-1], "name": "scripted"}]
    info = {"name": "sim-agent", "version": "1"}
    rows: list[dict[str, Any]] = [{"seat": n, "under_test": True, "agent_info": info, "agent_result": USAGE} for n in names[:-1]]
    rows.append({"seat": names[-1], "under_test": False, "agent_info": {"name": "scripted"}, "agent_result": None})
    first, last = names[0], names[-1]
    lost = {"missing_seats": [last]}
    repeated = {"duplicate_seat_results": [first]}
    bad = f"result.json.seat_results[{len(rows)}].seat"
    bad_config = f"result.json.config.participants[{len(rows)}].seat"
    return [
        Case("clean", members, rows),
        Case("reordered", members, rows[::-1], sidecar=members[::-1]),
        Case("scripted-only", members[-1:], rows[-1:]),
        Case("legacy", _OMIT, rows),
        Case("empty-default", [], rows),
        Case("solo", None, None),
        Case("steps", members, _OMIT),
        Case("system", members, _OMIT),
        Case("bespoke", _OMIT, _OMIT),
        Case("sidecar", _OMIT, rows, sidecar=members),
        Case("missing-scripted", members, rows[:-1], lost),
        Case("missing-zero", members, rows[1:], {"missing_seats": [first]}, reward=0.0),
        Case("missing-sidecar", _OMIT, rows[:-1], lost, members),
        Case("omitted", members, _OMIT, {"missing_seats": sorted(names)}),
        Case("empty", members, [], {"missing_seats": sorted(names)}),
        Case("duplicate", members, rows + rows[:1], repeated),
        Case("duplicate-legacy", None, rows + rows[:1], repeated),
        Case("same-size", members, rows[:-1] + rows[:1], {**lost, **repeated}),
        Case("unexpected", members[:-1], rows, {"extra_seats": [last]}),
        Case("duplicate-config", members * 2, rows, {"duplicate_participants": sorted(names)}, members),
        Case("duplicate-sidecar", members, rows, {"duplicate_participants": [first]}, members + members[:1]),
        Case("conflicting", members[:-1], rows[:-1], {"conflicting_participants": [last]}, members),
        Case("bad-seat", members, [*rows, {"seat": _UNSAFE}], {"malformed": [bad]}),
        Case("unknown-row", members, [*rows, 42], {"malformed": [bad]}),
        Case("bad-participant", [*members, {"seat": []}], rows, {"malformed": [bad_config]}),
        Case("bad-config", 17, rows, {"malformed": ["result.json.config.participants"]}),
        Case("bad-container", members, {"seat": first}, {"malformed": ["result.json.seat_results"]}),
        Case("oversize", members, [{"seat": first}] * (MAX_SEATS + 1), {"malformed": ["result.json.seat_results"]}),
    ]


def _write(path: Path, scenario: Case) -> None:
    path.mkdir()
    config: dict[str, Any] = {"agent": AGENT, "environment": {"type": "docker"}}
    if scenario.participants is not _OMIT:
        config["participants"] = scenario.participants
    result: dict[str, Any] = {
        "task_name": "task",
        "trial_name": f"{scenario.name}__000",
        "config": config,
        "verifier_result": {"rewards": {"reward": scenario.reward}},
        "started_at": START,
        "finished_at": START,
    }
    if scenario.results is not _OMIT:
        result["seat_results"] = scenario.results
    if scenario.sidecar is not _OMIT:
        write_json(path / "config.json", {"participants": scenario.sidecar})
    if scenario.name == "steps":
        result["step_results"] = [{"seat": "worker", "agent_result": USAGE}] * 2
    if scenario.name == "system":
        result["system_result"] = {"agents": {"worker/0": {"agent_id": "worker"}, "worker/1": {"agent_id": "worker"}}}
    if scenario.name == "bespoke":
        result["agent_info"] = {"name": "multi_agent_harness"}
    if scenario.name in ("missing-zero", "duplicate", "clean"):
        result["reward_valid"] = True
    write_json(path / "result.json", result)


def _check(path: Path, case: Case, require: Require) -> None:
    step = f"roster/{case.name}"
    arm = load_arm(path)
    require(step, "trial-retained", not arm.problems and len(arm.trials) == 1, str(arm.problems))
    if not arm.trials:
        return
    trial = arm.trials[0]
    unchanged = trial.valid and trial.reward == case.reward and arm.outcomes() == {"task": [case.reward]}
    require(step, "reward-and-validity-preserved", unchanged, str(arm.outcomes()))
    expected = bool(case.issues)
    require(step, "full-team-measurement", unmeasured(trial) == expected, str(trial.roster_issues))
    require(step, "no-invented-seat-faults", not trial_faults(trial), str(trial_faults(trial)))
    report = build([arm])
    warnings = [f for f in report["findings"] if f["code"] == "roster-mismatch"]
    require(step, "one-warning-per-affected-trial", len(warnings) == int(expected), str(warnings))
    row = report["arms"][0]
    correct = row["valid"] == row["trials"] == 1 and row["unmeasured"] == int(expected)
    require(step, "one-count-per-trial", correct, str(row))
    if warnings:
        detail = {"trial": trial.trial_name, "path": str(path), "reward": case.reward, "valid": True,
                  "unmeasured": True, **case.issues}
        found = warnings[0]
        require(step, "exact-actionable-evidence", found["detail"] == detail and found["severity"] == "warn", str(found))
        rendered = text(report)
        readable = trial.trial_name in rendered and "unmeasured" in rendered and _UNSAFE not in rendered
        require(step, "safe-readable-text", readable, rendered)


def run_checks(seed: int, root: Path, report_fn: Report, require: Require) -> None:
    assert 0 <= seed < 2**64
    root.mkdir()
    rng = Random(f"{seed}:seat-roster")
    cases = _cases(rng)
    assert 1 < len(cases) == len({case.name for case in cases}) <= 32
    for case in cases:
        path = root / case.name
        _write(path, case)
        _check(path, case, require)
    fault = rng.choice([c.name for c in cases if c.issues])
    report_fn("roster/healthy", "audit", [root / "reordered"], codes=(0,), options=("--strict",))
    report_fn("roster/ordinary", "audit", [root / fault], codes=(0,))
    report_fn("roster/strict", "audit", [root / fault], codes=(1,), options=("--strict",))

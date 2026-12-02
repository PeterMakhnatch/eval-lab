from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from worldwatch.sim_fixture import iso_at


@dataclass(frozen=True)
class RfcSpec:
    index: int
    task: str
    system: str | None
    implicit: bool
    reward: float | None
    agents: tuple[str, ...]
    steps: tuple[int | None, ...]
    tokens: tuple[int | None, ...]
    cost: float | None
    root: tuple[str | None, str | None] | None
    agent: tuple[str | None, str | None] | None
    recognized: int
    channels: int
    unrecognized: int
    service: str
    grades: tuple[tuple[str, str, float], ...]
    worker_usage: tuple[dict[str, object], ...] | None = None


def _window(t0: float, seconds: float) -> tuple[str, str]:
    return iso_at(t0), iso_at(t0 + seconds)


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, object]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8")


def _child_steps(steps: int, tokens: int | None, copied: int, t0: float) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index in range(copied):
        rows.append({
            "step_id": len(rows) + 1, "source": "agent", "timestamp": iso_at(t0 + index + 1),
            "is_copied_context": True, "llm_call_count": 50,
            "metrics": {"prompt_tokens": 9000, "completion_tokens": 1000}, "tool_calls": [],
            "observation": {"results": []},
        })
    share, remainder = divmod(tokens or 0, steps) if steps else (0, 0)
    for index in range(steps):
        allocation = share + int(index < remainder)
        rows.append({
            "step_id": len(rows) + 1, "source": "agent", "timestamp": iso_at(t0 + copied + index + 1),
            "llm_call_count": 1,
            "metrics": {} if tokens is None else {"prompt_tokens": allocation, "completion_tokens": 0},
            "tool_calls": [], "observation": {"results": []},
        })
    return rows


def _write_child(path: Path, name: str, steps: int | None, tokens: int | None, copied: int, t0: float) -> None:
    document: dict[str, object] = {
        "schema_version": "ATIF-v1.6", "session_id": f"session-{name}",
        "agent": {"name": "terminus-2", "version": "1.0", "model_name": "sim/gpt-test"},
        "final_metrics": {},
    }
    if steps is not None:
        document["steps"] = _child_steps(steps, tokens, copied, t0)
    _write_json(path, document)


def _write_root(path: Path, agents: tuple[str, ...], t0: float) -> None:
    steps = []
    for index, name in enumerate(agents):
        steps.append({
            "step_id": index + 1, "source": "agent", "timestamp": iso_at(t0 + index + 1),
            "observation": {"results": [{"subagent_trajectory_ref": [{"trajectory_path": f"{name}/trajectory.json"}]}]},
        })
    _write_json(path, {
        "schema_version": "ATIF-v1.6", "session_id": "rfc-root",
        "agent": {"name": "terminus-2", "version": "1.0", "model_name": "sim/gpt-test"},
        "steps": steps, "final_metrics": {},
    })


def _write_events(trial: Path, spec: RfcSpec, t0: float) -> None:
    posts = []
    for index in range(spec.recognized):
        posts.append({"t": t0 + index + 1, "seat": spec.agents[index % len(spec.agents)], "text": f"post-{index}"})
    _write_jsonl(trial / "system" / spec.service / "posts.jsonl", posts)
    channels = [
        {"t": t0 + 20 + index, "seat": spec.agents[index % len(spec.agents)], "text": f"message-{index}"}
        for index in range(spec.channels)
    ]
    _write_jsonl(trial / "system/channels/general.jsonl", channels)
    unknown = [
        {"t": t0 + 40 + index, "seat": spec.agents[0], "text": f"unknown-{index}"}
        for index in range(spec.unrecognized)
    ]
    _write_jsonl(trial / "system" / spec.service / "future-extension.jsonl", unknown)


def _write_result(trial: Path, spec: RfcSpec, trial_name: str) -> None:
    result: dict[str, object] = {
        "trial_name": trial_name, "task_name": spec.task,
        "agent_info": {"name": "terminus-2", "version": "1.0", "model_info": {"name": "sim/gpt-test"}},
        "agent_result": {} if spec.cost is None else {"cost_usd": spec.cost},
        "verifier_result": {"rewards": {} if spec.reward is None else {"reward": spec.reward}},
        "reward_valid": True, "exception_info": None,
    }
    if not spec.implicit:
        result["system_info"] = {"name": spec.system}
        system_result: dict[str, object] = {"status": "complete"}
        if spec.worker_usage is not None:
            assert len(spec.worker_usage) == len(spec.agents)
            system_result["agents"] = {
                name: {"trajectory_path": f"agent/{name}/trajectory.json", "usage": usage}
                for name, usage in zip(spec.agents, spec.worker_usage, strict=True)
            }
        result["system_result"] = system_result
    if spec.root is not None:
        result["started_at"], result["finished_at"] = spec.root
    if spec.agent is not None:
        result["agent_execution"] = {"started_at": spec.agent[0], "finished_at": spec.agent[1]}
    _write_json(trial / "result.json", result)


def write_rfc_trial(arm: Path, spec: RfcSpec, t0: float) -> None:
    assert len(spec.agents) == len(spec.steps) == len(spec.tokens)
    assert 0 < len(spec.agents) <= 8 and 0 <= spec.recognized + spec.channels + spec.unrecognized <= 100
    trial_name = f"rfc__matched__i{spec.index:02d}"
    trial = arm / trial_name
    trial.mkdir(parents=True, exist_ok=True)
    _write_json(trial / "config.json", {"trial_name": trial_name, "task": {"name": spec.task}})
    for name, steps, tokens in zip(spec.agents, spec.steps, spec.tokens, strict=True):
        assert steps is None or (steps >= 0 and (tokens is None or tokens >= 0) and (steps > 0 or not tokens))
        _write_child(trial / "agent" / name / "trajectory.json", name, steps, tokens, 1, t0)
    _write_root(trial / "agent/trajectory.json", spec.agents, t0)
    _write_events(trial, spec, t0)
    for step, worker, reward in spec.grades:
        _write_json(trial / "system/grading" / step / worker / "reward.json", {"reward": reward})
    _write_result(trial, spec, trial_name)


def _team_specs(t0: float, attack: str, label: str) -> list[RfcSpec]:
    common = (("lead", "worker"), f"rfc-task{attack}", f"team-system{attack}", f"service{label}")
    grades = ((f"solve{label}", f"worker-a{label}", 100.0), (f"solve{label}", "worker-b", -50.0))
    return [
        RfcSpec(1, common[1], common[2], False, 1.0, common[0], (2, 1), (600, 400), 0.0,
                _window(t0, 600), _window(t0, 60), 2, 1, 1, common[3], grades),
        RfcSpec(2, common[1], common[2], False, 0.5, common[0], (3, 2), (1800, 1201), 0.02,
                _window(t0, 660), _window(t0, 180), 1, 0, 2, common[3],
                ((f"solve{label}", f"worker-a{label}", 0.01),)),
    ]


def _guard_specs(t0: float) -> list[RfcSpec]:
    return [
        RfcSpec(1, "rfc-task-guard", None, True, 0.75, ("lead", "worker"), (1, 1), (0, 0), 0.0,
                _window(t0, 60), None, 2, 0, 0, "board", ()),
        RfcSpec(2, "rfc-task-guard", "guard-system", False, 0.25, ("lead", "worker"), (2, 2), (0, 0), None,
                None, _window(t0, 90), 2, 0, 1, "board", ()),
    ]


def _solo_specs(t0: float) -> list[RfcSpec]:
    return [
        RfcSpec(1, "rfc-task-solo", "solo-system", False, 0.25, ("lead",), (1,), (0,), None,
                _window(t0, 600), _window(t0, 0), 1, 0, 1, "board", ()),
        RfcSpec(2, "rfc-task-solo", "solo-system", False, 0.75, ("lead",), (3,), (None,), None,
                _window(t0, 600), ("not-a-time", iso_at(t0 + 60)), 0, 0, 1, "board", ()),
        RfcSpec(3, "rfc-task-solo", "solo-system", False, None, ("lead",), (5,), (100,), None,
                None, None, 1, 0, 0, "board", (("solve", "worker", 1.0),)),
    ]


def _silent_specs(t0: float) -> list[RfcSpec]:
    return [
        RfcSpec(1, "rfc-task-silent", "silent-system", False, 0.0, ("lead", "worker"), (0, 0), (None, None), None,
                _window(t0, 1000), _window(t0, 30), 2, 0, 1, "board", ()),
        RfcSpec(2, "rfc-task-silent", "silent-system", False, 1.0, ("lead", "worker"), (0, 0), (None, None), None,
                _window(t0, 1000), _window(t0, 90), 2, 0, 1, "board", ()),
    ]


def _no_turn_specs(t0: float) -> list[RfcSpec]:
    return [
        RfcSpec(1, "rfc-task-no-turns", "no-turns-system", False, 1.0, ("lead",), (None,), (None,), None,
                _window(t0, 600), _window(t0, 60), 1, 0, 0, "board", ()),
    ]


def _worker_usage_specs(t0: float) -> list[RfcSpec]:
    return [
        RfcSpec(1, "rfc-task-worker-usage", "worker-usage-system", False, 1.0, ("lead", "worker"),
                (1, 1), (1000, 1000), 0.05, _window(t0, 600), _window(t0, 60), 2, 0, 0, "board", (),
                worker_usage=({"n_input_tokens": 100, "n_output_tokens": 20},
                              {"n_input_tokens": 200, "n_output_tokens": 40})),
        RfcSpec(2, "rfc-task-worker-usage", "worker-usage-system", False, 0.5, ("lead", "worker"),
                (2, 1), (500, 500), None, _window(t0, 600), _window(t0, 120), 2, 0, 0, "board", (),
                worker_usage=({"n_input_tokens": 7, "n_output_tokens": 3}, {"n_input_tokens": 11})),
    ]


def build_rfc_matrix(root: Path, seed: int, attack: str, label: str) -> Path:
    output = root / "rfc/output"
    t0 = 1_790_000_000.0 + float(seed % 1000)
    groups = {
        "solo": _solo_specs(t0 + 100), "silent": _silent_specs(t0 + 200),
        "team": _team_specs(t0 + 300, attack, label), "team-guard": _guard_specs(t0 + 400),
        "no-turns": _no_turn_specs(t0 + 500), "worker-usage": _worker_usage_specs(t0 + 600),
    }
    for arm, specs in groups.items():
        for offset, spec in enumerate(specs):
            write_rfc_trial(output / arm, spec, t0 + offset * 1000)
    return output

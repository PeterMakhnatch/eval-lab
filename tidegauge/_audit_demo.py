from __future__ import annotations

import json
from pathlib import Path

_TASK = "patch-review"
_SEATS = ("builder", "reviewer")
_BEGIN = "2026-04-02T09:00:00Z"
_END = "2026-04-02T09:01:00Z"


def _seat(name: str, cancelled: bool) -> dict:
    assert name in _SEATS
    return {
        "seat": name,
        "under_test": True,
        "agent_info": {"name": "synthetic-agent", "version": "1"},
        "agent_execution": {"started_at": _BEGIN, "finished_at": _END},
        "agent_result": {
            "n_input_tokens": 150, "n_cache_tokens": 0, "n_output_tokens": 18, "cost_usd": 0.0,
            "metadata": {"n_episodes": 1, "api_request_times_msec": [800.0]},
        },
        "exception_info": {"exception_type": "CancelledError"} if cancelled else None,
    }


def write_pair(root: Path, *, cancel_reviewer: bool = True) -> None:
    participants = [{"seat": seat, "name": "synthetic-agent", "model_name": "demo/model"} for seat in _SEATS]
    for arm in ("control", "interrupted"):
        job = root / arm
        trial = job / f"{_TASK}__001"
        trial.mkdir(parents=True)
        summary = {"id": arm, "n_total_trials": 1, "stats": {"n_retries": 0}}
        result = {
            "trial_name": trial.name, "task_name": _TASK, "source": "synthetic",
            "started_at": _BEGIN, "finished_at": _END,
            "config": {"task": {"path": _TASK}, "participants": participants, "environment": {"type": "docker"}},
            "seat_results": [_seat(name, cancel_reviewer and arm == "interrupted" and name == "reviewer") for name in _SEATS],
            "verifier_result": {"rewards": {"reward": 1.0}},
            "reward_valid": True,
        }
        (job / "result.json").write_text(json.dumps(summary), encoding="utf-8")
        (trial / "result.json").write_text(json.dumps(result), encoding="utf-8")

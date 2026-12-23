import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from midgame.runs import (
    ROW_KEYS,
    Job,
    dig,
    moment,
    number,
    reason_of,
    text_of,
)
from midgame.screen_server import BASE_TAG, Places

AT_ONCE = 3
STEPS_MAX = 24
MODEL = "claude-haiku-5-5"
TRIAL_NAME = re.compile(r"(.+)__([A-Za-z0-9]{7})")
QUOTA_MESSAGE = re.compile(r"stopped at (\d+)% of the weekly quota")


def eastern_hour(when: datetime) -> int:
    return when.astimezone(ZoneInfo("America/New_York")).hour


def quota_of(result: Any) -> float | None:
    told = number(dig(result, "agent_result", "metadata", "quota_used"))
    if told is not None:
        return float(told)
    found = QUOTA_MESSAGE.search(str(dig(result, "exception_info", "exception_message") or ""))
    return int(found.group(1)) / 100 if found else None


def task_of(trial: str, tasks: tuple[str, ...]) -> str | None:
    found = TRIAL_NAME.fullmatch(trial)
    return found.group(1) if found and found.group(1) in tasks else None


def make_row(job: Job, task: str, trial: str | None, result: Any, record: Any, disk: bool) -> dict:
    assert task in job.tasks
    when = moment(dig(result, "started_at"))
    reason = reason_of(result, disk)
    failed = dig(result, "exception_info") is not None
    steps = dig(record, "steps")
    calls = number(dig(result, "agent_result", "metadata", "calls"))
    row = {
        "wave": job.wave,
        "task": task,
        "trial": trial,
        "job": job.name,
        "attempt": job.attempt,
        "started_utc": when.isoformat() if when else None,
        "start_hour_et": eastern_hour(when) if when else None,
        "reward": number(dig(result, "verifier_result", "rewards", "reward")),
        "outcome": text_of(dig(result, "agent_result", "metadata", "outcome"))
        or text_of(dig(record, "outcome")),
        "commands": len(steps) if isinstance(steps, list) else calls,
        "input_tokens": number(dig(result, "agent_result", "n_input_tokens")),
        "cache_tokens": number(dig(result, "agent_result", "n_cache_tokens")),
        "output_tokens": number(dig(result, "agent_result", "n_output_tokens")),
        "quota_used": quota_of(result),
        "exception_type": (text_of(dig(result, "exception_info", "exception_type")) or "unnamed")
        if failed
        else None,
        "unmeasured_reason": reason,
        "graded": reason is None,
    }
    assert tuple(row) == ROW_KEYS
    return row


def job_config(places: Places, job: Job) -> dict:
    agent = {
        "import_path": "midgame.harbor_agent:MidgameAgent",
        "model_name": MODEL,
        "kwargs": {"steps_max": STEPS_MAX},
    }
    return {
        "schema_version": 2,
        "job_name": job.name,
        "jobs_dir": places.jobs,
        "n_samples": job.samples,
        "n_concurrent_trials": AT_ONCE,
        "environment": {"type": "docker", "extra_docker_compose": [f"{places.home}/bridge.yaml"]},
        "agents": [agent],
        "tasks": [{"path": f"{places.home}/tasks/{task}"} for task in job.tasks],
    }


def base_image(task: str) -> str:
    return f"alexgshaw/{task}:{BASE_TAG}"

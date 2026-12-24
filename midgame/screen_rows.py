import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from midgame.runs import (
    IN_BAND_GO,
    LONG_COMMANDS,
    ROW_KEYS,
    Job,
    dig,
    judge,
    moment,
    next_job,
    number,
    parse,
    reason_of,
    text_of,
)
from midgame.screen_server import Places, Server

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


def table(tasks: tuple[str, ...], rows: list[dict]) -> str:
    verdicts = [judge(task, rows) for task in tasks]
    lines = [f"{'task':32} graded passes median_commands runs_with_{LONG_COMMANDS}+ verdict"]
    for item in verdicts:
        median = "-" if item.median is None else f"{item.median:g}"
        lines.append(
            f"{item.task:32} {item.graded:6} {item.passes:6} {median:>15} {item.long_runs:12} {item.label}"
        )
    in_band = sum(item.label == "in band" for item in verdicts)
    reasons = [row["unmeasured_reason"] for row in rows if not row["graded"]]
    lines.append(
        "unmeasured runs: "
        + (", ".join(f"{name} {reasons.count(name)}" for name in sorted(set(reasons))) or "none")
    )
    if next_job(tasks, rows) is None:
        lines.append(
            f"FINAL VERDICT: {'go' if in_band >= IN_BAND_GO else 'stop'} ({in_band} tasks in band)"
        )
    else:
        lines.append(f"NOT FINAL: {in_band} tasks in band until now")
    return "\n".join(lines)


def newest_quota(server: Server, places: Places, since: datetime | None) -> float | None:
    newest: tuple[datetime, float] | None = None
    for job in server.folders(places.jobs):
        seen: list[tuple[datetime, float]] = []
        for trial in server.folders(f"{places.jobs}/{job}"):
            result = parse(server.read(f"{places.jobs}/{job}/{trial}/result.json"))
            when, value = moment(dig(result, "started_at")), quota_of(result)
            if when and value is not None and (since is None or when >= since):
                seen.append((when, value))
        if seen:
            last = max(seen)
            newest = last if newest is None else max(newest, last)
    return newest[1] if newest else None

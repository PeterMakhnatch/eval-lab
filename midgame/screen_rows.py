import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from midgame.disk import DiskRule, is_disk, words_line
from midgame.export import RESULT_COUNTS, VERIFIER_LOGS, bad_usage
from midgame.runs import (
    LONG_COMMANDS,
    NOT_STARTED,
    ROW_KEYS,
    Job,
    band_limits,
    dig,
    has_disk_sign,
    judge,
    moment,
    next_job,
    number,
    parse,
    reason_of,
    text_of,
)
from midgame.screen_server import Places, Server, ServerError
from midgame.screen_sign import OUTPUT_LOG, has_sign
from midgame.settings import set_agent

AT_ONCE = 3
STEPS_MAX = 24
MODEL = "claude-haiku-5-5"
TRIAL_NAME = re.compile(r"(.+)__([A-Za-z0-9]{7})")
QUOTA_MESSAGE = re.compile(r"stopped at (\d+)% of the weekly quota")


LATEST = datetime.max.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Reading:
    begin: datetime
    end: datetime
    value: float | None
    whole: bool = True


@dataclass(frozen=True)
class Quota:
    value: float | None
    blind: str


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


def screen_reason(result: Any, disk: bool, started: bool) -> str | None:
    reason = reason_of(result, disk)
    return NOT_STARTED if reason is None and not started else reason


def count_commands(result: Any, record: Any, real: bool) -> int | float | None:
    steps = dig(record, "steps")
    if not isinstance(steps, list):
        return None if real else number(dig(result, "agent_result", "metadata", "calls"))
    return sum(bool(text_of(dig(step, "command"))) for step in steps) if real else len(steps)


def make_row(
    job: Job,
    task: str,
    trial: str | None,
    result: Any,
    record: Any,
    disk: bool,
    started: bool,
    real: bool = False,
) -> dict:
    assert task in job.tasks
    when = moment(dig(result, "started_at"))
    reason = screen_reason(result, disk, started)
    failed = dig(result, "exception_info") is not None
    keys = RESULT_COUNTS if not bad_usage(result, record) else ()
    spent = {key: number(dig(result, "agent_result", key)) for key in keys}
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
        "commands": count_commands(result, record, real),
        "input_tokens": spent.get("n_input_tokens"),
        "cache_tokens": spent.get("n_cache_tokens"),
        "output_tokens": spent.get("n_output_tokens"),
        "quota_used": quota_of(result),
        "exception_type": (text_of(dig(result, "exception_info", "exception_type")) or "unnamed")
        if failed
        else None,
        "unmeasured_reason": reason,
        "graded": reason is None,
    }
    assert tuple(row) == ROW_KEYS
    return row


def job_config(places: Places, job: Job, options: dict | None = None) -> dict:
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
        "agents": [set_agent(agent, options)],
        "tasks": [{"path": f"{places.home}/tasks/{task}"} for task in job.tasks],
    }


def read_logs(server: Server, place: str, sign: str | None) -> dict[str, str | None]:
    logs: dict[str, str | None] = {}
    for log in VERIFIER_LOGS:
        try:
            logs[log] = server.read(f"{place}/verifier/{log}")
        except ServerError as error:
            if sign is None or log != OUTPUT_LOG:
                raise
            server.say(f"the verifier output counts as absent: {error}")
            logs[log] = None
    return logs


def harvest(
    server: Server,
    places: Places,
    job: Job,
    sign: str | None,
    real: bool = False,
    rule: DiskRule | None = None,
) -> list[dict]:
    found: dict[str, list[dict]] = {task: [] for task in job.tasks}
    shown = 0
    for trial in server.folders(f"{places.jobs}/{job.name}"):
        task = task_of(trial, job.tasks)
        if task is None:
            server.say(f"{job.name}: the folder {trial} belongs to no task of this job")
            continue
        place = f"{places.jobs}/{job.name}/{trial}"
        text = server.read(f"{place}/result.json")
        notes = server.read(f"{place}/agent/midgame-record.json")
        logs = read_logs(server, place, sign)
        result, texts = parse(text), (notes, *logs.values())
        disk, started = (
            is_disk(rule or DiskRule(), result, *texts),
            has_sign(logs[OUTPUT_LOG], sign),
        )
        row = make_row(job, task, trial, result, parse(notes), disk, started, real)
        shown += row["graded"] and has_disk_sign(*texts)
        found[task].append(row)
    if shown:
        server.say(words_line(job.name, shown))
    rows = []
    for task, mine in found.items():
        mine.sort(
            key=lambda row: (row["started_utc"] is None, row["started_utc"] or "", row["trial"])
        )
        if len(mine) > job.samples:
            server.say(
                f"{job.name}: {task} has {len(mine)} runs, only the first {job.samples} count"
            )
        rows += mine[: job.samples]
        rows += [make_row(job, task, None, None, None, False, False)] * (job.samples - len(mine))
    assert len(rows) == len(job.tasks) * job.samples
    return rows


def silent_runs(rows: list[dict]) -> int:
    return sum(row["unmeasured_reason"] == NOT_STARTED for row in rows)


def table(
    tasks: tuple[str, ...],
    rows: list[dict],
    sign: str | None,
    real: bool = False,
    agent: dict | None = None,
    hours: int | None = None,
    design: dict | None = None,
) -> str:
    enough, least = band_limits(design)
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
    if sign is not None:
        lines.append(f"runs whose verifier did not start: {silent_runs(rows)} of {len(rows)}")
    if real:
        lines.append("commands: only the replies with a command that ran")
    if agent is not None:
        lines.append(f"agent settings: {json.dumps(agent)}")
    if hours is not None:
        lines.append(f"job time limit: {hours} hours")
    if design is not None:
        lines.append(f"design of the test: {json.dumps(design)}")
    if next_job(tasks, rows, enough) is None:
        lines.append(
            f"FINAL VERDICT: {'go' if in_band >= least else 'stop'} ({in_band} tasks in band)"
        )
    else:
        lines.append(f"NOT FINAL: {in_band} tasks in band until now")
    return "\n".join(lines)


def asks_no_model(result: Any) -> bool:
    return dig(result, "config", "agent", "name") == "nop"


def job_readings(server: Server, places: Places, job: str) -> list[Reading]:
    found: list[Reading] = []
    lost = False
    for trial in server.folders(f"{places.jobs}/{job}"):
        result = parse(server.read(f"{places.jobs}/{job}/{trial}/result.json"))
        begin, end = moment(dig(result, "started_at")), moment(dig(result, "finished_at"))
        if begin is None:
            lost = lost or "__" in trial
        elif not asks_no_model(result):
            found.append(Reading(begin, max(begin, end or begin), quota_of(result)))
    if lost:
        begin = max((reading.begin for reading in found), default=LATEST)
        end = max((reading.end for reading in found), default=LATEST)
        found.append(Reading(begin, end, None, False))
    return found


def read_quota(server: Server, places: Places, since: datetime | None) -> Quota:
    jobs = [job_readings(server, places, job) for job in server.folders(places.jobs)]
    return newest_quota([reading for found in jobs for reading in found], since)


def newest_quota(readings: list[Reading], since: datetime | None) -> Quota:
    counted = [reading for reading in readings if since is None or reading.end >= since]
    known = [(reading.end, reading.value) for reading in counted if reading.value is not None]
    if not known:
        return Quota(None, "quota: no run showed a weekly value, the quota guard cannot work")
    end, value = max(known)
    begin = max(r.begin for r in counted if (r.end, r.value) == (end, value))
    blind = [r for r in counted if r.value is None and (r.end >= end or r.begin >= begin)]
    if not blind:
        return Quota(value, "")
    text = "the newest run showed no weekly value"
    if not all(reading.whole for reading in blind):
        text = "a run without a readable result can be the newest, it showed no weekly value"
    return Quota(value, f"quota: {text}, the guard uses the last known value, {value:.0%}")

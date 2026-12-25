import json
from pathlib import Path

from mixswarm import nd_run

TEST_OPTION = "test_"


def last_json(text: str) -> dict | None:
    start, end = text.rfind("\n{\n"), text.rfind("\n}\n")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(text[start : end + 2])
    except ValueError:
        return None


def job_started(text: str) -> str | None:
    names = [
        line.removeprefix(nd_run.JOB).removesuffix(nd_run.STARTS)
        for line in text.splitlines()
        if line.startswith(nd_run.JOB) and line.endswith(nd_run.STARTS)
    ]
    assert len(names) <= 1, "1 output file is of 1 job"
    return names[0] if names else None


def saved_row(jobs: Path, text: str) -> dict | None:
    job = job_started(text)
    trials = nd_run.finished_trials(jobs / job) if job else []
    if len(trials) != 1:
        return None
    try:
        return nd_run.look(trials[0])
    except (ValueError, KeyError, OSError):
        return None


def record_problem(row: dict, letter: str) -> str | None:
    options, chats, model = row.get("options"), row["chats"], nd_run.MODELS[letter]
    if not options or len(chats) != 1:
        return "no record of 1 seat"
    if options.get("seats") != [model] or chats[0]["model"] != model:
        return f"the model is {chats[0]['model']}, not {model}"
    if letter != "G" and (chats[0].get("models_seen") or [model]) != [model]:
        return "the service answered with another model"
    if any(key.startswith(TEST_OPTION) for key in options):
        return "a test option is on"
    return None


def problem_of(row: dict | None, letter: str) -> str | None:
    assert letter in nd_run.MODELS
    if row is None:
        return "no finished trial"
    if row.get("exception"):
        return "the trial has an exception"
    if row.get("failed_seats"):
        return "the seat failed"
    verdict, reward = row.get("evaluation"), row.get("reward")
    if reward is None or reward.get("grader_failed"):
        return "no reward of the grader"
    if verdict is None or verdict["error"] is not None:
        return "no evaluation"
    return record_problem(row, letter)


def quota_of(row: dict | None) -> float:
    seen = (row or {}).get("quota")
    known = isinstance(seen, int | float) and not isinstance(seen, bool)
    return min(1.0, max(0.0, float(seen))) if known else 0.0

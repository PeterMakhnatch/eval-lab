import json
from pathlib import Path

from mixswarm import nd_run
from mixswarm.nd_measure import run_problem, tokens_fit, tokens_problem

UNREADABLE = (ValueError, KeyError, TypeError, AttributeError, OSError)


class CountError(Exception):
    pass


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
    if job is None:
        return None
    try:
        trials = nd_run.finished_trials(jobs / job)
        if not trials:
            return None
        nd_run.need(len(trials) == 1, f"{len(trials)} finished trials")
        return nd_run.look(trials[0])
    except (*UNREADABLE, nd_run.RunError) as error:
        text = f"{type(error).__name__}: {error}"
        raise CountError(f"the saved trial of {job} can not be read: {text}") from None


def model_problem(row: dict, letter: str) -> str | None:
    options, chats, model = row.get("options"), row["chats"], nd_run.MODELS[letter]
    if not options or len(chats) != 1:
        return "no record of 1 seat"
    if options.get("seats") != [model] or chats[0]["model"] != model:
        return f"the model is {chats[0]['model']}, not {model}"
    return None


def token_problem(chat: dict, is_base: bool) -> str | None:
    completes = chat.get("completes") or [] if is_base else []
    parts = [chat["tokens"], *(moment["tokens"] for moment in completes)]
    absent = next((problem for part in parts if (problem := tokens_problem(part))), None)
    if absent is not None:
        return absent
    return None if all(map(tokens_fit, parts)) else "token counts do not fit"


def problem_of(row: dict | None, letter: str) -> str | None:
    assert letter in nd_run.MODELS
    if row is None:
        return "no finished trial"
    if row.get("exception"):
        return "the trial has an exception"
    if (row.get("reward") or {"grader_failed": True}).get("grader_failed"):
        return "no reward of the grader"
    problem = model_problem(row, letter)
    if problem is not None:
        return problem
    chat, asks = row["chats"][0], letter != "G"
    problem = run_problem(row["options"], row["failed_seats"], chat, row["evaluation"], asks)
    return problem or (token_problem(chat, bool(row["options"].get("nudge"))) if asks else None)


def quota_of(row: dict | None) -> float:
    seen = (row or {}).get("quota")
    known = isinstance(seen, int | float) and not isinstance(seen, bool)
    return min(1.0, max(0.0, float(seen))) if known else 0.0

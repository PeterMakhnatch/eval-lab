from itertools import pairwise
from pathlib import Path

from mixswarm.nd_rules import (
    BUGS,
    DESIGNS,
    ENDINGS,
    FIRST_LOST,
    JOB_NAME,
    JOBS_MAX,
    MODEL_OPTIONS,
    MODEL_STEPS,
    MODELS,
    NO_COMPLETE,
    NUDGE_TEXTS,
    OTHER,
    OTHER_KINDS,
    PLUGIN,
    PLUGIN_2,
    PLUGIN_FIRST_3,
    PUSH_MESSAGES,
    SECOND_LOST,
    SECOND_NONE,
    TOKENS,
    Lost,
    matched,
    must,
    read_json,
    usable,
)


def load_job(runs: Path, job: str) -> dict | None:
    must(
        isinstance(job, str) and JOB_NAME.fullmatch(job),
        f"a state file names a job with an unknown name shape: {str(job)[:120]}",
    )
    record = runs / job / "swarm-record.json"
    if not record.is_file():
        return None
    verdict = runs / job / "eval.json"
    return {
        "job": job,
        "record": read_json(record),
        "eval": read_json(verdict) if verdict.is_file() else None,
    }


def task_of(job: str, tasks: set[str]) -> str | None:
    named = JOB_NAME.fullmatch(job)
    fits = [task for task in tasks if named and named[1].endswith(f"-{task}")]
    return max(fits, key=len, default=None)


def check_bug_order(runs: Path, tasks: set[str], jobs: set[str]) -> dict[str, int]:
    first = {}
    places = [runs / job for job in sorted(jobs)]
    must(len(places) <= JOBS_MAX, f"more than {JOBS_MAX} jobs in the state files")
    for place in places:
        task = task_of(place.name, tasks)
        if task is None or not (place / "eval.json").is_file():
            continue
        verdict = read_json(place / "eval.json")
        if verdict.get("error") is not None:
            continue
        order = [row["subtask_id"] for row in verdict["subtasks"]]
        must(
            len(order) == BUGS.get(task, len(order)),
            f"{place.name} has {len(order)} bugs, {task} has {BUGS.get(task)}",
        )
        known = first.setdefault(task, (place.name, order))
        must(
            known[1] == order,
            f"the bug ids of {task} are not in the same order in {known[0]} and {place.name}",
        )
    return {task: len(order) for task, (_, order) in first.items()}


def bug_set(found: dict) -> list[int]:
    return [number for number, row in enumerate(found["eval"]["subtasks"], 1) if row["resolved"]]


def patch_number(step: str) -> int:
    return int(step[len("grade") :] or 1) if step.startswith("grade") else 1


def check_name(unit: tuple[str, str, int], step: str, found: dict, tasks: set[str]) -> None:
    letter, task, run = unit
    job, options = found["job"], found["record"]["options"]
    named = matched(JOB_NAME, job, f"{job} ({step}) has an unknown name shape")
    seen = task_of(job, tasks)
    must(seen == task, f"{job} ({step}) has task {seen or 'unknown'}, the unit has {task}")
    must(int(named[3]) == run, f"{job} ({step}) has run {named[3]}, the unit has {run}")
    seats = found["record"]["seats"]
    must(len(seats) == 1, f"{job} ({step}) has {len(seats)} seats, not 1")
    expected = {
        "base": MODELS[letter],
        "fresh": MODELS[letter],
        "freshtold": MODELS[letter],
        "swap": MODELS[OTHER[letter]],
    }.get(step, "grade")
    must(
        seats[0]["model"] == expected and options["seats"] == [expected],
        f"{job} ({step}) has model {seats[0]['model']}, expected {expected}",
    )
    verdict = found["eval"]
    if verdict is not None and verdict.get("error") is None:
        rows = verdict["subtasks"]
        must(
            0 < len(rows) == verdict["n_subtasks"],
            f"{job} ({step}): n_subtasks does not fit the bug rows",
        )
        must(
            len(rows) == BUGS.get(task, len(rows)),
            f"{job} ({step}) has {len(rows)} bugs, {task} has {BUGS.get(task)}",
        )
        must(
            all(isinstance(row["resolved"], bool) for row in rows),
            f"{job} ({step}) has a bug without a verdict",
        )
        must(
            len(bug_set(found)) == verdict["n_resolved"],
            f"{job} ({step}): n_resolved does not fit the bug rows",
        )


def check_told(design: int, step: str, found: dict) -> None:
    job, options = found["job"], found["record"]["options"]
    told = DESIGNS[design].get("nudge_told", 0) if step == "base" else 0
    must(
        (options.get("nudge_told") or 0) == told,
        f"{job} ({step}) has nudge_told {options.get('nudge_told')}, expected {told} in design {design}",
    )
    earlier = options.get("earlier") == "told"
    must(earlier == (step == "freshtold"), f"{job} ({step}) has earlier {options.get('earlier')}")


def check_options(design: int, step: str, found: dict) -> None:
    job, options = found["job"], found["record"]["options"]
    if step in MODEL_STEPS:
        for name, value in MODEL_OPTIONS.items():
            must(
                options.get(name) == value,
                f"{job} ({step}) has {name} {options.get(name)}, expected {value}",
            )
    nudge = DESIGNS[design]["nudge"] if step == "base" else 0
    must(
        (options.get("nudge") or 0) == nudge,
        f"{job} ({step}) has nudge {options.get('nudge')}, expected {nudge}",
    )
    given = options.get("start_patch")
    if step == "base":
        must(given is None, f"{job} (base) has a start patch")
        return
    number = patch_number(step)
    must(
        isinstance(given, dict) and len(given.get("sha256") or "") == 64,
        f"{job} ({step}) has no start patch",
    )
    must(
        given["name"] == f"swarm-complete-a0-{number}.patch",
        f"{job} ({step}) starts from {given['name']}, expected patch {number}",
    )


def check_patches(name: str, state: dict, jobs: dict) -> None:
    marks = {
        step: jobs[step]["record"]["options"]["start_patch"]["sha256"]
        for step in ("grade", "fresh", "freshtold", "swap")
        if jobs.get(step)
    }
    must(
        len(set(marks.values())) <= 1,
        f"{name}: the start patches of {', '.join(marks)} are not the same",
    )
    for key, number in (
        ("patch", 1),
        *((f"patch{number}", number) for number in PUSH_MESSAGES[1:]),
    ):
        path = state.get(key)
        fits = path is None or (
            state["base"] in Path(path).parts
            and Path(path).name == f"swarm-complete-a0-{number}.patch"
        )
        must(fits, f"{name}: {key} is not patch {number} of the base job")


def replies_of(jobs: dict) -> dict:
    limits, stopped = set(), 0
    for step in MODEL_STEPS:
        found = jobs.get(step)
        if found is None:
            continue
        limit, resumes = (
            found["record"]["options"].get("reply_seconds"),
            found["record"]["seats"][0].get("resumes"),
        )
        must(
            type(limit) is int and limit > 0, f"{found['job']} ({step}) has no usable reply_seconds"
        )
        must(isinstance(resumes, list), f"{found['job']} ({step}) has no list of resumes")
        limits.add(limit)
        stopped += len(resumes)
    return {"reply_limits": sorted(limits), "stopped_replies": stopped}


def check_tokens(step: str, tokens: dict) -> None:
    usable(
        all(isinstance(tokens.get(key), int) for key in TOKENS), f"{step}: a token count is absent"
    )
    must(
        0 <= tokens["cached_tokens"] <= tokens["input_tokens"] and tokens["output_tokens"] >= 0,
        f"{step}: token counts do not fit",
    )


def check_measured(step: str, found: dict) -> None:
    record, seat, verdict = found["record"], found["record"]["seats"][0], found["eval"]
    usable(verdict is not None, f"{step}: no eval.json")
    usable(verdict.get("error") is None, f"{step}: the grader has an error")
    usable(not record["failed_seats"], f"{step}: the seat failed")
    usable(
        not any(key.startswith("test_") for key in record["options"]),
        f"{step}: a test option is on",
    )
    usable(seat["ending"] in ENDINGS, f"{step}: the chat ended as {seat['ending']}")
    usable(
        (seat.get("models_seen") or [seat["model"]]) == [seat["model"]],
        f"{step}: the service answered with another model",
    )
    usable(
        verdict.get("agent_patch_applied") is True, f"{step}: the grader could not apply the patch"
    )
    if step in MODEL_STEPS:
        check_tokens(step, seat["tokens"])


def measured(step: str, found: dict) -> bool:
    try:
        check_measured(step, found)
    except Lost:
        return False
    return True


def check_push_texts(name: str, state: dict, moments: list[dict]) -> None:
    said = len(moments)
    for number in PUSH_MESSAGES[1:]:
        text, path = state.get(f"grade{number}"), state.get(f"patch{number}")
        none, lost = (
            isinstance(text, str) and text.startswith(word) for word in ("none:", "lost:")
        )
        must(
            not none or said < number,
            f"{name}: grade{number} is none but the base chat has {said} completes",
        )
        must(
            not lost or (said >= number and not path),
            f"{name}: grade{number} is lost but does not fit the completes",
        )
        saved = said >= number and not lost
        must(bool(path) == saved, f"{name}: patch{number} does not fit the completes")
        must(
            not saved or moments[number - 1]["patch"],
            f"{name}: patch{number} is set but complete {number} has no patch",
        )


def check_texts(name: str, state: dict, moments: list[dict]) -> None:
    note, second, said = state.get("note"), state.get("grade2"), len(moments)
    must(note in (None, NO_COMPLETE, FIRST_LOST), f"{name}: the note has an unknown text")
    must(
        (note == NO_COMPLETE) == (said == 0),
        f"{name}: the note does not fit the {said} completes of the base chat",
    )
    must(bool(state.get("patch")) == (note is None), f"{name}: patch does not fit the note")
    must(
        not state.get("patch") or moments[0]["patch"],
        f"{name}: patch is set but the first complete has no patch",
    )
    if note is not None:
        return
    if state.get("design") == 6:
        check_push_texts(name, state, moments)
        return
    must(
        second != SECOND_NONE or said == 1,
        f"{name}: grade2 is none but the base chat has {said} completes",
    )
    must(
        second != SECOND_LOST or (said > 1 and not state.get("patch2")),
        f"{name}: grade2 is lost but does not fit the completes",
    )
    saved = said > 1 and second != SECOND_LOST
    must(bool(state.get("patch2")) == saved, f"{name}: patch2 does not fit the completes")
    must(
        not saved or moments[1]["patch"],
        f"{name}: patch2 is set but the second complete has no patch",
    )


def check_nudges(name: str, design: int, moments: list[dict]) -> None:
    most = DESIGNS[design]["nudge"]
    must(
        len(moments) <= most + 1 and not any(moment["nudged"] for moment in moments[most:]),
        f"{name}: the base chat got more than {most} nudges",
    )
    texts = {2: (), 3: NUDGE_TEXTS, 5: NUDGE_TEXTS[1:], 6: ("told",) * len(PUSH_MESSAGES)}[design]
    for moment, text in zip(moments, texts, strict=False):
        must(
            not moment["nudged"] or moment.get("nudge_text") in (text, *OTHER_KINDS),
            f"{name}: a nudge has text {moment.get('nudge_text')}, expected {text}",
        )


def other_message(base: dict) -> str | None:
    kind = base["record"]["options"].get("nudge_kind") or NUDGE_TEXTS[1]
    if kind != NUDGE_TEXTS[1]:
        return f"base: the option nudge_kind is {kind}, this design has the told text"
    moments = base["record"]["seats"][0].get("completes") or []
    texts = [moment.get("nudge_text") for moment in moments if moment["nudged"]]
    found = next((text for text in texts if text in OTHER_KINDS), None)
    return f"base: a message is a {found}, not a message of this design" if found else None


def check_moments(name: str, state: dict, base: dict) -> list[dict]:
    seat = base["record"]["seats"][0]
    moments = seat.get("completes")
    must(
        isinstance(moments, list) and len(moments) <= DESIGNS[state.get("design", 2)]["nudge"] + 1,
        f"{name}: the base record has no usable completes list",
    )
    for moment in moments:
        check_tokens("base", moment["tokens"])
    ends = [
        *moments,
        {"commands_run": seat["commands_run"], "at": seat["ended_at"], "tokens": seat["tokens"]},
    ]
    for before, after in pairwise(ends):
        grows = all(before["tokens"][key] <= after["tokens"][key] for key in TOKENS)
        grows = (
            grows
            and before["commands_run"] <= after["commands_run"]
            and before["at"] <= after["at"]
        )
        must(grows, f"{name}: the counts of the completes go down")
    check_texts(name, state, moments)
    check_nudges(name, state.get("design", 2), moments)
    usable(state.get("note") != FIRST_LOST, f"base: {FIRST_LOST}")
    return moments


def check_plugin(name: str, design: int, state: dict) -> None:
    text = state.get("plugin")
    if "plugin" not in state:
        must(
            design == 2 or "base" not in state, f"{name}: a design {design} unit has no plugin key"
        )
        return
    given = text if isinstance(text, str) else ""
    found = matched(PLUGIN, given, f"{name}: the plugin key has a wrong form")
    fits = int(found[1]) >= PLUGIN_FIRST_3 if design != 2 else int(found[1]) == PLUGIN_2
    must(fits, f"{name}: a design {design} unit ran on plugin v{found[1]}")

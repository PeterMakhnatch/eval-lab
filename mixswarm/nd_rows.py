import sys
from collections.abc import Iterable
from pathlib import Path

from mixswarm.nd_branches import branches_of, false_told, first_part, warnings_of
from mixswarm.nd_push import false_rows, lost_patch, push_unit
from mixswarm.nd_records import (
    bug_set,
    check_bug_order,
    check_measured,
    check_moments,
    check_name,
    check_options,
    check_patches,
    check_plugin,
    check_told,
    load_job,
    measured,
    other_message,
    replies_of,
)
from mixswarm.nd_rules import (
    ARMS_OF,
    BUGS,
    FIRST_RUN_3,
    JOB_NAME,
    LOG_LINE,
    LOG_LINES_MAX,
    MODEL_STEPS,
    MODELS,
    PUSH_MESSAGES,
    PUSH_PATCHES,
    RUNS_5,
    RUNS_6,
    SECOND_LOST,
    SECOND_NONE,
    STATE_KEYS,
    STEPS_OF,
    TRIES_MAX,
    UNIT_NAME,
    UNITS_MAX,
    Lost,
    matched,
    must,
    read_json,
    usable,
)


def early_facts(row: dict, state: dict, jobs: dict) -> tuple[dict | None, list[dict]]:
    good = {
        step: found for step, found in jobs.items() if found is not None and measured(step, found)
    }
    if "base" not in good or "grade" not in good:
        return None, []
    try:
        moments = check_moments(row["unit"], state, good["base"])
    except Lost:
        return None, []
    if not moments:
        return None, []
    return first_part(good["base"], good["grade"], moments), false_rows(row, good, moments)


def load_unit(place: Path, runs: Path) -> tuple[tuple[str, str, int], dict, dict, dict]:
    named = matched(UNIT_NAME, place.stem, f"{place.name} is not a unit file name")
    state = read_json(place)
    design = state.get("design", 2)
    must(
        type(design) is int and design in STEPS_OF,
        f"{place.name} has design {design}, expected 2, 3, 5 or 6",
    )
    must(
        (design == 6) == (place.parent.name == "nd-push"),
        f"{place.parent.name}/{place.name} has design {design}, which is not of this folder",
    )
    must(
        design != 6 or int(named[3]) in RUNS_6,
        f"{place.name} has design 6 but a run number that is not 7 or 8",
    )
    must(
        design != 5 or int(named[3]) in RUNS_5,
        f"{place.name} has design 5 but a run number that is not 5 or 6",
    )
    must(
        design != 3 or int(named[3]) >= FIRST_RUN_3,
        f"{place.name} has design 3 but a run number below {FIRST_RUN_3}",
    )
    spare = {"grade2"} if design == 5 and state.get("grade2") == SECOND_LOST else set()
    must(
        set(state)
        <= STATE_KEYS | set(STEPS_OF[design]) | spare | (PUSH_PATCHES if design == 6 else set()),
        f"{place.name} has unknown keys for design {design}",
    )
    check_plugin(place.stem, design, state)
    for key, value in state.items():
        if key == "design":
            continue
        text = isinstance(value, str) and bool(value)
        must(
            text or (value is None and key in {"patch", "patch2", *PUSH_PATCHES}),
            f"{place.name}: {key} has no usable value",
        )
    unit = (named[1], named[2], int(named[3]))
    names = {step: state[step] for step in STEPS_OF[design] if step in state}
    if names.get("grade2") in (SECOND_NONE, SECOND_LOST):
        del names["grade2"]
    if design == 6:
        names = {
            step: job
            for step, job in names.items()
            if step == "base" or not str(job).startswith(("none:", "lost:"))
        }
    must(
        "base" in names or not set(state) - {"design"},
        f"{place.stem}: the state file has steps but no base job",
    )
    for number in PUSH_MESSAGES[1:]:
        must(
            f"grade{number}" not in names or state.get(f"patch{number}"),
            f"{place.stem}: a grade{number} job without patch {number}",
        )
    return unit, state, names, {step: load_job(runs, job) for step, job in names.items()}


def fill_unit(
    row: dict, state: dict, jobs: dict, unit: tuple[str, str, int], tasks: set[str]
) -> None:
    for step, found in jobs.items():
        if found is not None:
            check_name(unit, step, found, tasks)
            check_options(row["design"], step, found)
            check_told(row["design"], step, found)
    row |= replies_of(jobs)
    check_patches(row["unit"], state, jobs)
    row["partner"], row["false_told"] = early_facts(row, state, jobs)
    other = other_message(jobs["base"]) if jobs.get("base") else None
    if other is not None:
        raise Lost(other)
    for step, found in jobs.items():
        if found is not None:
            check_measured(step, found)
    base = jobs.get("base")
    if base is None:
        return
    moments = check_moments(row["unit"], state, base)
    if not moments:
        row["state"] = "no first complete"
        row["note"] = "; ".join([state["note"], *warnings_of(row["design"], jobs, moments, [])])
        return
    lost = lost_patch(state, moments) if row["design"] == 6 else None
    if lost is not None:
        raise Lost(lost)
    if jobs.get("grade") is None:
        if state.get("grade2") == SECOND_LOST and row["design"] in (2, 3):
            row["state"], row["note"] = "lost", f"keep: {SECOND_LOST.split(': ')[1]}"
        return
    start = bug_set(jobs["grade"])
    whole, push_texts = True, []
    if row["design"] == 6:
        branches, whole, push_texts = push_unit(row, jobs, moments)
    else:
        branches = branches_of(row["design"], jobs, moments, start)
    row["first_complete"] = first_part(base, jobs["grade"], moments)
    row["branches"] = branches
    texts = [*push_texts, *warnings_of(row["design"], jobs, moments, start)]
    row["state"] = (
        "complete" if whole and set(branches) == set(ARMS_OF[row["design"]]) else "running"
    )
    if state.get("grade2") == SECOND_LOST and row["design"] in (2, 3):
        row["state"], texts = "lost", [f"keep: {SECOND_LOST.split(': ')[1]}", *texts]
    wrong = (
        false_told(row["design"], jobs, moments, start, row["bugs"]) if row["design"] != 2 else None
    )
    if wrong:
        row["state"], texts = "lost", [wrong, *texts]
    row["note"] = "; ".join(texts) or None


def unit_row(
    place: Path, runs: Path, lost_steps: dict, tasks: set[str], totals: dict
) -> tuple[dict, list[str], list[dict]]:
    unit, state, names, jobs = load_unit(place, runs)
    letter, task, run = unit
    row = {
        "unit": place.stem,
        "design": state.get("design", 2),
        "base_model": MODELS[letter],
        "task": task,
        "run": run,
        "bugs": BUGS.get(task, totals.get(task)),
        "state": "running",
        "first_complete": None,
        "branches": {},
        "note": None,
        "plugin": state.get("plugin"),
        "reply_limits": [],
        "stopped_replies": 0,
        "false_told": [],
        "partner": None,
    }
    try:
        fill_unit(row, state, jobs, unit, tasks)
        gone = [step for step in lost_steps.get(place.stem, ()) if step not in state]
        usable(not gone, f"{', '.join(gone)}: {TRIES_MAX} tries were not a measurement")
    except Lost as reason:
        row |= {"state": "lost", "first_complete": None, "branches": {}, "note": str(reason)}
        row.pop("push", None)
    return (
        row,
        list(names.values()),
        [
            found["record"]["seats"][0]
            for step, found in jobs.items()
            if found and step in MODEL_STEPS
        ],
    )


def lost_from_log(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    lines = path.read_text(errors="replace").splitlines()
    must(len(lines) <= LOG_LINES_MAX, f"{path} has too many lines")
    last = {}
    for line in lines:
        found = LOG_LINE.match(line)
        if found:
            last[found[1], found[2]] = int(found[3]) >= TRIES_MAX and found[4] != "counted"
    lost = {}
    for (unit, step), gone in last.items():
        if gone:
            lost.setdefault(unit, []).append(step)
    return lost


def jobs_named(state: Path, folders: tuple[str, ...]) -> set[str]:
    named = set()
    for folder in folders:
        places = sorted((state / folder).glob("*.json")) if (state / folder).is_dir() else []
        must(len(places) <= UNITS_MAX, f"more than {UNITS_MAX} files in {folder}")
        for place in places:
            named.update(
                value
                for value in read_json(place).values()
                if isinstance(value, str) and JOB_NAME.fullmatch(value)
            )
    return named


def own(owners: dict[str, str], jobs: Iterable[str], name: str) -> None:
    for job in jobs:
        must(job not in owners, f"{job} is named 2 times, in {owners.get(job)} and {name}")
        owners[job] = name


def rows_of(
    state: Path, runs: Path, version: int
) -> tuple[list[dict], list, set[str], dict[str, str]]:
    lost_steps = lost_from_log(state / "nextdollar.log")
    folders = ("nd", "nd-push") if version == 6 else ("nd",)
    places = [
        place
        for folder in folders
        if (state / folder).is_dir()
        for place in sorted((state / folder).glob("*.json"))
    ]
    must(
        len(places) <= UNITS_MAX and len({place.stem for place in places}) == len(places),
        "a unit has 2 state files, or there are too many",
    )
    named = [UNIT_NAME.fullmatch(place.stem) for place in places]
    tasks = {*BUGS, *(found[2] for found in named if found)}
    totals = check_bug_order(runs, tasks, jobs_named(state, (*folders, "nd-depth", "nd-repeat")))
    rows, owners, seats = [], {}, []
    for place in places:
        row, names, chats = unit_row(place, runs, lost_steps, tasks, totals)
        seats.append(chats)
        own(owners, names, place.stem)
        rows.append(row)
    absent = sorted(set(lost_steps) - {place.stem for place in places})
    for name in absent:
        print(
            f"warning: {name} has a lost base step and no unit file, so it is not in the table",
            file=sys.stderr,
        )
    return rows, seats, tasks, owners

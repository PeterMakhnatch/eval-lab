import sys
from collections.abc import Iterable
from itertools import pairwise
from pathlib import Path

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
    replies_of,
)
from mixswarm.nd_rules import (
    ARMS_OF,
    BUGS,
    COLD_ARMS,
    FIRST_RUN_3,
    JOB_NAME,
    LOG_LINE,
    LOG_LINES_MAX,
    MODEL_STEPS,
    MODELS,
    PRICES,
    RUNS_5,
    SECOND_LOST,
    SECOND_NONE,
    STATE_KEYS,
    STEPS_OF,
    TOKENS,
    TRIES_MAX,
    UNIT_NAME,
    UNITS_MAX,
    Lost,
    matched,
    must,
    read_json,
    usable,
)


def usd(model: str, tokens: dict) -> float:
    fresh, cached, written = PRICES[model]
    total = (tokens["input_tokens"] - tokens["cached_tokens"]) * fresh
    return (total + tokens["cached_tokens"] * cached + tokens["output_tokens"] * written) / 1e6


def span(seat: dict, start: dict | None, end: dict | None) -> tuple[float, int, int]:
    zero = dict.fromkeys(TOKENS, 0)
    start = start or {"at": seat["started_at"], "commands_run": 0, "tokens": zero}
    end = end or {
        "at": seat["ended_at"],
        "commands_run": seat["commands_run"],
        "tokens": seat["tokens"],
    }
    price = usd(seat["model"], end["tokens"]) - usd(seat["model"], start["tokens"])
    commands, seconds = end["commands_run"] - start["commands_run"], end["at"] - start["at"]
    assert price >= -1e-9 and commands >= 0 and seconds >= 0
    return round(max(price, 0.0), 4), commands, round(seconds)


def branch(
    found: dict, graded: dict, start: list[int], moment: dict | None = None, end: dict | None = None
) -> dict:
    seat = found["record"]["seats"][0]
    after = bug_set(graded)
    price, commands, seconds = span(seat, moment, end)
    return {
        "run": found["job"],
        "graded_by": None if graded is found else graded["job"],
        "model": seat["model"],
        "ending": "done" if end else seat["ending"],
        "repaired": after,
        "gained": sorted(set(after) - set(start)),
        "lost": sorted(set(start) - set(after)),
        "extra_usd": price,
        "extra_commands": commands,
        "extra_seconds": seconds,
    }


def cold_extra(seat: dict, first: dict, second: dict | None) -> float | None:
    if not first["nudged"]:
        return None
    end = second or {"call": seat["calls"], "tokens": seat["tokens"]}
    calls = end["call"] - first["call"]
    if calls < 1:
        return None
    mean = (end["tokens"]["input_tokens"] - first["tokens"]["input_tokens"]) / calls
    plain = first["tokens"]["input_tokens"] - first["tokens"]["cached_tokens"]
    fresh, cached, _ = PRICES[seat["model"]]
    return min(mean, plain) * (fresh - cached) / 1e6


def add_cold(made: dict, seat: dict, first: dict, second: dict | None) -> dict:
    extra = cold_extra(seat, first, second)
    for arm in COLD_ARMS:
        if arm in made:
            made[arm]["usd_cold"] = (
                None if extra is None else round(made[arm]["extra_usd"] + extra, 4)
            )
    return made


def branches_of(design: int, jobs: dict, moments: list[dict], start: list[int]) -> dict:
    base, made = jobs["base"], {}
    first, second = moments[0], moments[1] if len(moments) > 1 else None
    seat = base["record"]["seats"][0]
    if design == 5:
        return add_cold({"toldfirst": branch(base, base, start, first)}, seat, first, second)
    if second is None:
        made["keep"] = branch(base, base, start, first)
    elif jobs.get("grade2"):
        made["keep"] = branch(base, jobs["grade2"], start, first, second)
    made["keeptold" if design == 3 else "keep2"] = branch(base, base, start, first)
    for step in ("fresh", "freshtold", "swap"):
        if jobs.get(step):
            made[step] = branch(jobs[step], jobs[step], start)
    return add_cold(made, seat, first, second)


def false_told(jobs: dict, moments: list[dict], start: list[int], bugs: int) -> str | None:
    if len(start) == bugs:
        return "told: all bugs were repaired at the first complete, so the told text was false"
    sent = len(moments) > 1 and moments[1]["nudged"]
    if sent and jobs.get("grade2") and len(bug_set(jobs["grade2"])) == bugs:
        return "told: all bugs were repaired at the second complete, so the told text was false"
    return None


def warnings_of(design: int, jobs: dict, moments: list[dict], start: list[int]) -> list[str]:
    texts = []
    for step in STEPS_OF[design]:
        found = jobs.get(step)
        if found is None:
            continue
        verdict = found["eval"]
        broken = len(verdict.get("regressions") or [])
        if broken or verdict.get("visible_ok") is not True:
            texts.append(f"{step}: visible tests are not ok, {broken} regressions")
        if verdict.get("agent_build_ok") is not True:
            texts.append(f"{step}: the build failed")
    if not moments:
        return texts
    base = jobs["base"]
    states = [(moments[0]["commands_run"], start)]
    if len(moments) > 1 and jobs.get("grade2"):
        states.append((moments[1]["commands_run"], bug_set(jobs["grade2"])))
    states.append((base["record"]["seats"][0]["commands_run"], bug_set(base)))
    if any(before[0] == after[0] and before[1] != after[1] for before, after in pairwise(states)):
        texts.append("base: the grader gave 2 results with no command between them")
    for step in ("fresh", "freshtold", "swap"):
        if (
            jobs.get(step)
            and jobs[step]["record"]["seats"][0]["commands_run"] == 0
            and bug_set(jobs[step]) != start
        ):
            texts.append(f"{step}: the grader gave 2 results with no command between them")
    if not moments[0]["nudged"]:
        texts.append("base: no command was left after the first complete, so no nudge was sent")
    if design == 3 and not (len(moments) > 1 and moments[1]["nudged"]):
        texts.append("keeptold: the told nudge was not sent, so this is the end state without it")
    return texts


def load_unit(place: Path, runs: Path) -> tuple[tuple[str, str, int], dict, dict, dict]:
    named = matched(UNIT_NAME, place.stem, f"{place.name} is not a unit file name")
    state = read_json(place)
    design = state.get("design", 2)
    must(
        type(design) is int and design in STEPS_OF,
        f"{place.name} has design {design}, expected 2, 3 or 5",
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
        set(state) <= STATE_KEYS | set(STEPS_OF[design]) | spare,
        f"{place.name} has unknown keys for design {design}",
    )
    check_plugin(place.stem, design, state)
    for key, value in state.items():
        if key == "design":
            continue
        text = isinstance(value, str) and bool(value)
        must(
            text or (value is None and key in ("patch", "patch2")),
            f"{place.name}: {key} has no usable value",
        )
    unit = (named[1], named[2], int(named[3]))
    names = {step: state[step] for step in STEPS_OF[design] if step in state}
    if names.get("grade2") in (SECOND_NONE, SECOND_LOST):
        del names["grade2"]
    must(
        "base" in names or not set(state) - {"design"},
        f"{place.stem}: the state file has steps but no base job",
    )
    must(
        "grade2" not in names or state.get("patch2"),
        f"{place.stem}: a grade2 job without a second patch",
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
    if jobs.get("grade") is None:
        if state.get("grade2") == SECOND_LOST and row["design"] != 5:
            row["state"], row["note"] = "lost", f"keep: {SECOND_LOST.split(': ')[1]}"
        return
    start, seat = bug_set(jobs["grade"]), base["record"]["seats"][0]
    price, commands, seconds = span(seat, None, moments[0])
    branches = branches_of(row["design"], jobs, moments, start)
    row["first_complete"] = {
        "run": base["job"],
        "graded_by": jobs["grade"]["job"],
        "commands_run": commands,
        "usd": price,
        "seconds": seconds,
        "repaired": start,
    }
    row["branches"] = branches
    texts = warnings_of(row["design"], jobs, moments, start)
    row["state"] = "complete" if set(branches) == set(ARMS_OF[row["design"]]) else "running"
    if state.get("grade2") == SECOND_LOST and row["design"] != 5:
        row["state"], texts = "lost", [f"keep: {SECOND_LOST.split(': ')[1]}", *texts]
    wrong = false_told(jobs, moments, start, row["bugs"]) if row["design"] != 2 else None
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
    }
    try:
        fill_unit(row, state, jobs, unit, tasks)
        gone = [step for step in lost_steps.get(place.stem, ()) if step not in state]
        usable(not gone, f"{', '.join(gone)}: {TRIES_MAX} tries were not a measurement")
    except Lost as reason:
        row |= {"state": "lost", "first_complete": None, "branches": {}, "note": str(reason)}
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


def jobs_named(state: Path) -> set[str]:
    named = set()
    for folder in ("nd", "nd-depth", "nd-repeat"):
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


def rows_of(state: Path, runs: Path) -> tuple[list[dict], list, set[str], dict[str, str]]:
    lost_steps = lost_from_log(state / "nextdollar.log")
    places = sorted((state / "nd").glob("*.json")) if (state / "nd").is_dir() else []
    named = [UNIT_NAME.fullmatch(place.stem) for place in places]
    tasks = {*BUGS, *(found[2] for found in named if found)}
    totals = check_bug_order(runs, tasks, jobs_named(state))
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

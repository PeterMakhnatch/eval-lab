from itertools import pairwise

from mixswarm.nd_branches import add_cold, branch, cold_extra, span
from mixswarm.nd_records import bug_set, other_message
from mixswarm.nd_rules import PUSH_MESSAGES, STEPS_OF, TOLD_DESIGNS, Lost


def push_states(
    state: dict, jobs: dict, moments: list[dict]
) -> tuple[list[tuple[str, dict, dict | None]], bool, str | None]:
    base = jobs["base"]
    found = [("complete 1", jobs["grade"], moments[0])]
    for number, moment in enumerate(moments[1:], 2):
        last = number == len(moments) and not moment["nudged"]
        text = state.get(f"grade{number}") or ""
        graded = (
            base
            if number > len(PUSH_MESSAGES) or (last and text.startswith("lost:"))
            else jobs.get(f"grade{number}")
        )
        if graded is None:
            return (
                found,
                False,
                f"push: complete {number} has no saved patch" if text.startswith("lost:") else None,
            )
        found.append((f"complete {number}", graded, moment))
    if moments[-1]["nudged"]:
        found.append(("end", base, None))
    return found, True, None


def push_rows(
    jobs: dict, moments: list[dict], states: list[tuple[str, dict, dict | None]], bugs: int
) -> list[dict]:
    seat, first, rows, wrong = (
        jobs["base"]["record"]["seats"][0],
        set(bug_set(jobs["grade"])),
        [],
        False,
    )
    for message, ((_, graded_before, start), (name, graded, end)) in enumerate(pairwise(states), 1):
        assert start is not None
        before, after = set(bug_set(graded_before)), set(bug_set(graded))
        price, commands, seconds = span(seat, start, end)
        extra = cold_extra(seat, start, end)
        told_true = len(before) < bugs
        wrong = wrong or not told_true
        rows.append(
            {
                "message": message,
                "at": name,
                "graded_by": None if graded is jobs["base"] else graded["job"],
                "ending": "done" if end else seat["ending"],
                "repaired": sorted(after),
                "gained": sorted(after - before),
                "lost": sorted(before - after),
                "gained_from_first": sorted(after - first),
                "lost_from_first": sorted(first - after),
                "usd": price,
                "usd_cold": None if extra is None else round(price + extra, 4),
                "commands": commands,
                "seconds": seconds,
                "told_true": told_true,
                "told_false": wrong,
            }
        )
    return rows


def patch_noise(jobs: dict, moments: list[dict]) -> list[str]:
    marks = [
        (moment["commands_run"], jobs[step]["record"]["options"]["start_patch"]["sha256"])
        for step, moment in zip(STEPS_OF[6][1:], moments, strict=False)
        if jobs.get(step)
    ]
    differs = any(
        before[0] == after[0] and before[1] != after[1] for before, after in pairwise(marks)
    )
    return (
        ["push: 2 completes with no command between them have different patches"] if differs else []
    )


def push_unit(
    row: dict, state: dict, jobs: dict, moments: list[dict]
) -> tuple[dict, bool, list[str]]:
    states, whole, problem = push_states(state, jobs, moments)
    if problem is not None:
        raise Lost(problem)
    row["push"] = push_rows(jobs, moments, states, row["bugs"])
    first_wrong = next((part["message"] for part in row["push"] if part["told_false"]), None)
    seat, branches = jobs["base"]["record"]["seats"][0], {}
    if len(states) > 1:
        name, graded, end = states[1]
        branches["toldfirst"] = branch(
            jobs["base"], graded, bug_set(jobs["grade"]), moments[0], end
        )
    elif whole:
        branches["toldfirst"] = branch(
            jobs["base"], jobs["base"], bug_set(jobs["grade"]), moments[0]
        )
    texts = (
        [
            f"push: the told text of message {first_wrong} was false,"
            f" so this step and the later steps are in no sum"
        ]
        if first_wrong and first_wrong > 1
        else []
    )
    texts.extend(patch_noise(jobs, moments))
    return (
        add_cold(branches, seat, moments[0], moments[1] if len(moments) > 1 else None),
        whole,
        texts,
    )


def false_rows(row: dict, state: dict, jobs: dict, moments: list[dict]) -> list[dict]:
    design, bugs, seat = row["design"], row["bugs"], jobs["base"]["record"]["seats"][0]
    if design not in TOLD_DESIGNS or other_message(jobs["base"]):
        return []
    if design == 6:
        return [
            {
                "unit": row["unit"],
                "design": 6,
                "message": part["message"],
                "told_true": part["told_true"],
                "bugs": bugs,
                "repaired_before": len(part["repaired"]) - len(part["gained"]) + len(part["lost"]),
                "repaired_after": len(part["repaired"]),
                "repairs_lost": len(part["lost"]),
                "usd": part["usd"],
                "commands": part["commands"],
                "seconds": part["seconds"],
            }
            for part in push_rows(jobs, moments, push_states(state, jobs, moments)[0], bugs)
            if part["told_false"]
        ]
    place = 1 if design == 3 else 0
    before = jobs.get("grade2" if design == 3 else "grade")
    if (
        len(moments) <= place
        or not moments[place]["nudged"]
        or before is None
        or len(bug_set(before)) < bugs
    ):
        return []
    after = bug_set(jobs["base"])
    price, commands, seconds = span(seat, moments[place], None)
    return [
        {
            "unit": row["unit"],
            "design": design,
            "message": place + 1,
            "told_true": False,
            "bugs": bugs,
            "repaired_before": bugs,
            "repaired_after": len(after),
            "repairs_lost": bugs - len(after),
            "usd": price,
            "commands": commands,
            "seconds": seconds,
        }
    ]

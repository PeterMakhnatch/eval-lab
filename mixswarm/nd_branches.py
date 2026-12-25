from itertools import pairwise

from mixswarm.nd_records import bug_set
from mixswarm.nd_rules import COLD_ARMS, PRICES, STEPS_OF, TOKENS, TOLD_UNSENT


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
    before = (
        first["tokens"]["input_tokens"]
        - first["tokens"]["cached_tokens"]
        + first["tokens"]["output_tokens"]
    )
    if before == 0:
        return None
    fresh, cached, _ = PRICES[seat["model"]]
    return min(mean, before) * (fresh - cached) / 1e6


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


def false_told(
    design: int, jobs: dict, moments: list[dict], start: list[int], bugs: int
) -> str | None:
    if len(start) == bugs:
        return "told: all bugs were repaired at the first complete, so the told text was false"
    sent = design == 3 and len(moments) > 1 and moments[1]["nudged"]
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
    for number, moment in enumerate(moments[1:], 2):
        if jobs.get(f"grade{number}"):
            states.append((moment["commands_run"], bug_set(jobs[f"grade{number}"])))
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
        texts.append(TOLD_UNSENT)
    return texts


def first_part(base: dict, grade: dict, moments: list[dict]) -> dict:
    price, commands, seconds = span(base["record"]["seats"][0], None, moments[0])
    return {
        "run": base["job"],
        "graded_by": grade["job"],
        "commands_run": commands,
        "usd": price,
        "seconds": seconds,
        "repaired": bug_set(grade),
    }

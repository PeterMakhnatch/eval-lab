import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from mixswarm import nd_lane
from mixswarm.nd_lane import OTHER, Lane, LaneError, Unit
from mixswarm.nd_run import RECORD

STEPS = {
    2: ("base", "grade", "grade2", "fresh", "swap"),
    3: ("base", "grade", "grade2", "fresh", "freshtold", "swap"),
    5: ("base", "grade"),
    6: ("base", "grade", "grade2", "grade3", "grade4", "grade5"),
}
RUNS = {2: (1, 2), 3: (3, 4), 5: (5, 6), 6: (7, 8)}
FOLDERS = {2: "nd", 3: "nd", 5: "nd", 6: "nd-push"}
PLUGIN_TOLD = 10
BASE_OPTIONS = ("steps_max", "budget", "reply_seconds", "blocks", "extra_blocks")
GRADES = {
    "grade": "patch",
    "grade2": "patch2",
    "grade3": "patch3",
    "grade4": "patch4",
    "grade5": "patch5",
}
LATER = (3, 4, 5)
NO_COMPLETE = "the chat ended before a first complete"
FIRST_LOST = "the first complete has no saved patch"
SECOND_NONE = "none: the chat has no second complete"
SECOND_LOST = "lost: the second complete has no saved patch"


@dataclass(frozen=True)
class Plan:
    plugin: str
    design: int = 2
    steps_max: int = 200
    budget: str = "hidden"
    nudge: int = 2
    reply_seconds: int = 300
    blocks: int = 5
    extra_blocks: str = "told"

    def __post_init__(self) -> None:
        assert self.design in STEPS and 1 <= self.nudge <= 5
        assert self.budget in ("told", "hidden") and self.extra_blocks in ("told", "silent")
        told = self.nudge == 2 and int(self.plugin[1:]) >= PLUGIN_TOLD
        assert self.design == 2 or told, "designs 3, 5 and 6 need nudge 2 and plugin v10"

    def nudges(self) -> list[str]:
        if self.design in (5, 6):
            return ["1" if self.design == 5 else "5", "--nudge-told", "1"]
        return [str(self.nudge), *(["--nudge-told", "2"] if self.design == 3 else [])]


def words_of(step: str, unit: Unit, state: dict, plan: Plan) -> list[str]:
    letter, task, run = unit
    common = ["--queue", "off", "--plugin", plan.plugin, "--task", task, "--run", str(run)]
    if step in GRADES:
        return ["G", *common, "--steps-max", "5", "--start-patch", state[GRADES[step]]]
    asked = ["--steps-max", str(plan.steps_max), "--budget", plan.budget, "--strip-tags", "on"]
    asked += ["--reply-seconds", str(plan.reply_seconds), "--snapshots", "on"]
    asked += ["--blocks", str(plan.blocks), "--extra-blocks", plan.extra_blocks]
    if step == "base":
        return [letter, *common, *asked, "--nudge", *plan.nudges()]
    assert step in ("fresh", "freshtold", "swap")
    seat = OTHER[letter] if step == "swap" else letter
    earlier = ["--earlier", "told"] if step == "freshtold" else []
    return [seat, *common, *asked, "--start-patch", state["patch"], *earlier]


def patch_of(trial: str, number: int) -> str | None:
    found = Path(trial, "agent", f"swarm-complete-a0-{number}.patch")
    return str(found) if found.is_file() else None


def after_base(state: dict, row: dict, plan: Plan, mark: str) -> None:
    state["patch"], state["patch2"] = (patch_of(row["trial"], number) for number in (1, 2))
    state["plugin"] = mark
    if plan.design != 2:
        state["design"] = plan.design
    said = len(row["chats"][0].get("completes") or [])
    if state["patch"] is None:
        state["note"] = FIRST_LOST if said else NO_COMPLETE
    elif said >= 2 and state["patch2"] is None:
        state["grade2"] = SECOND_LOST
    if plan.design == 6 and state["patch"] is not None:
        for number in LATER:
            patch = state[f"patch{number}"] = patch_of(row["trial"], number)
            if said >= number and patch is None:
                state[f"grade{number}"] = f"lost: complete number {number} has no saved patch"


def absent(step: str) -> str:
    assert step in GRADES and step != "grade"
    return SECOND_NONE if step == "grade2" else f"none: the chat has no complete number {step[5:]}"


def plan_of_base(lane: Lane, state: dict, plugin: str, design: int) -> Plan:
    job = state.get("base")
    found = sorted((lane.places.jobs / str(job)).glob(f"*/{RECORD}"))
    if len(found) != 1:
        raise LaneError(f"no record of the base job {job}: its chat options are not known")
    try:
        options = json.loads(found[0].read_text())["options"]
        values = {name: options[name] for name in BASE_OPTIONS}
        assert options["strip_tags"] is True and options["snapshots"] is True
        return Plan(plugin, design, **values)
    except (ValueError, KeyError, AssertionError) as error:
        text = f"{type(error).__name__} {error}"
        raise LaneError(f"the record of {job} has no usable chat options: {text}") from None


def run_unit(lane: Lane, plan: Plan, unit: Unit) -> bool:
    place = lane.places.home / FOLDERS[plan.design] / f"{nd_lane.name_of(unit)}.json"
    state, mark = nd_lane.read_state(place), lane.places.plugin_mark(plan.plugin)
    if state and state.get("design", 2) != plan.design:
        raise LaneError(f"{place.name} is of another design")
    if state.get("plugin", mark) != mark:
        raise LaneError(f"{place.name} ran with another plugin")
    for step in STEPS[plan.design]:
        if state.get(step) or state.get("note"):
            continue
        if step in GRADES and not state.get(GRADES[step]):
            state[step] = absent(step)
            nd_lane.save_state(place, state)
            continue
        row = lane.run_step(unit, step, words_of(step, unit, state, plan))
        if row is None:
            return True
        state[step] = nd_lane.job_of(row)
        if step == "base":
            after_base(state, row, plan, mark)
        nd_lane.save_state(place, state)
    return False


def parser_of() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_units")
    nd_lane.add_options(parser)
    parser.add_argument("--plugin", required=True)
    parser.add_argument("--design", type=int, choices=tuple(STEPS), required=True)
    parser.add_argument("--steps-max", type=int, default=200)
    parser.add_argument("--budget", choices=("told", "hidden"), default="hidden")
    parser.add_argument("--nudge", type=int, default=2)
    parser.add_argument("--reply-seconds", type=int, choices=(90, 300), default=300)
    return parser


def main(argv: list[str]) -> int:
    parser = parser_of()
    options = parser.parse_args(argv)
    values = ("plugin", "design", "steps_max", "budget", "nudge", "reply_seconds")
    plan = Plan(**{name: getattr(options, name) for name in values})
    units = nd_lane.read_units(options.units_file)
    runs = RUNS[plan.design]
    if not all(unit[2] in runs for unit in units):
        parser.error(f"design {plan.design} has run numbers {runs}")
    lane = nd_lane.lane_of(options)
    lane.start_line(
        f"next dollar starts: {len(units)} units from {options.units_file.name}, {plan}"
    )
    folder = FOLDERS[plan.design]
    return lane.run_units("next dollar", folder, units, lambda unit: run_unit(lane, plan, unit))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

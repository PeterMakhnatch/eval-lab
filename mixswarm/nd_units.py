import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from mixswarm import nd_lane
from mixswarm.nd_lane import OTHER, Lane, Unit

STEPS = {
    2: ("base", "grade", "grade2", "fresh", "swap"),
    3: ("base", "grade", "grade2", "fresh", "freshtold", "swap"),
    5: ("base", "grade"),
}
RUNS = {2: (1, 2), 3: (3, 4), 5: (5, 6)}
PLUGIN_TOLD = 10
GRADES = {"grade": "patch", "grade2": "patch2"}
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
    reply_seconds: int = 90

    def __post_init__(self) -> None:
        assert self.design in STEPS and 1 <= self.nudge <= 5
        told = self.nudge == 2 and int(self.plugin[1:]) >= PLUGIN_TOLD
        assert self.design == 2 or told, "designs 3 and 5 need nudge 2 and plugin v10 or later"

    def nudges(self) -> list[str]:
        if self.design == 5:
            return ["1", "--nudge-told", "1"]
        return [str(self.nudge), *(["--nudge-told", "2"] if self.design == 3 else [])]


def words_of(step: str, unit: Unit, state: dict, plan: Plan) -> list[str]:
    letter, task, run = unit
    common = ["--queue", "off", "--plugin", plan.plugin, "--task", task, "--run", str(run)]
    if step in GRADES:
        return ["G", *common, "--steps-max", "5", "--start-patch", state[GRADES[step]]]
    asked = ["--steps-max", str(plan.steps_max), "--budget", plan.budget, "--strip-tags", "on"]
    asked += ["--reply-seconds", str(plan.reply_seconds), "--snapshots", "on"]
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


def run_unit(lane: Lane, plan: Plan, unit: Unit) -> bool:
    place = lane.places.units / f"{nd_lane.name_of(unit)}.json"
    state, mark = nd_lane.read_state(place), lane.places.plugin_mark(plan.plugin)
    assert not state or state.get("design", 2) == plan.design, f"{place.name} is of another design"
    assert state.get("plugin", mark) == mark, f"{place.name} ran with another plugin"
    for step in STEPS[plan.design]:
        if state.get(step) or state.get("note"):
            continue
        if step == "grade2" and not state.get("patch2"):
            state[step] = SECOND_NONE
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
    parser.add_argument("--reply-seconds", type=int, choices=(90, 300), default=90)
    return parser


def main(argv: list[str]) -> int:
    options = parser_of().parse_args(argv)
    values = ("plugin", "design", "steps_max", "budget", "nudge", "reply_seconds")
    plan = Plan(**{name: getattr(options, name) for name in values})
    units = nd_lane.read_units(options.units_file)
    runs = RUNS[plan.design]
    assert all(unit[2] in runs for unit in units), f"design {plan.design} has run numbers {runs}"
    lane = nd_lane.lane_of(options)
    lane.places.units.mkdir(exist_ok=True)
    lane.log(
        f"next dollar starts: {len(units)} units from {options.units_file.name},"
        f" quota {lane.quota:.2f}, {plan}"
    )
    return lane.run_units("next dollar", units, lambda unit: run_unit(lane, plan, unit))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

import argparse
import sys
from pathlib import Path

from mixswarm import nd_lane
from mixswarm.nd_lane import Lane, Unit
from mixswarm.nd_units import Plan, words_of

STEPS = ("fresh2", "fresh3")
FIRST_PLUGIN = "v8"


def patch_of_job(jobs: Path, job: str) -> str | None:
    found = sorted((jobs / job).glob("*/agent/swarm-complete-a0-1.patch"))
    assert len(found) <= 1, f"{job} has {len(found)} first-complete patches"
    return str(found[0]) if found else None


def run_unit(lane: Lane, unit: Unit) -> bool:
    places, name = lane.places, nd_lane.name_of(unit)
    first = nd_lane.read_state(places.units / f"{name}.json")
    counted = isinstance(first.get("fresh"), str) and not first.get("note")
    assert counted, f"{name} has no counted fresh step"
    plugin = str(first.get("plugin", FIRST_PLUGIN)).split()[0]
    place, mark = places.home / "nd-depth" / f"{name}.json", places.plugin_mark(plugin)
    state = nd_lane.read_state(place) or {"plugin": mark}
    assert state["plugin"] == mark, f"{place.name} ran with another plugin"
    before, plan = first["fresh"], Plan(plugin, reply_seconds=300)
    for step in STEPS:
        if state.get("note"):
            break
        if state.get(step):
            before = state[step]
            continue
        patch = patch_of_job(places.jobs, before)
        if patch is None:
            state["note"] = f"{step}: the chat before it has no first complete"
        else:
            row = lane.run_step(unit, step, words_of("fresh", unit, {"patch": patch}, plan))
            if row is None:
                return True
            state[step] = before = nd_lane.job_of(row)
        nd_lane.save_state(place, state)
    return False


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_depth")
    nd_lane.add_options(parser)
    options = parser.parse_args(argv)
    units, lane = nd_lane.read_units(options.units_file), nd_lane.lane_of(options)
    (lane.places.home / "nd-depth").mkdir(exist_ok=True)
    lane.log(f"depth starts: {len(units)} units, quota {lane.quota:.2f}, steps {', '.join(STEPS)}")
    return lane.run_units("depth", units, lambda unit: run_unit(lane, unit))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

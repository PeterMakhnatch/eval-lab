import argparse
import sys
from pathlib import Path

from mixswarm import nd_lane
from mixswarm.nd_lane import Lane, Unit
from mixswarm.nd_units import Plan, words_of

STEPS = {"fresh_b": "fresh", "freshtold_b": "freshtold"}
NEEDED = ("grade", "fresh", "freshtold", "patch", "plugin")


def ready_state(place: Path) -> dict | None:
    first = nd_lane.read_state(place)
    counted = all(isinstance(first.get(step), str) for step in NEEDED)
    return first if first.get("design") == 3 and not first.get("note") and counted else None


def run_unit(lane: Lane, unit: Unit) -> bool:
    places, name = lane.places, nd_lane.name_of(unit)
    first = ready_state(places.units / f"{name}.json")
    if first is None:
        lane.log(f"[{name}] repeat skips the unit: no design 3 unit with both new chats yet")
        return False
    plugin = first["plugin"].split()[0]
    good = first["plugin"] == places.plugin_mark(plugin)
    assert good, f"{name} ran with another commit of {plugin}"
    place, plan = places.home / "nd-repeat" / f"{name}.json", Plan(plugin, 3, reply_seconds=300)
    state = nd_lane.read_state(place) or {"plugin": first["plugin"]}
    assert state["plugin"] == first["plugin"], f"{place.name} ran with another plugin"
    for step, arm in STEPS.items():
        if state.get(step):
            continue
        row = lane.run_step(unit, step, words_of(arm, unit, first, plan))
        if row is None:
            return True
        state[step] = nd_lane.job_of(row)
        nd_lane.save_state(place, state)
    return False


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_repeat")
    nd_lane.add_options(parser)
    options = parser.parse_args(argv)
    units, lane = nd_lane.read_units(options.units_file), nd_lane.lane_of(options)
    (lane.places.home / "nd-repeat").mkdir(exist_ok=True)
    lane.log(f"repeat starts: {len(units)} units, quota {lane.quota:.2f}, steps {', '.join(STEPS)}")
    return lane.run_units("repeat", units, lambda unit: run_unit(lane, unit))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

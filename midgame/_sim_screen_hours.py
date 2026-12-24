import json
import random
from datetime import datetime, timedelta

from midgame import screen, screen_listing, screen_sign
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import FakeServer
from midgame._sim_screen_ids import DyingServer, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_sign import EVERY, summary_of, wide_world
from midgame._sim_screen_world import SIGN, World

KEY = "job_limit_hours"
CHANGED = f"{KEY} is not the value that this screen started with"
BAD_VALUES = (None, 0, -1, 25, 1000, True, 3.0, "3", [])
LONG = timedelta(hours=4, minutes=30)
SLACK = timedelta(minutes=2)


class LongServer(FakeServer):
    def do_launch(self, job: str) -> None:
        super().do_launch(job)
        world = self.world
        if len(world.truth.launches) == 1:
            process = world.processes[job]
            process.end = process.begin + LONG
            late = max(process.trials, key=lambda trial: trial.end)
            late.end = process.end - timedelta(minutes=3)


def hours_of(result: Result, hours: int | None, signed: bool = False) -> World:
    world = wide_world(result, signed, 5)
    world.sign = SIGN if signed else None
    give(world, hours)
    return world


def give(world: World, hours: int | None) -> None:
    world.hours = 3 if hours is None else hours
    world.write_allowlist(**({} if hours is None else {KEY: hours}))


def check_limits(result: Result) -> None:
    rng = random.Random(f"midgame-hours/{result.seed}")
    for signed in (False, True):
        for hours in (None, 1, 3, 4, 5, rng.randint(6, 24), 24):
            world = hours_of(result, hours, signed)
            code, told = run_act(world, LongServer(world))
            result.require(
                "screen.hours", "the_screen_ends", code == screen.DONE, (hours, told[-200:])
            )
            if code != screen.DONE:
                continue
            limit, state = hours or 3, json.loads(world.files[world.places.state])
            stopped = timedelta(hours=limit) < LONG
            first = state["jobs"][0]
            ran = datetime.fromisoformat(first["ended"]) - datetime.fromisoformat(first["started"])
            wanted = min(timedelta(hours=limit), LONG)
            good = wanted <= ran <= wanted + SLACK
            good = good and first["timed_out"] == stopped
            good = good and (f"longer than {limit} hours, stop it" in told) == stopped
            case = (hours, signed, code, str(ran), first["timed_out"])
            result.require("screen.hours", "a_job_has_its_time", good, case)
            good = state.get(KEY) == hours and (KEY in state) == (hours is not None)
            result.require("screen.hours", "the_state_holds_the_limit", good, state.get(KEY))
            printed, line = (
                summary_of(world, FakeServer(world))[1],
                f"job time limit: {hours} hours\n",
            )
            good = all((line in text) == (hours is not None) for text in (f"{told}\n", printed))
            good = good and ("time limit" in told + printed) == (hours is not None)
            result.require("screen.hours", "the_summary_names_the_limit", good, printed[-200:])
            result.scenarios += 1


def check_refusals(result: Result) -> None:
    for value in BAD_VALUES:
        world = hours_of(result, None)
        world.write_allowlist(**{KEY: value})
        refused(result, world, "a_wrong_limit_is_refused", f"{KEY} is not usable", EVERY)
    for before, after in ((None, 6), (6, None), (6, 7), (3, None), (None, 3)):
        for kind in (FakeServer, DyingServer):
            world = hours_of(result, before)
            run_act(world, kind(world))
            give(world, after)
            refused(result, world, "a_changed_limit_is_refused", CHANGED, EVERY)
            result.scenarios += 1


def hours_world(result: Result) -> None:
    check_limits(result)
    check_refusals(result)


def hours_cases(result: Result) -> None:
    bugs = (
        ((screen, "HOURS_FROZEN", 5), "lives longer than its limit"),
        ((screen_listing, "changed_hours_problem", lambda *_: ""), "a_changed_limit_is_refused"),
        ((screen_listing, "hours_problem", lambda _: ""), "a_wrong_limit_is_refused"),
        ((screen_sign, "HOURS_MAX", 23), "the_screen_ends"),
    )
    for bug, wanted in bugs:
        planted, seen = Result(result.seed), set()
        for check in (check_limits, check_refusals):
            try:
                with patched(bug):
                    check(planted)
            except Exception as error:
                seen.add(f"{type(error).__name__}: {error}")
        seen |= {violation.invariant for violation in planted.violations}
        good = any(name == wanted or wanted in name for name in seen)
        result.require("screen.planted", "a_planted_bug_is_caught", good, (wanted, seen))

import json
import tempfile
from pathlib import Path
from typing import Any

from midgame import screen, screen_files, screen_listing, screen_rows
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import FakeServer
from midgame._sim_screen_files import chosen_tasks, counted_band, files_of, put, says_band, verdict
from midgame._sim_screen_ids import DyingServer, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_sign import BAND_TASKS, EVERY, summary_of, wide_world
from midgame._sim_screen_world import World

KEY = "agent_settings"
CHANGED = f"{KEY} is not the value that this screen started with"
TAGS = {True: {"strip_tags": True}, False: {"strip_tags": False}}
BOTH = {"first_request_check": True, "strip_tags": True}
BAD_VALUES = (None, {}, [], True, "strip_tags", {"strip_tags": 1}, {"strip_tags": None})
BAD_KEYS = (
    {"steps_max": True},
    {"strip_tags": True, "resume": True},
    {"strip": False},
    {"first_request_check": 1},
)
WRONG_CONFIG = "the job config has other bytes"


def agent_world(result: Result, options: dict | None) -> World:
    world = wide_world(result, False, BAND_TASKS)
    give(world, options)
    return world


def give(world: World, options: dict | None) -> None:
    world.agent = options or {}
    world.write_allowlist(**({} if options is None else {KEY: options}))


def check_configs(result: Result) -> None:
    for options in (None, *TAGS.values(), BOTH, {"first_request_check": True}):
        world = agent_world(result, options)
        code, told = run_act(world, FakeServer(world))
        kwargs = [config["agents"][0]["kwargs"] for config in world.truth.launches]
        good = code == screen.DONE and kwargs == [{"steps_max": 24, **(options or {})}] * len(
            kwargs
        )
        result.require(
            "screen.agent", "each_job_has_the_settings", good and bool(kwargs), kwargs[:2]
        )
        state = json.loads(world.files[world.places.state])
        line, held = f"agent settings: {json.dumps(options)}", state.get(KEY)
        good = held == options and (KEY in state) == (options is not None)
        result.require("screen.agent", "the_state_holds_the_settings", good, held)
        printed = summary_of(world, FakeServer(world))[1]
        good = [line in text for text in (told, printed)] == [options is not None] * 2
        good = good and (options is not None or "agent settings" not in told + printed)
        result.require("screen.agent", "the_summary_names_the_settings", good, printed[-300:])
        result.scenarios += 1


def check_refusals(result: Result) -> None:
    for value in (*BAD_VALUES, *BAD_KEYS):
        world = agent_world(result, None)
        world.write_allowlist(**{KEY: value})
        refused(result, world, "a_wrong_setting_is_refused", f"{KEY} is not usable", EVERY)
    changes = [(None, TAGS[True]), (TAGS[True], None), (TAGS[True], TAGS[False])]
    changes += [(TAGS[False], None), (BOTH, TAGS[True]), (TAGS[True], BOTH)]
    changes += [(BOTH, {**BOTH, "first_request_check": False})]
    for before, after in changes:
        for kind in (FakeServer, DyingServer):
            world = agent_world(result, before)
            run_act(world, kind(world))
            give(world, after)
            refused(result, world, "a_changed_agent_is_refused", CHANGED, EVERY)
            result.scenarios += 1


def check_readers(result: Result) -> None:
    worlds = agent_world(result, TAGS[True]), agent_world(result, None)
    for world in worlds:
        run_act(world, FakeServer(world))
    own, plain = map(files_of, worlds)
    rows = [json.loads(line) for line in (own["ledger"] or "").splitlines()]
    band = counted_band(rows)
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home = Path(raw).resolve()
        for files in (own, plain):
            folder = put(home, files)
            good = len(chosen_tasks(folder)[0]) == band > 0 and says_band(folder, band)
            result.require("screen.agent", "the_own_ledger_is_read", good, verdict(folder))
        for change, words in (
            ({"allowlist": plain["allowlist"]}, CHANGED),
            ({"state": plain["state"]}, CHANGED),
            ({"state": None}, f"shows their {KEY}"),
        ):
            folder = put(home, own | change)
            found, told = chosen_tasks(folder)
            code, printed = verdict(folder)
            good = not found and words in told and code == 1 and words in printed
            result.require("screen.agent", "another_agent_is_refused", good, (words, told))
            result.scenarios += 1


def agents_world(result: Result) -> None:
    check_configs(result)
    check_refusals(result)
    check_readers(result)


def forgets(agent: dict, _options: Any) -> dict:
    return agent


def gives_tags_only(agent: dict, options: Any) -> dict:
    kept = {key: value for key, value in (options or {}).items() if key == "strip_tags"}
    return {**agent, "kwargs": agent["kwargs"] | kept}


def agent_cases(result: Result) -> None:
    bugs = (
        ((screen_rows, "set_agent", forgets), WRONG_CONFIG),
        ((screen_rows, "set_agent", gives_tags_only), WRONG_CONFIG),
        ((screen_listing, "changed_agent_problem", lambda *_: ""), "a_changed_agent_is_refused"),
        ((screen_files, "changed_agent_problem", lambda *_: ""), "another_agent_is_refused"),
    )
    for bug, wanted in bugs:
        planted, seen = Result(result.seed), set()
        for check in (check_configs, check_refusals, check_readers):
            try:
                with patched(bug):
                    check(planted)
            except AssertionError as error:
                seen.add(str(error))
        seen |= {violation.invariant for violation in planted.violations}
        result.require("screen.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))

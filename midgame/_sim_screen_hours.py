import contextlib
import io
import json
import random
import re
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from midgame import screen, screen_files, screen_listing, screen_sign
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import FakeServer
from midgame._sim_screen_files import chosen_tasks, counted_band, files_of, put, says_band, verdict
from midgame._sim_screen_ids import DyingServer, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_sign import EVERY, RUNS, summary_of, wide_world
from midgame._sim_screen_world import SIGN, Trial, World
from midgame.screen_server import Places

SIGN_KEY, REAL_KEY = "verifier_start_sign", "count_real_commands"
KEY, OPTION = "job_limit_hours", "--job-hours"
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
            commands = RUNS if after is None else EVERY
            refused(result, world, "a_changed_limit_is_refused", CHANGED, commands)
            result.scenarios += 1


def told_main(argv: list[str]) -> tuple[int, str, list[Any]]:
    told, seen = io.StringIO(), []

    def keeps(_server: Any, places: Any, *_rest: object) -> int:
        seen.append(places)
        return 0

    with (
        patched((screen, "act", keeps)),
        contextlib.redirect_stdout(told),
        contextlib.redirect_stderr(told),
    ):
        try:
            code = screen.main(argv)
        except SystemExit as stop:
            code = int(stop.code or 0)
    return code, told.getvalue(), seen


def check_command(result: Result) -> None:
    require = result.require
    for words, wanted in ((["run"], None), (["run", OPTION, "6"], 6), ([OPTION, "24", "run"], 24)):
        code, told, seen = told_main(words)
        good = code == 0 and [places.job_hours for places in seen] == [wanted]
        require("screen.hours", "the_option_gives_the_limit", good, (words, told))
    for value in ("0", "25", "-1", "6.5", "six", ""):
        code, told, seen = told_main(["run", OPTION, value])
        require("screen.hours", "a_wrong_option_is_refused", code == 2 and not seen, (value, told))
    text = told_main(["--help"])[1].partition("\noptions:\n")[2].split("\n\n")[0]
    rows = [" ".join(row.split()) for row in re.split(r"\n(?=  -)", f"\n{text}")]
    found = [row for row in rows if re.search(r"\bjobs?\b", row.split(" ")[0].replace("-", " "))]
    units = {unit for unit in ("hour", "minute", "second") if unit in " ".join(found).lower()}
    good = len(found) == 1 and found[0].startswith(f"{OPTION} HOURS ") and units == {"hour"}
    require("screen.hours", "the_help_names_1_job_option", good, found)


def check_option(result: Result) -> None:
    for hours in (1, 4, 24):
        worlds = hours_of(result, hours), hours_of(result, None)
        worlds[1].places = replace(worlds[1].places, job_hours=hours)
        worlds[1].hours = hours
        for world in worlds:
            code, _ = run_act(world, LongServer(world))
            require_same = code == screen.DONE
            result.require("screen.hours", "the_screen_ends", require_same, (hours, code))
        same = [
            {name: text for name, text in world.files.items() if name != world.places.allowlist}
            for world in worlds
        ]
        good = same[0] == same[1]
        result.require("screen.hours", "the_option_is_the_key", good, hours)
        world = worlds[1]
        shown = summary_of(world, FakeServer(world))[1]
        world.places = replace(world.places, job_hours=None)
        good = shown == summary_of(world, FakeServer(world))[1] and f": {hours} hours" in shown
        result.require("screen.hours", "the_summary_reads_the_saved_limit", good, shown[-200:])
        refused(result, world, "a_changed_limit_is_refused", CHANGED, RUNS)
        world.places = replace(world.places, job_hours=hours + 1 if hours < 24 else 23)
        refused(result, world, "a_changed_limit_is_refused", CHANGED, EVERY)
        result.scenarios += 1
    world = hours_of(result, 6)
    world.places = replace(world.places, job_hours=7)
    refused(result, world, "2_limits_are_refused", f"{KEY} is 6, but {OPTION} is 7", EVERY)
    world.places = replace(world.places, job_hours=6)
    good = run_act(world, FakeServer(world))[0] == screen.DONE
    result.require("screen.hours", "2_equal_limits_are_1_limit", good)


def count_of_no_command(_trial: Trial) -> int:
    return 0


def check_finished(result: Result) -> None:
    keys: tuple[dict[str, Any], ...] = (
        {},
        {"agent_settings": {"strip_tags": True}},
        {"count_real_commands": True},
        {SIGN_KEY: SIGN},
    )
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        for given in keys:
            world = wide_world(result, SIGN_KEY in given, 5)
            world.sign = given.get(SIGN_KEY)
            world.agent, world.hours = given.get("agent_settings", {}), 6
            world.count_of = count_of_no_command if REAL_KEY in given else world.count_of
            world.write_allowlist(**given)
            world.places = replace(world.places, job_hours=6)
            code, _ = run_act(world, FakeServer(world))
            files = files_of(world)
            band = counted_band([json.loads(line) for line in (files["ledger"] or "").splitlines()])
            for hours, good_band in ((None, True), (6, True), (7, not given)):
                listing = json.loads(files["allowlist"] or "") | ({KEY: hours} if hours else {})
                home = Path(raw).resolve() / f"{len(given)}{[*given][:1]}{hours}"
                folder = put(home, files | {"allowlist": json.dumps(listing)})
                found, told = chosen_tasks(folder)
                case = (given, hours, code, len(found), band, told)
                read = says_band(folder, band) and told == "" and (len(found) == band or band < 5)
                good = read if good_band else CHANGED in told and CHANGED in verdict(folder)[1]
                result.require("screen.hours", "the_readers_take_the_saved_limit", good, case)
                result.scenarios += 1


def hours_world(result: Result) -> None:
    check_command(result)
    check_option(result)
    check_limits(result)
    check_refusals(result)
    check_finished(result)


def drops_the_option(home: str, allowlist: str, **_: object) -> Places:
    return Places(home, allowlist)


def hours_cases(result: Result) -> None:
    bugs = (
        ((screen, "HOURS_FROZEN", 5), "lives longer than its limit"),
        ((screen_listing, "changed_hours_problem", lambda *_: ""), "a_changed_limit_is_refused"),
        ((screen_listing, "hours_problem", lambda _: ""), "a_wrong_limit_is_refused"),
        ((screen_sign, "HOURS_MAX", 23), "the_screen_ends"),
        ((screen, "Places", drops_the_option), "the_option_gives_the_limit"),
        ((screen_listing, "option_problem", lambda *_: ""), "2_limits_are_refused"),
        (
            (screen_files, "for_reading", lambda listing: listing),
            "the_readers_take_the_saved_limit",
        ),
    )
    for bug, wanted in bugs:
        planted, seen = Result(result.seed), set()
        for check in (check_limits, check_refusals, check_command, check_option, check_finished):
            try:
                with patched(bug):
                    check(planted)
            except Exception as error:
                seen.add(f"{type(error).__name__}: {error}")
        seen |= {violation.invariant for violation in planted.violations}
        good = any(name == wanted or wanted in name for name in seen)
        result.require("screen.planted", "a_planted_bug_is_caught", good, (wanted, seen))

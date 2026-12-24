import json
import random
import sys
import tempfile
from functools import partial
from pathlib import Path

from midgame import screen, screen_files, screen_listing, screen_rows, supervisor_verdict
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import FakeServer
from midgame._sim_screen_files import (
    DIFFER,
    chosen_tasks,
    counted_band,
    files_of,
    put,
    says_band,
    verdict,
)
from midgame._sim_screen_ids import DyingServer, EndingServer, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_sign import BAND_TASKS, EVERY, summary_of, wide_world
from midgame._sim_screen_world import SIGN, Trial, World, plain_count

KEY = "count_real_commands"
RECORD = "/agent/midgame-record.json"
CHANGED = f"{KEY} is not the value that this screen started with"
ME = sys.modules[__name__]
BAD_VALUES = (None, 0, 1, "true", [], {})
REAL_MAX = 5
WRONG_COUNT = "row['commands'] == world.count_of(trial)"


def commands_of(path: str, seed: int, steps: int) -> list[str]:
    rng = random.Random(f"{seed}/{path}")
    real = rng.randint(0, min(REAL_MAX, steps))
    commands = ["ls"] * real + [""] * (steps - real)
    rng.shuffle(commands)
    return commands


class MixedServer(FakeServer):
    def read(self, path: str) -> str | None:
        text = super().read(path)
        if text is None or not path.endswith(RECORD):
            return text
        record = json.loads(text)
        commands = commands_of(path, len(self.world.tasks), len(record["steps"]))
        for step, command in zip(record["steps"], commands, strict=True):
            step["command"] = command
        return json.dumps(record)


class EndingMixedServer(MixedServer, EndingServer):
    pass


def count_world(result: Result, real: bool, sign: str | None = None) -> World:
    world = wide_world(result, False, BAND_TASKS)
    world.sign = sign
    set_key(world, real)
    return world


def set_key(world: World, real: bool | None) -> None:
    world.count_of = partial(true_count, world) if real else plain_count
    world.write_allowlist(**({} if real is None else {KEY: real}))


def rows_in(world: World) -> list[dict]:
    return [json.loads(line) for line in world.files[world.places.ledger].splitlines()]


def true_count(world: World, trial: Trial) -> int:
    path = f"{world.places.jobs}/{trial.job}/{trial.name}{RECORD}"
    return commands_of(path, len(world.tasks), trial.steps).count("ls")


def check_counts(result: Result) -> None:
    ledgers = {}
    for name, real, sign in (
        ("off", False, None),
        ("absent", None, None),
        ("on", True, None),
        ("signed", True, SIGN),
    ):
        world = count_world(result, bool(real), sign)
        set_key(world, real)
        code, told = run_act(world, MixedServer(world))
        rows = rows_in(world)
        wanted = {trial.name: world.count_of(trial) for trial in world.trials()}
        good = code == screen.DONE and {row["trial"]: row["commands"] for row in rows} == wanted
        result.require("screen.count", "each_run_has_its_count", good, (name, code, told[-200:]))
        band = "(0 tasks in band)" in told
        result.require("screen.count", "a_reply_without_a_command", band == bool(real), told[-300:])
        state = json.loads(world.files[world.places.state])
        good = state.get(KEY, False) is bool(real) and (KEY in state) == bool(real)
        result.require("screen.count", "the_state_holds_the_key", good, (name, sorted(state)))
        ledgers[name] = (world.files[world.places.ledger], world.files[world.places.state], told)
        result.scenarios += 1
    result.require("screen.count", "no_key_is_as_before", ledgers["off"] == ledgers["absent"])


def check_refusals(result: Result) -> None:
    for value in BAD_VALUES:
        world = count_world(result, True)
        world.write_allowlist(**{KEY: value})
        refused(result, world, "a_wrong_key_is_refused", f"{KEY} is not usable", EVERY)
    for before in (True, False):
        for kind in (MixedServer, DyingServer):
            world = count_world(result, before)
            run_act(world, kind(world))
            set_key(world, not before)
            refused(result, world, "a_changed_key_is_refused", CHANGED, EVERY)
            result.scenarios += 1


def check_stop(result: Result) -> None:
    world = count_world(result, True)
    stopped, _ = run_act(world, EndingMixedServer(world))
    kept = rows_in(world) if world.places.ledger in world.files else []
    state = json.loads(world.files[world.places.state])
    first = {trial.name for trial in world.trials() if trial.job == "screen-w01-a1"}
    good = (
        stopped is None and kept and first == {row["trial"] for row in kept} and state["jobs"] == []
    )
    code, told = run_act(world, MixedServer(world))
    rows, wanted = rows_in(world), {trial.name: world.count_of(trial) for trial in world.trials()}
    good = good and code == screen.DONE and rows[: len(kept)] == kept and len(rows) == len(wanted)
    good = good and {row["trial"]: row["commands"] for row in rows} == wanted
    case = (stopped, len(kept), code, told[-200:])
    result.require("screen.count", "a_stop_near_the_ledger", bool(good), case)
    result.scenarios += 1


def check_readers(result: Result, home: Path) -> None:
    on, off = count_world(result, True), count_world(result, False)
    for world in (on, off):
        run_act(world, MixedServer(world))
    own, other = files_of(on), files_of(off)
    code, printed = summary_of(on, MixedServer(on))
    good = code == screen.DONE and "commands: only the replies with a command that ran" in printed
    result.require("screen.count", "the_summary_tells_the_count", good, printed[-300:])
    folder = put(home, own)
    bands = [counted_band(rows_in(world)) for world in (on, off)]
    good = chosen_tasks(folder) == ([], "") and says_band(folder, bands[0]) and bands[1] > 0
    folder = put(home, other)
    good = good and len(chosen_tasks(folder)[0]) == bands[1] and says_band(folder, bands[1])
    result.require("screen.count", "the_own_ledger_is_read", good, (bands, verdict(folder)))
    for change, words in (
        ({"ledger": other["ledger"]}, DIFFER),
        ({"ledger": other["ledger"], "state": other["state"]}, CHANGED),
        ({"state": None}, f"shows their {KEY}"),
        ({"allowlist": other["allowlist"]}, CHANGED),
        ({"allowlist": json.dumps({"screen_order": on.tasks, "waves_of": 4})}, CHANGED),
    ):
        folder = put(home, own | change)
        band, told = chosen_tasks(folder)
        code, printed = verdict(folder)
        good = not band and words in told and code == 1 and words in printed
        result.require("screen.count", "another_count_is_refused", good, (words, told, printed))
        result.scenarios += 1


def counts_world(result: Result) -> None:
    check_counts(result)
    check_refusals(result)
    check_stop(result)
    check_files(result)


REAL_COUNT = screen_rows.count_commands


def check_files(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        check_readers(result, Path(raw).resolve())


class LateDyingServer(MixedServer, DyingServer):
    pass


def counts_replies(found: object, record: object, _real: bool) -> int | float | None:
    return REAL_COUNT(found, record, False)


def counts_always_real(found: object, record: object, _real: bool) -> int | float | None:
    return REAL_COUNT(found, record, True)


def count_cases(result: Result) -> None:
    bugs = (
        ((screen_rows, "count_commands", counts_replies), WRONG_COUNT),
        ((screen_rows, "count_commands", counts_always_real), WRONG_COUNT),
        ((screen_listing, "changed_count_problem", lambda *_: ""), "a_changed_key_is_refused"),
        ((screen_files, "changed_count_problem", lambda *_: ""), "another_count_is_refused"),
        ((ME, "EndingMixedServer", MixedServer), "a_stop_near_the_ledger"),
        ((ME, "EndingMixedServer", LateDyingServer), "a_stop_near_the_ledger"),
        ((supervisor_verdict, "main", lambda _: 0), "the_own_ledger_is_read"),
    )
    for bug, wanted in bugs:
        planted, seen = Result(result.seed), set()
        for check in (check_counts, check_refusals, check_stop, check_files):
            try:
                with patched(bug):
                    check(planted)
            except AssertionError as error:
                seen.add(str(error))
        seen |= {violation.invariant for violation in planted.violations}
        result.require("screen.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))

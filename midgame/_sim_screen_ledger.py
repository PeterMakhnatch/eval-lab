import itertools
import json
from collections.abc import Callable
from typing import Any

from midgame import screen, screen_listing
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import FakeServer, Killed
from midgame._sim_screen_dry import PartialDyingServer, RunlessServer, preview_of, run_dry
from midgame._sim_screen_ids import DyingServer, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_sign import (
    EVERY,
    UnwrittenServer,
    first_job,
    ledger_of,
    summary_of,
    wide_world,
)
from midgame._sim_screen_world import Trial, World

FIRST = "screen-w01-a1"
STEPS = tuple(itertools.product(("pending", "ledger", "close"), (False, True)))


def deaf_trial(world: World) -> Trial:
    trials = [trial for trial in world.processes[FIRST].trials if trial.task == world.tasks[0]]
    return min(trials, key=lambda trial: trial.name)


class StepServer(FakeServer):
    def __init__(self, world: World, deaf: bool, recorded: bool, step: str, after: bool):
        super().__init__(world)
        self.deaf, self.recorded, self.stop_step, self.after = deaf, recorded, step, after

    def read(self, path: str) -> str | None:
        if self.deaf and path.endswith("test-stdout.txt"):
            trial = deaf_trial(self.world)
            if f"/{FIRST}/{trial.name}/" in path:
                raise screen.ServerError(f"cannot read {path} in the simulation")
        return super().read(path)

    def step_of(self, path: str, text: str) -> str:
        if path == self.world.places.ledger:
            return "ledger"
        if path != self.world.places.state:
            return ""
        state = json.loads(text)
        pending = "pending_rows" in (state["current"] or {})
        return "pending" if pending else "close" if state["jobs"] else ""

    def write(self, path: str, text: str) -> None:
        step = self.step_of(path, text)
        if step == "ledger":
            deaf_trial(self.world).silent = "no file" if self.recorded else ""
        if step == self.stop_step and step and not self.after:
            raise Killed(f"before the {step}")
        super().write(path, text)
        if step == self.stop_step and step:
            raise Killed(f"after the {step}")


def check_harvests(result: Result) -> None:
    for (step, after), deaf in itertools.product(STEPS, (False, True)):
        world = wide_world(result, True, 0)
        kept = (step, after) != ("pending", False)
        recorded = deaf if kept else not deaf
        run_act(world, StepServer(world, deaf, recorded, step, after))
        state, files = json.loads(world.files[world.places.state]), dict(world.files)
        rows = (state["current"] or {}).get("pending_rows")
        good = (rows is not None) == ((step, after) in STEPS[1:5]) and len(
            world.truth.launches
        ) == 1
        good = good and summary_of(world, FakeServer(world))[0] == screen.DONE
        code, lines = run_dry(world, FakeServer(world))
        good = good and code == screen.DONE and world.files == files
        case = (step, after, deaf)
        result.require("screen.ledger", "a_stop_at_each_write_is_readable", good, case)
        code, told = run_act(world, StepServer(world, not deaf, recorded, "", False))
        text = first_job(world.files[world.places.ledger])
        found = [json.loads(line) for line in text.splitlines()]
        good = code == screen.DONE and sum(row["graded"] for row in found) == 32 - recorded
        good = good and len(found) == 32 and (rows is None or rows == found)
        jobs = json.loads(world.files[world.places.state])["jobs"]
        good = good and jobs[0]["ledger_sha256"] == screen_listing.rows_digest(found)
        good = good and not any("pending_rows" in job for job in jobs)
        result.require("screen.ledger", "the_first_saved_harvest_stays", good, (case, told[-300:]))
        names = [config["job_name"] for config in world.truth.launches]
        good = len(set(names)) == len(names) and (names[1] == "screen-w01-a2-n1") == recorded
        good = good and (not kept or json.loads(preview_of(lines)) == world.truth.launches[1])
        result.require("screen.ledger", "no_other_job_starts", good, (case, names))
        result.scenarios += 1


def check_changed_rows(result: Result) -> None:
    world = wide_world(result, True, 0)
    run_act(world, UnwrittenServer(world))
    state = json.loads(world.files[world.places.state])
    job = state["current"]
    rows = job["pending_rows"]
    changes: list[Any] = [
        *(None, 1, [], {}, [1], rows[1:], rows[::-1], [*rows, rows[0]]),
        [rows[0] | {"reward": 1.0}, *rows[1:]],
        [rows[0] | {"job": "another"}, *rows[1:]],
        [rows[0] | {"task": world.tasks[5]}, *rows[1:]],
        [rows[0] | {"reward": [1]}, *rows[1:]],
    ]
    broken = [job | {"pending_rows": change} for change in changes]
    broken += [{key: job[key] for key in job if key != left} for left in list(job)[-2:]]
    broken.append(job | {"ledger_sha256": []})
    for current in broken:
        world.files[world.places.state] = json.dumps(state | {"current": current})
        words = "is not readable"
        refused(result, world, "a_changed_pending_row_is_refused", words, EVERY)
        result.scenarios += 1


def check_schedule(result: Result) -> None:
    kinds = (DyingServer, PartialDyingServer, UnwrittenServer)
    for kind in kinds:
        world = wide_world(result, True, 0)
        run_act(world, kind(world))
        text = world.files[world.places.state]
        state = json.loads(text)
        job = {key: value for key, value in state["current"].items() if key != "pending_rows"}
        job.pop("ledger_sha256", None)
        for change in (
            {"tasks": job["tasks"][:-1]},
            {"tasks": job["tasks"][::-1]},
            {"tasks": world.tasks[4:8]},
            {"wave": 2},
            {"attempt": 3 - job["attempt"]},
            {"samples": job["samples"] + 1},
            {"name": f"{job['name']}-s2"},
            {"name": "screen-w02-a1"},
        ):
            world.files[world.places.state] = json.dumps(state | {"current": job | change})
            words = f"has a wrong {next(iter(change))}: the next job of this screen is"
            refused(result, world, "a_job_out_of_order_is_refused", words, EVERY)
            result.scenarios += 1
        for failed in ([], 1, {job["name"]: "1"}, {job["name"]: True}):
            world.files[world.places.state] = json.dumps(state | {"failed_starts": failed})
            refused(result, world, "wrong_start_counts_are_refused", "is not readable", EVERY)
        world.files[world.places.state] = text
        good = len(ledger_of(world)) > 0
        result.require("screen.ledger", "the_job_in_order_goes_on", good, kind.__name__)


def check_start_numbers(result: Result) -> None:
    for mark, starts in itertools.product(("-a1", "-a2"), (1, 2, 3)):
        world = wide_world(result, True, 0)
        run_act(world, RunlessServer(world, mark, starts))
        good = summary_of(world, FakeServer(world))[0] == screen.DONE
        good = good and run_dry(world, FakeServer(world))[0] == screen.DONE
        good = good and run_act(world, FakeServer(world))[0] == screen.DONE
        result.require("screen.ledger", "a_job_with_a_start_number_goes_on", good, (mark, starts))
        result.scenarios += 1


def ledger_world(result: Result) -> None:
    check_harvests(result)
    check_changed_rows(result)
    check_schedule(result)
    check_start_numbers(result)


Bug = tuple[Any, str, Any, Callable[[Result], None], str]


def check_ledger_bugs(result: Result) -> None:
    listing = screen_listing
    bugs: tuple[Bug, ...] = (
        (screen.Screen, "unwritten", lambda _: [], check_harvests, "wrong graded value"),
        (listing, "has_usable_rows", lambda _: True, check_changed_rows, "a_changed_pending_row"),
        (listing, "schedule_problem", lambda *_: "", check_schedule, "a_job_out_of_order"),
    )
    for target, name, bug, check, wanted in bugs:
        scratch = Result(result.seed)
        with patched((target, name, bug)):
            try:
                check(scratch)
            except Exception as error:
                text = f"{type(error).__name__}: {error}"
                scratch.require("screen.ledger", "crash", False, text)
        caught = [violation.format() for violation in scratch.violations]
        good = any(wanted in text for text in caught)
        result.require("screen.ledger", "a_planted_bug_is_caught", good, f"{wanted}: {caught[:2]}")


def measure_ledger(result: Result) -> None:
    check_ledger_bugs(result)

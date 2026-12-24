import contextlib
import json
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from midgame import criteria, moments, runs, screen, screen_files, screen_listing, screen_sign
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import FakeServer
from midgame._sim_screen_files import chosen_tasks, counted_band, files_of, put, verdict
from midgame._sim_screen_ids import DyingServer, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_sign import EVERY, summary_of, wide_world
from midgame._sim_screen_world import World
from midgame._sim_settings import CHANGED, SettingsTest, check_verdict, rows_of
from midgame.scores import numbers, task_sums
from midgame.supervisor_verdict import decide
from midgame.verdict import MOVES

KEY = "test_design"
WANTED = {"tasks": 12, "moments": 2, "runs": 6}
OTHER = {"tasks": 12, "moments": 3, "runs": 6}
SCREEN_CHANGED = f"{KEY} is not the value that this screen started with"
BAD_DESIGNS = (
    *(None, {}, [], 12, {"tasks": 12}, {**WANTED, "spare": 2}, {**WANTED, "tasks": 4}),
    *({**WANTED, "tasks": 41}, {**WANTED, "moments": 0}, {**WANTED, "moments": 9}),
    *({**WANTED, "runs": 5}, {**WANTED, "runs": 17}, {**WANTED, "runs": True}),
    *({**WANTED, "tasks": 12.0}, {"tasks": 40, "moments": 8, "runs": 16}),
)
SCREEN_BAND, TASKS_MOST, TASKS_LOST_MAX = 12, 40, 3


class DesignTest(SettingsTest):
    task_count, enough, band_wanted = 20, WANTED["tasks"], 13


def screen_design(tasks: int) -> dict[str, int]:
    return {"tasks": tasks, "moments": 2, "runs": 8}


def band_world(result: Result, design: dict | None) -> World:
    world = wide_world(result, False, SCREEN_BAND)
    give(world, design)
    return world


def give(world: World, design: dict | None) -> None:
    world.enough = design["tasks"] if design else 8
    world.write_allowlist(**({} if design is None else {KEY: design}))


def rows_in(world: World) -> list[dict]:
    return [json.loads(line) for line in world.files[world.places.ledger].splitlines()]


def check_screen(result: Result) -> None:
    whole = band_world(result, screen_design(9))
    world_size = len(whole.tasks)
    for tasks in (None, 5, 6, 9, world_size):
        design = None if tasks is None else screen_design(tasks)
        world = band_world(result, design)
        code, told = run_act(world, FakeServer(world))
        rows, enough = rows_in(world), tasks or 8
        waves = sorted({row["wave"] for row in rows})
        band = counted_band(rows)
        before = counted_band([row for row in rows if row["wave"] < waves[-1]])
        ended = band >= enough or len(waves) == world_size // 4
        good = code == screen.DONE and before < enough and ended
        result.require("screen.design", "the_screen_ends_with_its_tasks", good, (tasks, band))
        word = "go" if band >= (tasks or 5) else "stop"
        line = f"FINAL VERDICT: {word} ({band} tasks in band)"
        printed = summary_of(world, FakeServer(world))[1]
        good = line in told and line in printed
        good = good and (f"design of the test: {json.dumps(design)}" in printed) == bool(design)
        result.require("screen.design", "the_summary_names_the_design", good, printed[-300:])
        held = json.loads(world.files[world.places.state])
        good = held.get(KEY) == design and (KEY in held) == bool(design)
        result.require("screen.design", "the_state_holds_the_design", good, held.get(KEY))
        result.scenarios += 1


def check_refusals(result: Result) -> None:
    for value in BAD_DESIGNS:
        world = band_world(result, None)
        world.write_allowlist(**{KEY: value})
        refused(result, world, "a_wrong_design_is_refused", f"{KEY} is not usable", EVERY)
    for before, after in ((None, 6), (6, None), (6, 7)):
        for kind in (FakeServer, DyingServer):
            world = band_world(result, before and screen_design(before))
            run_act(world, kind(world))
            give(world, after and screen_design(after))
            refused(result, world, "a_changed_design_is_refused", SCREEN_CHANGED, EVERY)
            result.scenarios += 1


def check_readers(result: Result) -> None:
    own, plain = band_world(result, screen_design(6)), band_world(result, None)
    for world in (own, plain):
        run_act(world, FakeServer(world))
    files, other = files_of(own), files_of(plain)
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home = Path(raw).resolve()
        folder, band = put(home, files), counted_band(rows_in(own))
        good = len(chosen_tasks(folder)[0]) == band
        result.require("screen.design", "the_driver_reads_the_screen", good, band)
        folder = put(home, files | {"allowlist": other["allowlist"]})
        told, (code, printed) = chosen_tasks(folder)[1], verdict(folder)
        good = SCREEN_CHANGED in told and code == 1 and SCREEN_CHANGED in printed
        result.require("screen.design", "another_design_is_refused", good, (told, printed))
        result.scenarios += 1


def staying(test: DesignTest) -> int:
    table = json.loads((test.lab.home / "supervisor-test" / "gates.json").read_text())
    return sum("tokens" in row and row["tokens"][0] != "unmeasured" for row in table.values())


def check_bounds(result: Result) -> None:
    names = [f"task-{number:02d}" for number in range(TASKS_MOST)]
    for moments_each, count, wanted in ((8, 16, "a batch has 11520 runs"), (2, 16, "")):
        design = {"tasks": TASKS_MOST, "moments": moments_each, "runs": count}
        problem = screen_sign.design_problem(design, names)
        good = wanted in problem and bool(problem) == bool(wanted)
        result.require("screen.design", "a_large_batch_is_refused", good, (design, problem))


def check_jobs(test: DesignTest) -> None:
    sure, work, size = test.world.sure, test.lab.home / "supervisor-test", WANTED["tasks"]
    chosen = json.loads((work / "tasks.json").read_text())
    good = len(chosen["tasks"]) <= chosen["design_tasks"] == size
    stay = staying(test)
    good = good and stay >= size - TASKS_LOST_MAX
    sure("the_test_has_its_tasks", good and chosen["moments_per_task"] == 2, chosen)
    for batch in ("a", "b"):
        job = json.loads((test.lab.home / f"st-{batch}.json").read_text())
        good = job["n_samples"] == WANTED["runs"] and len(job["tasks"]) == stay * 3
        sure("each_batch_has_its_runs", good, (batch, job["n_samples"], len(job["tasks"])))
        first = [row for row in rows_of(test, batch) if row["job"] == f"st-{batch}"]
        sure("each_run_is_in_the_export", len(first) == stay * 3 * 2 * WANTED["runs"], len(first))


def check_reader(test: DesignTest) -> None:
    sure, data = test.world.sure, test.lab.home / "supervisor-test"
    design, found = moments.load_moments(data)
    good = design.moments == WANTED["tasks"] * WANTED["moments"]
    good = good and len(found) == staying(test) * WANTED["moments"]
    sure("the_reader_has_each_moment", good and design.plan is None, (design, len(found)))
    for move in MOVES:
        picks = {moment.name: move for moment in found}
        rates = [moment.rate("b", move) for moment in found]
        if None not in rates:
            whole = sum((rate or Fraction(0) for rate in rates), Fraction(0)) / len(rates)
            sums = numbers(task_sums(found, picks))
            sure("the_score_is_the_mean_rate", sums[0] == (whole, whole), (move, sums[0]))
    order, rows = tuple(test.lab.tasks), [json.loads(line) for line in test.whole.splitlines()]
    picks = {moment.name: "keep" for moment in found}
    items = decide(
        design, found, {"opus": picks}, {"rule": picks}, (order, rows), rows_of(test, "a")
    )
    states = [item.state for item in items]
    good = states[2:4] == ["unmeasured"] * 2 and "(limit 12)" in items[4].text
    line = criteria.final_line(items, design)
    good = good and line.startswith("VERDICT: none, the frozen plan has no limits")
    sure("a_new_design_has_no_old_limit", good, (states, line, items[4].text))


def check_test(result: Result) -> None:
    given: dict[str, Any] = {KEY: WANTED}
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = DesignTest(result, Path(raw).resolve() / "run", "plain", given)
        test.play()
        check_jobs(test)
        check_reader(test)
        check_verdict(test, given, "has no folder opus")
        for other in ({KEY: OTHER}, {}):
            check_verdict(test, other, SCREEN_CHANGED)
            test.refused(other, CHANGED, "a_changed_design_is_refused")
        result.scenarios += test.lab.runs


def design_world(result: Result) -> None:
    check_bounds(result)
    check_screen(result)
    check_refusals(result)
    check_readers(result)


def design_cases(result: Result) -> None:
    check_test(result)
    ends, plain = "the_screen_ends_with_its_tasks", (runs.IN_BAND_ENOUGH, runs.IN_BAND_GO)
    changed = "a_changed_design_is_refused"
    bugs = (
        ((screen_listing, "band_limits", lambda _: plain), design_world, ends),
        ((screen_sign, "BATCH_RUNS_MAX", 99_999), design_world, "a_large_batch_is_refused"),
        ((screen_listing, "changed_design_problem", lambda *_: ""), design_world, changed),
        (
            (screen_files, "changed_design_problem", lambda *_: ""),
            design_world,
            "another_design_is_refused",
        ),
        ((criteria, "band_limits", lambda _: plain), check_test, "a_new_design_has_no_old_limit"),
    )
    for bug, check, wanted in bugs:
        planted, seen = Result(result.seed), set()
        with patched(bug), contextlib.suppress(OSError, ValueError, KeyError):
            try:
                check(planted)
            except AssertionError as error:
                seen.add(str(error))
        seen |= {violation.invariant for violation in planted.violations}
        good = wanted in seen or (wanted == ends and any("tasks in band" in text for text in seen))
        result.require("design.planted", "a_planted_bug_is_caught", good, (wanted, seen))

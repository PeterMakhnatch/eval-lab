import json
import random
from datetime import timedelta
from typing import cast

from midgame import screen
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer
from midgame._sim_screen_dry import run_dry
from midgame._sim_screen_ids import calm_world
from midgame._sim_screen_world import START, World
from midgame.screen_server import Server

OTHER = "another harbor run of this home is alive"
WAITS = 29
MINUTES = (0, 1, 7, 28, 29, 35, 90)


def world_beside(result: Result, others: dict[str, int]) -> World:
    world = calm_world(result.seed * SEED_STEP, False)
    world.others = {job: START + timedelta(minutes=wait) for job, wait in others.items()}
    return world


def check_wait(result: Result, others: dict[str, int]) -> None:
    longest = max(others.values())
    world = world_beside(result, others)
    server = FakeServer(world)
    try:
        code, lines = run_dry(world, server, False)
    except AssertionError as error:
        result.require("screen.busy", "it_waits_for_each_run", False, (others, str(error)))
        return
    waits = [line for line in lines if line.startswith("wait ") and OTHER in line]
    started, case = bool(world.truth.launches), (others, code, len(waits), lines[-2:])
    if longest > WAITS:
        good = code == screen.BUSY and not started and len(waits) == WAITS
        good = good and lines[-1].startswith(f"EXIT 5: {OTHER}: ")
        result.require("screen.busy", "it_ends_as_busy", good, case)
    else:
        good = code == screen.DONE and started and len(waits) == longest
        result.require("screen.busy", "it_goes_on_after_the_run", good, case)
    result.scenarios += 1


def check_dry(result: Result) -> None:
    world = world_beside(result, {"st-a": 5, "pool-x": 9})
    files = world.files.copy()
    code, lines = run_dry(world, FakeServer(world))
    told = f"PROBLEM (exit code 5): {OTHER}: st-a, pool-x"
    good = code == screen.BUSY and told in lines and world.files == files
    result.require("screen.busy", "a_dry_run_shows_the_run", good, (code, lines[-4:]))


def check_own(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, False)
    server = FakeServer(world)
    empty = {"launched": ["screen-w01-a1"], "current": None}
    world.start_process({**first_config(world), "job_name": "screen-w01-a1"}, "")
    world.advance(5)
    tool = screen.Screen(cast(Server, server), world.places, None)
    tool.state = empty
    for others, wanted in (
        ({}, ["a harbor run of this tool is alive: screen-w01-a1"]),
        ({"st-b": 60}, ["a harbor run of this tool is alive: screen-w01-a1", f"{OTHER}: st-b"]),
    ):
        world.others = {job: START + timedelta(minutes=wait) for job, wait in others.items()}
        told = [text for code, text in tool.guard_problems() if code == screen.BUSY]
        result.require("screen.busy", "an_own_run_is_named_1_time", told == wanted, told)


def first_config(world: World) -> dict:
    listed = json.loads(world.files[world.places.allowlist])["screen_order"]
    job = screen.Job("screen-w01-a1", 1, 1, tuple(listed[:4]), 8)
    return screen.job_config(world.places, job)


def busy_world(result: Result) -> None:
    rng = random.Random(f"midgame-busy/{result.seed}")
    for wait in MINUTES:
        check_wait(result, {rng.choice(("st-a", "st-b", "pool-x")): wait})
    check_wait(result, {"st-a": rng.choice(MINUTES), "keep-n1": rng.choice(MINUTES)})
    check_dry(result)
    check_own(result)


def sees_own_only(server: Server, launched: list[str]) -> list[tuple[int, str]]:
    busy = [job for job in launched if server.alive(job)]
    return [(screen.BUSY, f"a harbor run of this tool is alive: {busy}")] if busy else []


def busy_cases(result: Result) -> None:
    planted = Result(result.seed)
    with patched((screen, "busy_problems", sees_own_only)):
        busy_world(planted)
    seen = {violation.invariant for violation in planted.violations}
    good = {"it_waits_for_each_run", "a_dry_run_shows_the_run"} <= seen
    result.require("screen.planted", "a_planted_bug_is_caught", good, seen)

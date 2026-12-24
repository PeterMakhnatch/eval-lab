import contextlib
import hashlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast

from midgame import screen
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer
from midgame._sim_screen_ids import DyingServer, calm_world, run_act
from midgame._sim_screen_world import HOME, START, World
from midgame.runs import next_job
from midgame.screen_server import Server, ServerError

NOTE = "NOTE: "


@dataclass(frozen=True)
class Case:
    mapped: bool
    dry: bool
    trouble: str
    broken: str
    told: tuple[int, ...]


CASES = (
    Case(False, True, "file", "memory", (2,)),
    Case(True, True, "file", "memory", (2,)),
    Case(False, True, "file", "stop", (2,)),
    Case(False, True, "file", "disk", (2,)),
    Case(True, True, "file", "images", (2,)),
    Case(True, True, "tag", "memory", (2,)),
    Case(False, True, "file", "last file", (2,)),
    Case(False, True, "file stop room", "memory", (2, 9, 3)),
    Case(False, True, "stop", "disk", (9,)),
    Case(True, False, "file", "images", (2,)),
    Case(True, False, "tag new", "state", (2,)),
    Case(True, False, "saved file", "images", (2,)),
    Case(False, False, "file", "last file", (2,)),
    Case(False, False, "room", "memory", (3,)),
    Case(True, False, "stop", "disk", (9,)),
    Case(False, True, "", "memory", ()),
    Case(False, False, "", "memory", ()),
)


class BrokenServer(FakeServer):
    def __init__(self, world: World, broken: str):
        super().__init__(world)
        self.broken = broken

    def fail(self, name: str) -> None:
        if self.broken == name:
            raise ServerError(f"cannot read the {name} in the simulation")

    def memory_mb(self) -> int:
        self.fail("memory")
        return super().memory_mb()

    def disk_mb(self) -> int:
        self.fail("disk")
        return super().disk_mb()

    def image_ids(self) -> dict[str, str]:
        self.fail("images")
        return super().image_ids()

    def write(self, path: str, text: str) -> None:
        if path == self.world.places.state:
            self.fail("state")
        super().write(path, text)

    def read(self, path: str) -> str | None:
        if path == self.world.places.stop:
            self.fail("stop")
        if path == f"{HOME}/tasks/{self.world.tasks[3]}/task.toml":
            self.fail("last file")
        return super().read(path)


def troubled_world(seed: int, mapped: bool, trouble: str) -> World:
    world = calm_world(seed * SEED_STEP, mapped)
    image = world.image_of(world.tasks[0])
    if "tag" in trouble:
        world.images.add(image)
        run_act(world, DyingServer(world))
        world.moved[image] = "sha256:other"
    if "saved" in trouble:
        run_act(world, DyingServer(world))
    if "new" in trouble:
        world.images.add(world.image_of(world.tasks[1]))
    if "file" in trouble:
        del world.files[f"{HOME}/tasks/{world.tasks[0]}/task.toml"]
    if "stop" in trouble:
        world.stop_at = START
    if "room" in trouble:
        world.low["disk"] = (START, START + timedelta(days=9))
    return world


def run_dry(world: World, server: FakeServer, dry: bool = True) -> tuple[int, list[str]]:
    code = screen.act(cast(Server, server), world.places, "run", dry, None)
    return code, "\n".join(server.output).splitlines()


def check_told(result: Result) -> None:
    for case in CASES:
        world = troubled_world(result.seed, case.mapped, case.trouble)
        code, lines = run_dry(world, BrokenServer(world, case.broken), case.dry)
        told = [line for line in lines if line.startswith("PROBLEM ")]
        heads = [f"PROBLEM (exit code {number}): " for number in case.told]
        good = code == screen.SERVER and lines[-1].startswith("EXIT 10: ")
        good = good and len(told) == len(heads)
        good = good and all(map(str.startswith, told, heads)) and not world.truth.launches
        result.require("screen.dry", "a_found_problem_is_told", good, (case, code, lines[-4:]))
        result.scenarios += 1


def notes_of(world: World) -> tuple[int, list[str], list[str]]:
    code, lines = run_dry(world, FakeServer(world))
    return code, [line for line in lines if line.startswith(NOTE)], lines


def check_notes(result: Result) -> None:
    for saved in (False, True):
        world = calm_world(result.seed * SEED_STEP, True)
        world.images |= {world.image_of(world.tasks[1]), f"{world.image_of(world.tasks[0])}x"}
        if saved:
            run_act(world, DyingServer(world))
        files = dict(world.files)
        code, notes, lines = notes_of(world)
        absent = [world.tasks[index] for index in (0, 2, 3)]
        wanted = [
            f"{NOTE}{task}: docker does not list {world.image_of(task)} here" for task in absent
        ]
        good = notes == wanted and code == screen.DONE and world.files == files
        good = good and lines[-1] == "nothing was started, all guards pass"
        result.require("screen.dry", "an_absent_image_is_a_note", good, (code, notes))
    code, told = run_act(world, FakeServer(world))
    good = code == screen.DONE and NOTE not in told and not notes_of(world)[1]
    result.require("screen.dry", "only_a_dry_run_has_notes", good, code)
    world = calm_world(result.seed * SEED_STEP, True)
    world.images |= {world.image_of(task) for task in world.tasks}
    result.require("screen.dry", "a_listed_image_has_no_note", not notes_of(world)[1])
    world = calm_world(result.seed * SEED_STEP, False)
    result.require("screen.dry", "no_note_without_a_map", not notes_of(world)[1])


def dry_digest(seed: int) -> str:
    seen: list[Any] = []
    for mapped in (False, True):
        moves = ("tag", "tag new") if mapped else ()
        for trouble in ("", "file", "stop", "room", "file stop room", *moves):
            for dry in (True, False):
                world = troubled_world(seed, mapped, trouble)
                code, lines = run_dry(world, FakeServer(world), dry)
                kept = [line for line in lines if not line.startswith(NOTE)]
                seen.append([mapped, trouble, dry, code, kept, world.files])
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()


def dry_world(result: Result) -> None:
    check_told(result)
    check_notes(result)


def tells_late(self: Any) -> int:
    self.load()
    left = self.undecided()
    wrong = self.setup_problems(left) + self.look_dry(left, next_job(self.tasks, self.rows))
    problems = [(screen.SETUP, text) for text in wrong] + self.guard_problems()
    self.tell(problems)
    return problems[0][0] if problems else screen.DONE


@contextlib.contextmanager
def tells_nothing(self: Any, problems: Sequence[Any]) -> Iterator[None]:
    yield


def notes_nothing(self: Any, tasks: tuple[str, ...], job: Any) -> list[str]:
    return self.look(tasks)[0]


def measure_dry(seed: int, result: Result) -> str:
    bugs = (
        ("dry_run", tells_late, check_told, "a_found_problem_is_told"),
        ("telling", tells_nothing, check_told, "a_found_problem_is_told"),
        ("look_dry", notes_nothing, check_notes, "an_absent_image_is_a_note"),
    )
    for name, bug, check, wanted in bugs:
        scratch = Result(seed)
        with patched((screen.Screen, name, bug)):
            check(scratch)
        good = any(violation.invariant == wanted for violation in scratch.violations)
        result.require("screen.dry", "a_planted_bug_is_caught", good, name)
    return dry_digest(seed)

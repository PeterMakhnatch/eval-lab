import contextlib
import hashlib
import itertools
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast

from midgame import screen
from midgame._sim_fakes import WEEKLY, Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer, Killed, expected_config
from midgame._sim_screen_ids import DyingServer, EndingServer, calm_world, run_act
from midgame._sim_screen_world import HOME, START, World
from midgame.processes import SEEN
from midgame.runs import next_job
from midgame.screen_server import Server, ServerError

NOTE = "NOTE: "
REAL_LOOK = screen.Screen.look_dry
REAL_GUARDS = screen.Screen.guard_problems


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


GUARD_CASES = (
    *(("disk memory", 2, broken, (3, 4)) for broken in ("stop", "disk", "memory")),
    *(("disk memory", 4, broken, (3, 4)) for broken in ("stop", "disk", "memory")),
    ("memory, disk 1 time", 3, "stop", (4,)),
    ("memory, disk 1 time", 3, "disk", (4,)),
    ("disk 1 time", 2, "memory", ()),
    ("disk 1 time", 2, "stop", (3,)),
    ("disk 1 time", 2, "disk", (3,)),
    ("1 time", 2, "state", ()),
    ("1 time", 2, "config", ()),
)
UNCHECKED = {"stop": (3, 4), "disk": (3, 4), "memory": (4,)}
OLD_MARK = "found in the poll before: "
LOST_RUNS = (0, 1, 1, 2)


class PartialServer(FakeServer):
    def do_launch(self, job: str) -> None:
        super().do_launch(job)
        left = dict(zip(self.world.tasks, LOST_RUNS, strict=False)) if "-a1" in job else {}
        for trial in self.world.processes[job].trials:
            if left.get(trial.task, 0) > 0:
                left[trial.task] -= 1
                trial.fault = "exception"


class PartialEndingServer(PartialServer, EndingServer):
    pass


class PartialStoppedServer(PartialServer):
    def write(self, path: str, text: str) -> None:
        super().write(path, text)
        if path == self.world.places.ledger:
            self.world.stop_at = self.world.clock


class PartialDyingServer(PartialServer):
    def launch(self, job: str) -> None:
        if "-a2" in job:
            raise Killed(job)
        super().launch(job)


class RunlessServer(PartialServer):
    def __init__(self, world: World, mark: str, starts: int):
        super().__init__(world)
        self.mark, self.starts = mark, starts

    def do_launch(self, job: str) -> None:
        if self.mark in job and self.starts == 0:
            raise Killed(job)
        super().do_launch(job)
        if self.mark in job:
            self.starts -= 1
            self.world.processes[job].trials = []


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
        if "/configs/" in path:
            self.fail("config")
        super().write(path, text)

    def read(self, path: str) -> str | None:
        if path == self.world.places.stop:
            self.fail("stop")
        if path == f"{HOME}/tasks/{self.world.tasks[3]}/task.toml":
            self.fail("last file")
        return super().read(path)


class LaterBrokenServer(BrokenServer):
    def __init__(self, world: World, broken: str, poll: int):
        super().__init__(world, broken)
        self.poll, self.polls = poll, 1

    def fail(self, name: str) -> None:
        if self.polls >= self.poll:
            super().fail(name)

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        self.polls += seconds == screen.GUARD_WAIT_SEC

    def disk_mb(self) -> int:
        free = super().disk_mb()
        return free if free >= 20480 else free - self.polls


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


def check_polls(result: Result) -> None:
    for trouble, poll, broken, wanted in GUARD_CASES:
        world = calm_world(result.seed * SEED_STEP, False)
        short, long = timedelta(seconds=30), timedelta(days=9)
        world.low["disk"] = (START, START + (short if "1 time" in trouble else long))
        if trouble != "disk 1 time":
            world.low["memory"] = (START, START + (short if trouble == "1 time" else long))
        server = LaterBrokenServer(world, broken, poll)
        code, lines = run_dry(world, server, False)
        told = [line for line in lines if line.startswith("PROBLEM ")]
        old = [number in UNCHECKED.get(broken, ()) for number in wanted]
        heads = [
            f"PROBLEM (exit code {number}): {OLD_MARK if marked else ''}"
            for number, marked in zip(wanted, old, strict=True)
        ]
        good = code == screen.SERVER and len(told) == len(heads) and server.polls == poll
        good = good and all(map(str.startswith, sorted(told), heads))
        good = good and [OLD_MARK in line for line in sorted(told)] == old
        good = good and not world.truth.launches and lines[-1].startswith("EXIT 10: ")
        case = (trouble, poll, broken, code, lines[-5:])
        result.require("screen.dry", "the_last_poll_is_told_1_time", good, case)
        if broken == "memory" and told:
            newest = f"PROBLEM (exit code 3): {20479 - poll} MB of disk is free"
            result.require(
                "screen.dry", "the_newest_value_is_told", told[0].startswith(newest), case
            )
        result.scenarios += 1


def preview_of(lines: list[str]) -> str:
    text, mark = "\n".join(lines), "\nnext job file: "
    begin = text.index(mark) + len(mark)
    _, end = json.JSONDecoder().raw_decode(text, begin)
    return text[begin:end]


def check_retry(result: Result) -> None:
    kinds = (PartialEndingServer, PartialStoppedServer, PartialDyingServer)
    for kind, mapped in itertools.product(kinds, (True, False)):
        world = calm_world(result.seed * SEED_STEP, mapped)
        run_act(world, kind(world))
        world.stop_at = None
        world.images &= world.strangers
        files, tasks = dict(world.files), world.tasks[1:3]
        code, notes, lines = notes_of(world)
        wanted = [
            f"{NOTE}{task}: docker does not list {world.image_of(task)} here" for task in tasks
        ]
        good = notes == (wanted if mapped else []) and code == screen.DONE and world.files == files
        case = (kind.__name__, mapped, code, notes)
        result.require("screen.dry", "a_retry_has_its_own_notes", good, case)
        shown = preview_of(lines)
        good = shown == expected_config("screen-w01-a2-n1", tasks, 1)
        good = good and ("in progress: None" in lines) == (kind is not PartialDyingServer)
        result.require("screen.dry", "a_dry_run_shows_the_real_next_job", good, shown[:200])
        run_act(world, FakeServer(world))
        good = [json.loads(shown)] == world.truth.launches[1:2]
        result.require("screen.dry", "the_next_start_runs_the_shown_job", good, case)
        result.scenarios += 1


def check_failed_starts(result: Result) -> None:
    for mark, starts, mapped in itertools.product(("-a1", "-a2"), (1, 2, 3), (False, True)):
        world = calm_world(result.seed * SEED_STEP, mapped)
        code, _ = run_act(world, RunlessServer(world, mark, starts))
        before, files = len(world.truth.launches), dict(world.files)
        dry_code, lines = run_dry(world, FakeServer(world))
        tasks = world.tasks[:4] if mark == "-a1" else world.tasks[1:3]
        plain, runs = ("screen-w01-a1", 8) if mark == "-a1" else ("screen-w01-a2-n1", 1)
        shown = preview_of(lines)
        case = (mark, starts, mapped, code, shown[:120])
        good = shown == expected_config(f"{plain}-s{starts + 1}", tasks, runs)
        good = good and code == (screen.NO_START if starts == 3 else None)
        good = good and ("in progress: None" in lines) == (starts == 3)
        good = good and dry_code == screen.DONE and world.files == files
        result.require("screen.dry", "a_failed_start_changes_the_shown_name", good, case)
        run_act(world, FakeServer(world))
        good = [json.loads(shown)] == world.truth.launches[before : before + 1]
        result.require("screen.dry", "the_next_start_runs_the_shown_job", good, case)
        result.scenarios += 1


def notes_of(world: World) -> tuple[int, list[str], list[str]]:
    code, lines = run_dry(world, FakeServer(world))
    world.sure(lines.count(SEEN) == 1, "a dry run tells what the guard sees")
    return code, [line for line in lines if line.startswith(NOTE) and line != SEEN], lines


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
                kept = [line for line in lines if not line.startswith(NOTE) and WEEKLY not in line]
                seen.append([mapped, trouble, dry, code, kept, world.files])
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()


def dry_world(result: Result) -> None:
    check_told(result)
    check_polls(result)
    check_notes(result)
    check_retry(result)
    check_failed_starts(result)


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


def notes_no_retry(self: Any, tasks: tuple[str, ...], job: Any) -> list[str]:
    return REAL_LOOK(self, tasks, None if job and job.attempt == 2 else job)


def forgets_the_last_poll(self: Any, earlier: Sequence[Any] = ()) -> list[tuple[int, str]]:
    return REAL_GUARDS(self)


def tells_a_passed_check(self: Any, earlier: Sequence[Any] = ()) -> list[tuple[int, str]]:
    try:
        return REAL_GUARDS(self)
    except ServerError:
        self.tell([(code, f"{OLD_MARK}{text}") for code, text in earlier])
        raise


def check_names(result: Result) -> None:
    try:
        check_failed_starts(result)
    except Exception as error:
        result.require("screen.dry", "the_world_ends", False, f"{type(error).__name__}: {error}")


def names_the_first_start(self: Any) -> Any:
    return next_job(self.tasks, self.rows)


def measure_dry(seed: int, result: Result) -> str:
    bugs = (
        ("dry_run", tells_late, check_told, "a_found_problem_is_told"),
        ("telling", tells_nothing, check_told, "a_found_problem_is_told"),
        ("look_dry", notes_nothing, check_notes, "an_absent_image_is_a_note"),
        ("look_dry", notes_no_retry, check_retry, "a_retry_has_its_own_notes"),
        ("unfinished", screen.Screen.current, check_retry, "a_dry_run_shows_the_real_next_job"),
        ("guard_problems", forgets_the_last_poll, check_polls, "the_last_poll_is_told_1_time"),
        ("guard_problems", tells_a_passed_check, check_polls, "the_last_poll_is_told_1_time"),
        ("next_start", names_the_first_start, check_names, "a_failed_start_changes_the_shown_name"),
    )
    for name, bug, check, wanted in bugs:
        scratch = Result(seed)
        with patched((screen.Screen, name, bug)):
            check(scratch)
        good = any(violation.invariant == wanted for violation in scratch.violations)
        result.require("screen.dry", "a_planted_bug_is_caught", good, name)
    return dry_digest(seed)

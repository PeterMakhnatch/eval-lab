import contextlib
import hashlib
import io
import random
import subprocess
from collections.abc import Callable
from typing import Any, cast

from midgame import _sim_screen, screen
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer, check_remove, play
from midgame._sim_screen_world import HOME, World
from midgame.screen_images import BASE_TAG, IMAGE_NAME_MAX, is_image_name
from midgame.screen_server import Places, Server

CONFIG_ROUNDS = 10
BUG_ROUNDS = 5
GOOD_NAMES = (
    "alexgshaw/regex-log:20251031",
    "ghcr.io/lab_1/a.b__c--d/e:V1.0_x-y",
    f"lab/{'a' * (IMAGE_NAME_MAX - 6)}:1",
    f"lab/a:{'b' * 128}",
)
BAD_NAMES = (
    *("", "lab/a", "lab/a:", "a:1", "Lab/a:1", "lab/A:1", "lab//a:1", "/lab/a:1", "-lab/a:1"),
    *("lab/a:1\n", " lab/a:1", "lab/a:1 lab/b:1", "lab/a:.1", "lab/a:-1", "lab/a:*", "lab/*:1"),
    *("lab/../a:1", "lab/a-:1", "lab/a:1:2", "lab/a@sha256:1", "localhost:5000/lab/a:1"),
    *("docker.io/lab/a:1", "index.docker.io/lab/a:1", "library/python:3", "lab/\u0430:1"),
    *(f"lab/{'a' * (IMAGE_NAME_MAX - 5)}:1", f"lab/a:{'b' * 129}", None, 7, True, ["lab/a:1"]),
)

WRONG_CONFIGS = (
    'docker_image = "lab/b:1"\n',
    'docker_image = "{}x"\n',
    'docker_image = "lab/b:1"\n# "{}"\n',
    'docker_image = "{}"\ndocker_image = "lab/b:1"\n',
    '# docker_image = "{}"\n',
)


class RecordingServer(Server):
    def __init__(self) -> None:
        super().__init__(Places(HOME, ""))
        self.calls: list[tuple[str, ...]] = []

    def docker(self, *words: str) -> subprocess.CompletedProcess:
        self.calls.append(words)
        return subprocess.CompletedProcess(words, 0, "", "")


class StuckServer(FakeServer):
    def do_remove(self, name: str) -> bool:
        check_remove(self.world, name)
        return False


def wrong_maps(world: World, rng: random.Random) -> list[tuple[Any, str]]:
    named = world.named
    assert named is not None
    first, second = rng.sample(world.tasks, 2)
    less = {task: image for task, image in named.items() if task != first}
    return [
        *((value, "is not a map") for value in (None, [], "lab/a:1", 1)),
        ({}, "has no entry for"),
        (less, f"has no entry for {first}"),
        (less | {f"{first}-other": named[first]}, f"has no entry for {first}"),
        (named | {f"{first}-other": "lab/a:1"}, f"names '{first}-other', which is not in"),
        (named | {first: named[second]}, f"the same image {named[second]}"),
        *((named | {first: name}, f"no usable image name for {first}") for name in BAD_NAMES),
    ]


def refused(result: Result, world: World, invariant: str, words: str, commands: tuple) -> None:
    world.calm = True
    files, images = dict(world.files), set(world.images)
    launched = len(world.truth.launches)
    for command, dry in commands:
        server = FakeServer(world)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = screen.act(
                    cast(Server, server), world.places, command, dry, world.quota_since
                )
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require("screen.images", invariant, False, text)
            continue
        told = "\n".join(server.output)
        result.require("screen.images", invariant, code == screen.SETUP and words in told, told)
    same = world.files == files and world.images == images
    same = same and len(world.truth.launches) == launched
    result.require("screen.images", "a_refusal_changes_nothing", same, words)


def check_maps(result: Result) -> None:
    rng = random.Random(f"midgame-screen-images/{result.seed}")
    every = (("run", False), ("run", True), ("summary", False))
    for value, words in wrong_maps(World(result.seed, True), rng):
        world = World(result.seed, True)
        world.write_allowlist(base_images=value)
        refused(result, world, "a_wrong_map_is_refused", words, every)
        result.scenarios += 1
    good = all(is_image_name(name) for name in GOOD_NAMES)
    result.require("screen.images", "a_good_name_is_accepted", good, GOOD_NAMES)


def check_task_files(result: Result) -> None:
    for config in WRONG_CONFIGS:
        world = World(result.seed, True)
        task = world.tasks[-1]
        image = world.image_of(task)
        world.files[f"{HOME}/tasks/{task}/task.toml"] = config.format(image)
        words = f"{task}/task.toml does not name the image {image}"
        runs = (("run", False), ("run", True))
        refused(result, world, "a_task_with_another_image_is_refused", words, runs)
        result.scenarios += 1


def check_changed_map(result: Result) -> None:
    number, words = result.seed * SEED_STEP, "is not the map that this screen started with"
    for before, after in ((True, "other"), (True, "gone"), (False, "new")):
        world = play(number, before)
        fresh = {task: f"other-lab/new/{task}:1" for task in world.tasks}
        world.images |= set(fresh.values())
        world.named = None if after == "gone" else fresh
        world.write_allowlist()
        refused(result, world, "a_changed_map_is_refused", words, (("run", False), ("run", True)))
        result.scenarios += 1


def check_removal(result: Result) -> None:
    server, owned = RecordingServer(), frozenset(("lab/a:1", "lab/b:1"))
    for name in (
        "lab/a:2",
        "lab/ab:1",
        "lab/a",
        "midgame/a-ab12cd3:step-1",
        "alexgshaw/a:20251031",
    ):
        try:
            server.remove_image(name, owned)
            stopped = False
        except AssertionError:
            stopped = True
        good = stopped and not server.calls
        result.require("screen.images", "only_a_listed_image_can_go", good, name)
    done = server.remove_image("lab/a:1", owned)
    good = done and server.calls == [("image", "rm", "lab/a:1")]
    result.require("screen.images", "a_listed_image_goes", good, server.calls)


def image_world(result: Result) -> None:
    check_maps(result)
    check_task_files(result)
    check_changed_map(result)
    check_removal(result)


def mapped_rounds(result: Result) -> None:
    for turn in range(BUG_ROUNDS):
        try:
            play(result.seed * SEED_STEP + turn, True)
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require("screen.images", "mapped_images_only", False, text)
            return


def check_left(result: Result) -> None:
    for mapped in (True, False):
        left = 0
        for turn in range(BUG_ROUNDS):
            try:
                with patched((_sim_screen, "FakeServer", StuckServer)):
                    world = play(result.seed * SEED_STEP + turn, mapped)
            except Exception as error:
                text = f"{type(error).__name__}: {error}"
                result.require("screen.images", "a_left_image_is_named", False, text)
                return
            left += len(world.images - world.strangers)
            assert not world.truth.removed
            result.scenarios += 1
        result.require("screen.images", "images_are_left_in_this_world", left > 0, left)


def removes_neighbours(self: screen.Screen, task: str) -> bool:
    head = self.image(task).rsplit(":", 1)[0]
    found = [name for name in self.server.images() if name.startswith(head)]
    owned = frozenset(self.image(name) for name in self.tasks)
    return all([self.server.remove_image(name, owned) for name in found])


def removes_default_name(self: screen.Screen, task: str) -> bool:
    name, owned = f"alexgshaw/{task}:{BASE_TAG}", frozenset(map(self.image, self.tasks))
    return name not in self.server.images() or self.server.remove_image(name, owned)


def accepts(words: str) -> Callable[[Any, tuple[str, ...]], str]:
    real = screen.map_problem

    def problem(named: Any, tasks: tuple[str, ...]) -> str:
        text = real(named, tasks)
        return "" if words in text else text

    return problem


def check_bugs(result: Result) -> None:
    refusal, removal = "a_wrong_map_is_refused", "removed an image of another owner"
    bugs: tuple[tuple[Any, str, Any, Callable[[Result], None], str], ...] = (
        (screen.Screen, "clean_task", removes_neighbours, mapped_rounds, removal),
        (screen.Screen, "clean_task", removes_default_name, mapped_rounds, removal),
        (screen, "map_problem", accepts("has no entry"), check_maps, refusal),
        (screen, "map_problem", accepts("the same image"), check_maps, refusal),
        (screen, "map_problem", accepts("which is not in"), check_maps, refusal),
        (
            screen,
            "base_image",
            lambda task, _: f"alexgshaw/{task}:{BASE_TAG}",
            mapped_rounds,
            "unexpected exit code 2",
        ),
        (
            screen,
            "names_image",
            lambda *_: True,
            check_task_files,
            "a_task_with_another_image_is_refused",
        ),
    )
    for target, name, bug, check, wanted in bugs:
        scratch = Result(result.seed)
        with patched((target, name, bug)):
            try:
                check(scratch)
            except Exception as error:
                scratch.require("screen.bugs", "crash", False, f"{type(error).__name__}: {error}")
        caught = [violation.format() for violation in scratch.violations]
        good = any(wanted in text for text in caught)
        result.require("screen.bugs", "a_planted_bug_is_caught", good, f"{wanted}: {caught[:2]}")


def config_digest(seed: int) -> str:
    digest = hashlib.sha256()
    for turn in range(CONFIG_ROUNDS):
        world = play(seed * SEED_STEP + turn, False)
        for path in sorted(world.files):
            if "/configs/" in path:
                digest.update((path + world.files[path]).encode())
    return digest.hexdigest()


def measure_screen(seed: int, result: Result) -> dict[str, str]:
    mapped_rounds(result)
    check_left(result)
    check_bugs(result)
    return {"configs_without_a_map": config_digest(seed)}

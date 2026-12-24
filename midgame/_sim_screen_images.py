import contextlib
import io
import random
import subprocess
from collections.abc import Callable
from functools import partial
from typing import Any, cast

from midgame import screen
from midgame._sim_fakes import Result
from midgame._sim_screen import SEED_STEP, FakeServer, check_remove, play
from midgame._sim_screen_world import HOME, World
from midgame.screen_images import CONFIG_CHARS_MAX, IMAGE_NAME_MAX, is_image_name, names_image
from midgame.screen_server import Places, Server, ServerError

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
    *("lab/a:latest", "midgame/a-ab12cd3:step-1", "midgame/lab/a:1"),
    *(f"lab/{'a' * (IMAGE_NAME_MAX - 5)}:1", f"lab/a:{'b' * 129}", None, 7, True, ["lab/a:1"]),
)

GOOD_CONFIGS = (
    "[environment]\ndocker_image = 'lab/a:1'\n",
    '[environment]\ndocker_image="lab/a:1" # pinned\n[metadata]\ndocker_image = "lab/b:1"\n',
    'environment.docker_image = "lab/a:1"\n',
)
WRONG_CONFIGS = (
    '[environment]\ndocker_image = "lab/b:1"\n',
    '[environment]\ndocker_image = "{}x"\n',
    '[environment]\ndocker_image = "lab/b:1"\n# "{}"\n',
    '[environment]\ndocker_image = "{0}"\ndocker_image = "{0}"\n',
    '[environment]\n# docker_image = "{}"\n',
    '[environment]\ncpus = 1\n[metadata]\ndocker_image = "{}"\n',
    '[environment]\ndocker_image = "lab/b:1"\n[metadata]\ndocker_image = "{}"\n',
    'docker_image = "{}"\n',
    '[environment]\ndocker_image = ["{}"]\n',
    '[environment\ndocker_image = "{}"\n',
    'environment = 1\n# "{}"\n',
    '[environment]\ndocker_image = "{}"\n[metadata]\nnumber = ' + "9" * 5000 + "\n",
    '[environment]\ndocker_image = "{}"\n[metadata]\ndeep = ' + "[" * 800 + "]" * 800 + "\n",
    '[environment]\ndocker_image = "{}"\n' + "#" * CONFIG_CHARS_MAX + "\n",
)


class RecordingServer(Server):
    def __init__(self, answer: str = "") -> None:
        super().__init__(Places(HOME, ""))
        self.answer = answer
        self.calls: list[tuple[str, ...]] = []

    def docker(self, *words: str) -> subprocess.CompletedProcess:
        self.calls.append(words)
        return subprocess.CompletedProcess(words, 0, self.answer, "")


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
    named = {"a": "lab/a:1"}
    good = all(names_image(config, "lab/a:1", named) for config in GOOD_CONFIGS)
    result.require("screen.images", "a_good_task_file_is_accepted", good, GOOD_CONFIGS)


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
    every = (("run", False), ("run", True), ("summary", False))
    for before, after in ((True, "other"), (True, "gone"), (False, "new")):
        world = play(number, before)
        fresh = {task: f"other-lab/new/{task}:1" for task in world.tasks}
        world.images |= set(fresh.values())
        world.named = None if after == "gone" else fresh
        world.write_allowlist()
        told, commands = (words, every) if after != "gone" else ("is not readable", every[:2])
        refused(result, world, "a_changed_map_is_refused", told, commands)
        result.scenarios += 1


def is_refused(server: RecordingServer, remove: Callable[[], bool], kind: type[Exception]) -> bool:
    try:
        remove()
    except kind:
        return not server.calls
    return False


def check_removal(result: Result) -> None:
    server, owned = RecordingServer(), frozenset(("lab/a:1", "lab/b:1", "midgame/a:step-1"))
    strange = ("lab/a:2", "lab/ab:1", "lab/a", "midgame/a:step-1", "alexgshaw/a:20251031")
    for name in strange:
        good = is_refused(server, partial(server.remove_base_image, name, owned), ServerError)
        result.require("screen.images", "only_a_listed_image_can_go", good, name)
    done = server.remove_base_image("lab/a:1", owned)
    good = done and server.calls == [("image", "rm", "lab/a:1")]
    result.require("screen.images", "a_listed_image_goes", good, server.calls)


def check_old_removal(result: Result) -> None:
    server = RecordingServer()
    for name in ("lab/a:1", "alexgshaw/a:latest", "alexgshaw/a/b:20251031", "alexgshaw/A:20251031"):
        good = is_refused(server, partial(server.remove_image, name), AssertionError)
        result.require("screen.images", "the_old_removal_is_as_before", good, name)
    name = "alexgshaw/a..b:20251031"
    good = server.remove_image(name) and server.calls == [("image", "rm", name)]
    result.require("screen.images", "the_old_removal_is_as_before", good, name)


def check_id_list(result: Result) -> None:
    server = RecordingServer("lab/a:1 sha256:1\n<none>:<none> sha256:2\n")
    good = server.image_ids() == {"lab/a:1": "sha256:1", "<none>:<none>": "sha256:2"}
    result.require("screen.images", "each_image_has_its_id", good, server.answer)
    server = RecordingServer("lab/a:1\n")
    try:
        server.image_ids()
        good = False
    except ServerError:
        good = True
    result.require("screen.images", "a_list_without_ids_is_refused", good, server.answer)


def image_world(result: Result) -> None:
    check_maps(result)
    check_task_files(result)
    check_changed_map(result)
    check_removal(result)
    check_old_removal(result)
    check_id_list(result)

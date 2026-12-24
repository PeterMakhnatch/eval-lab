import contextlib
import hashlib
import io
import itertools
import json
from collections import Counter
from typing import cast

from midgame import _sim_screen_world, screen
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer, Killed, play
from midgame._sim_screen_images import refused
from midgame._sim_screen_world import HOME, World, recount
from midgame.screen_server import Server, ServerError

STATE_ROUNDS = 5
SHIFTS = 6
RUNS = (("run", False), ("run", True))


class DyingServer(FakeServer):
    def launch(self, job: str) -> None:
        raise Killed(job)


class EndingServer(FakeServer):
    def write(self, path: str, text: str) -> None:
        super().write(path, text)
        if path == self.world.places.ledger:
            raise Killed("the ledger is written, the state is not")


class MovingServer(FakeServer):
    def write(self, path: str, text: str) -> None:
        super().write(path, text)
        if path == self.world.places.ledger:
            for task, (label, _) in recount(self.world, text).items():
                if label in ("out", "unmeasured"):
                    name = self.world.image_of(task)
                    self.world.moved[name] = f"sha256:other-{name}"


class EmptyServer(FakeServer):
    def write(self, path: str, text: str) -> None:
        super().write(path, text)
        if path == self.world.places.ledger:
            for task, (label, _) in recount(self.world, text).items():
                if label in ("out", "unmeasured"):
                    self.world.images.discard(self.world.image_of(task))


class BlindServer(FakeServer):
    blind = False

    def do_launch(self, job: str) -> None:
        super().do_launch(job)
        self.blind = True

    def write(self, path: str, text: str) -> None:
        super().write(path, text)
        self.blind = self.blind and path != self.world.places.ledger

    def image_ids(self) -> dict[str, str]:
        if self.blind:
            raise ServerError("docker gives no answer in the simulation")
        return super().image_ids()


class LateMoveServer(FakeServer):
    def __init__(self, world: World):
        super().__init__(world)
        self.seen: Counter = Counter()

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        self.seen.update(self.world.images - self.world.strangers)
        old = [name for name, count in self.seen.items() if count > 2]
        self.world.moved |= {name: f"sha256:other-{name}" for name in old}


class NappingServer(FakeServer):
    def sleep(self, seconds: float) -> None:
        if seconds == screen.POLL_SEC:
            raise Killed("sleep")
        super().sleep(seconds)


class ShiftServer(FakeServer):
    def __init__(self, world: World, image: str, shift: int):
        super().__init__(world)
        self.image, self.shift, self.looks = image, shift, 0
        self.first: dict[str, str] = {}
        self.changed: set[str] = set()

    def image_ids(self) -> dict[str, str]:
        if self.looks == self.shift:
            self.world.moved[self.image] = "sha256:other"
        self.looks += self.image in self.world.images
        ids = super().image_ids()
        for name in self.world.images - self.world.strangers:
            if ids[name] != self.first.setdefault(name, ids[name]):
                self.changed.add(name)
        return ids

    def write(self, path: str, text: str) -> None:
        super().write(path, text)
        if path == self.world.places.ledger and self.image not in self.world.truth.removed:
            self.world.images.add(self.image)

    def do_launch(self, job: str) -> None:
        super().do_launch(job)
        config = json.loads(self.world.files[self.world.places.config(job)])
        images = {self.world.image_of(item["path"].rsplit("/", 1)[1]) for item in config["tasks"]}
        self.world.sure(not images & self.changed, "a job starts after a look saw a changed image")


def calm_world(seed: int, mapped: bool) -> World:
    world = World(seed, mapped)
    world.calm, world.quota_used, world.quota_step = True, 0.1, 0.0002
    return world


def run_act(world: World, server: FakeServer) -> tuple[int | None, str]:
    code = None
    with contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(Killed):
        code = screen.act(cast(Server, server), world.places, "run", False, None)
    return code, "\n".join(server.output)


def finished_images(world: World) -> list[str]:
    state = json.loads(world.files[world.places.state])
    return [world.image_of(task) for task in state["cleaned"]]


def check_moved_tags(result: Result) -> None:
    left = 0
    for turn in range(STATE_ROUNDS):
        world = calm_world(result.seed * SEED_STEP + turn, True)
        code, told = run_act(world, MovingServer(world))
        images = finished_images(world)
        lines = told.splitlines()
        named = all(lines.count(f"IMAGE LEFT: {name} changed since the start") for name in images)
        good = code == screen.DONE and named and set(images) <= world.images
        result.require("screen.ids", "a_moved_tag_stays", good, told[-200:])
        left += len(images)
        result.scenarios += 1
    result.require("screen.ids", "a_tag_moved_in_this_world", left > 0, left)


def check_absent(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    code, told = run_act(world, EmptyServer(world))
    said = all(
        told.count(f"{name} is absent, there is nothing to remove") == 1
        for name in finished_images(world)
    )
    good = code == screen.DONE and said and "IMAGE LEFT" not in told
    result.require("screen.ids", "an_absent_image_is_no_error", good, told[-200:])


def check_unknown_ids(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    code, told = run_act(world, BlindServer(world))
    state = json.loads(world.files[world.places.state])
    unknown = [world.image_of(task) for task in state["cleaned"] if task not in state["image_ids"]]
    good = code == screen.DONE and set(unknown) <= world.images
    good = good and all(
        f"IMAGE LEFT: {name} has no recorded image ID" in told.splitlines() for name in unknown
    )
    result.require("screen.ids", "an_image_without_an_id_stays", good, told[-200:])


def check_late_moves(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    try:
        code, told = run_act(world, LateMoveServer(world))
        good = code in (screen.DONE, screen.SETUP) and bool(world.moved)
    except AssertionError as error:
        good, told = False, str(error)
    result.require("screen.ids", "a_tag_moved_during_a_job_stays", good, told[-200:])


def check_shifts(result: Result) -> None:
    invariant, shifted = "the_first_seen_id_stays", 0
    for shift, late in itertools.product(range(1, SHIFTS + 1), (False, True)):
        world = calm_world(result.seed * SEED_STEP, True)
        image = world.image_of(world.tasks[-1 if late else 0])
        world.images |= set() if late else {image}
        server = ShiftServer(world, image, shift)
        try:
            code, told = run_act(world, server)
        except AssertionError as error:
            result.require("screen.ids", invariant, False, f"look {shift}, late {late}: {error}")
            continue
        state = json.loads(world.files[world.places.state])
        ids = {world.image_of(task): value for task, value in state["image_ids"].items()}
        good = code in (screen.DONE, screen.SETUP) and image in world.images | world.truth.removed
        good = good and all(server.first[name] == value for name, value in ids.items())
        unused = code == screen.DONE and world.tasks[-1 if late else 0] not in state["cleaned"]
        said = f"{image} changed since the start" in told
        good = good and (image not in server.changed or said or unused)
        result.require("screen.ids", invariant, good, f"look {shift}, late {late}: {told[-200:]}")
        shifted += image in server.changed
        result.scenarios += 1
    result.require("screen.ids", "a_look_saw_a_changed_id", shifted > 1, shifted)


def check_first_refusal(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    task = world.tasks[-1]
    world.images.add(world.image_of(task))
    path = f"{HOME}/tasks/{task}/task.toml"
    kept = world.files.pop(path)
    refused(result, world, "a_refused_start_saves_no_map", "task.toml is missing", RUNS)
    world.files[path] = kept
    code, told = run_act(world, FakeServer(world))
    result.require("screen.ids", "a_repaired_start_goes_on", code == screen.DONE, told[-200:])


def check_late_refusal(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    run_act(world, DyingServer(world))
    task = world.tasks[0]
    image = world.image_of(task)
    world.images.add(image)
    world.files[f"{HOME}/tasks/{task}/task.toml"] = ""
    code, told = run_act(world, FakeServer(world))
    state = json.loads(world.files[world.places.state])
    good = code == screen.SETUP and state["image_ids"] == {task: f"sha256:{image}"}
    result.require("screen.ids", "a_refusal_keeps_the_seen_ids", good, told[-200:])


def check_three_starts(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    first, second = world.image_of(world.tasks[0]), world.image_of(world.tasks[1])
    wanted = {world.tasks[0]: f"sha256:{first}"}
    world.images.add(first)
    world.stop_at = world.clock
    codes = [run_act(world, FakeServer(world))[0]]
    good = json.loads(world.files[world.places.state])["image_ids"] == wanted
    world.stop_at = None
    world.images.add(second)
    wanted[world.tasks[1]] = f"sha256:{second}"
    for moved in (first, second):
        world.moved = {moved: "sha256:other"}
        code, told = run_act(world, FakeServer(world))
        codes.append(code)
        good = good and f"{moved} changed since the start" in told
        good = good and json.loads(world.files[world.places.state])["image_ids"] == wanted
    good = good and codes == [screen.STOPPED, screen.SETUP, screen.SETUP]
    good = good and not world.truth.launches and {first, second} <= world.images
    result.require("screen.ids", "a_saved_map_keeps_each_seen_id", good, codes)


def check_corrected_map(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    right = world.named
    assert right is not None
    world.images |= set(right.values())
    task = world.tasks[0]
    world.write_allowlist(base_images=right | {task: "lab/wrong:1"})
    refused(result, world, "a_refused_start_saves_no_map", "does not name the image", RUNS)
    world.write_allowlist()
    code, told = run_act(world, FakeServer(world))
    result.require("screen.ids", "a_corrected_map_is_accepted", code == screen.DONE, told[-200:])


def check_wrong_cleaned(result: Result) -> None:
    for cleaned in ({"no-such-task": "x"}, [], {"no-such-task": True}):
        world = calm_world(result.seed * SEED_STEP, True)
        run_act(world, DyingServer(world))
        state = json.loads(world.files[world.places.state]) | {"cleaned": cleaned}
        world.files[world.places.state] = json.dumps(state)
        words = "the saved list of cleaned images is not readable"
        refused(result, world, "a_wrong_cleaned_list_is_refused", words, RUNS)


def check_ended_job(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, True)
    run_act(world, NappingServer(world))
    world.advance(3600 * 2)
    code, told = run_act(world, FakeServer(world))
    good = code == screen.DONE and "IMAGE LEFT" not in told
    result.require("screen.ids", "a_job_that_ended_alone_has_its_ids", good, told[-200:])


def check_saved_job(result: Result) -> None:
    for change in ("file", "tag", "none"):
        world = calm_world(result.seed * SEED_STEP, True)
        task = world.tasks[0]
        image = world.image_of(task)
        world.images.add(image)
        run_act(world, DyingServer(world))
        state = json.loads(world.files[world.places.state])
        good = state["current"] is not None and state["image_ids"] == {task: f"sha256:{image}"}
        result.require("screen.ids", "a_job_is_saved_with_its_image_ids", good, state)
        words = f"{image} changed since the start"
        if change == "file":
            config = '[environment]\ndocker_image = "lab/b:1"\n'
            world.files[f"{HOME}/tasks/{task}/task.toml"] = config
            words = f"{task}/task.toml does not name the image {image}"
        if change == "tag":
            world.moved[image] = "sha256:other"
        if change == "none":
            code, told = run_act(world, FakeServer(world))
            result.require("screen.ids", "a_saved_job_goes_on", code == screen.DONE, told[-200:])
            continue
        refused(result, world, "a_saved_job_is_checked_again", words, RUNS)
        result.scenarios += 1


def digest_of(world: World, told: str) -> str:
    seen = [told, world.files, sorted(world.images), sorted(world.truth.removed)]
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()


def check_old_state(seed: int, result: Result) -> dict[str, str]:
    world = calm_world(seed * SEED_STEP, False)
    run_act(world, DyingServer(world))
    state = world.files[world.places.state]
    code, told = run_act(world, FakeServer(world))
    result.require("screen.ids", "an_old_state_goes_on", code == screen.DONE, told[-200:])
    table = {"old_state": state, "old_state_continued": digest_of(world, told)}
    world = calm_world(seed * SEED_STEP, False)
    run_act(world, DyingServer(world))
    world.named = {task: world.image_of(task) for task in world.tasks}
    world.write_allowlist()
    words = "is not the map that this screen started with"
    refused(result, world, "an_old_state_refuses_a_map", words, (*RUNS, ("summary", False)))
    for extra in ("base_images", "image_ids"):
        world = calm_world(seed * SEED_STEP, False)
        world.files[world.places.state] = json.dumps(json.loads(state) | {extra: None})
        refused(result, world, "an_extra_key_is_refused_as_before", "is not readable", RUNS)
    world = calm_world(seed * SEED_STEP, False)
    run_act(world, DyingServer(world))
    cleaned = {"no-such-task": "x", **{task: "text" for task in world.tasks[:4]}}
    world.files[world.places.state] = json.dumps(json.loads(state) | {"cleaned": cleaned})
    code, told = run_act(world, FakeServer(world))
    result.require("screen.ids", "a_wrong_old_state_goes_on", code == screen.DONE, told[-200:])
    return table | {"old_state_with_wrong_cleaned": digest_of(world, told)}


def check_dotted_names(result: Result) -> None:
    names = tuple(f"{name}..b" for name in _sim_screen_world.NAMES)
    with patched((_sim_screen_world, "NAMES", names)):
        for turn in range(STATE_ROUNDS):
            try:
                play(result.seed * SEED_STEP + turn, False)
            except Exception as error:
                text = f"{type(error).__name__}: {error}"
                result.require("screen.ids", "a_dotted_name_is_as_before", False, text)
                return
            result.scenarios += 1


def id_world(result: Result) -> None:
    check_moved_tags(result)
    check_absent(result)
    check_saved_job(result)
    check_unknown_ids(result)
    check_late_moves(result)
    check_shifts(result)
    check_first_refusal(result)
    check_late_refusal(result)
    check_three_starts(result)
    check_corrected_map(result)
    check_wrong_cleaned(result)
    check_ended_job(result)

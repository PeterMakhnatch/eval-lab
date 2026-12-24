import contextlib
import hashlib
import io
import json
import re
from collections.abc import Callable
from typing import Any, cast

from midgame import _sim_screen, screen, screen_listing
from midgame._sim_fakes import WEEKLY, Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer, play
from midgame._sim_screen_dry import measure_dry
from midgame._sim_screen_files import measure_files
from midgame._sim_screen_ids import (
    check_dotted_names,
    check_moved_tags,
    check_old_state,
    check_saved_job,
    check_shifts,
    check_three_starts,
)
from midgame._sim_screen_images import (
    StuckServer,
    check_changed_map,
    check_maps,
    check_removal,
    check_task_files,
)
from midgame._sim_screen_ledger import measure_ledger
from midgame._sim_screen_sign import measure_sign
from midgame._sim_screen_world import World
from midgame.points import IMAGE_LINE
from midgame.screen_images import BASE_TAG
from midgame.screen_server import Server

CONFIG_ROUNDS = 10
BUG_ROUNDS = 5
CHANGED = "removed an image that changed since the start"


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
    owned = frozenset(map(self.image, self.tasks))
    return all([self.server.remove_base_image(name, owned) for name in found])


def removes_default_name(self: screen.Screen, task: str) -> bool:
    name, owned = f"alexgshaw/{task}:{BASE_TAG}", frozenset(map(self.image, self.tasks))
    return name not in self.server.images() or self.server.remove_base_image(name, owned)


def removes_all(self: Server, name: str, owned: frozenset[str]) -> bool:
    return self.docker("image", "rm", name).returncode == 0


def reads_a_line(config: str, image: str, named: Any) -> bool:
    lines = IMAGE_LINE.findall(config)
    return len(lines) == 1 and f'"{image}"' in lines[0]


def default_name(task: str, named: Any) -> str:
    return f"alexgshaw/{task}:{BASE_TAG}"


def looks_twice(self: screen.Screen, tasks: tuple[str, ...], problems: list[str]) -> list[str]:
    changed, _ = self.look(tasks)
    if not (problems or changed):
        self.keep_ids(self.look(tasks)[1])
    return changed


def forgets_seen_ids(self: screen.Screen, tasks: tuple[str, ...], problems: list[str]) -> list[str]:
    changed, fresh = self.look(tasks)
    if self.state["launched"] or not (problems or changed):
        self.keep_ids(fresh)
    return changed


def accepts(words: str) -> Callable[[Any, tuple[str, ...]], str]:
    real = screen_listing.map_problem

    def problem(named: Any, tasks: tuple[str, ...]) -> str:
        text = real(named, tasks)
        return "" if re.search(words, text) else text

    return problem


def check_bugs(result: Result) -> None:
    refusal, removal = "a_wrong_map_is_refused", "removed an image of another owner"
    task_file, tool = "a_task_with_another_image_is_refused", screen.Screen
    bugs: tuple[tuple[Any, str, Any, Callable[[Result], None], str], ...] = (
        (tool, "clean_mapped", removes_neighbours, mapped_rounds, removal),
        (tool, "clean_mapped", removes_default_name, mapped_rounds, removal),
        (screen_listing, "map_problem", accepts("has no entry"), check_maps, refusal),
        (screen_listing, "map_problem", accepts("the same image"), check_maps, refusal),
        (screen_listing, "map_problem", accepts("which is not in"), check_maps, refusal),
        (screen_listing, "map_problem", accepts("'midgame/"), check_maps, refusal),
        (screen_listing, "map_problem", accepts(":latest'"), check_maps, refusal),
        (screen, "base_image", default_name, mapped_rounds, "unexpected exit code 2"),
        (screen, "names_image", lambda *_: True, check_task_files, task_file),
        (screen, "names_image", reads_a_line, check_task_files, task_file),
        (screen, "left_reason", lambda *_: "", check_moved_tags, CHANGED),
        (tool, "recheck", lambda *_: None, check_saved_job, "a_saved_job_is_checked_again"),
        (tool, "check_images", looks_twice, check_shifts, "the_first_seen_id_stays"),
        (tool, "check_images", forgets_seen_ids, check_three_starts, CHANGED),
        (Server, "remove_base_image", removes_all, check_removal, "only_a_listed_image_can_go"),
        (
            screen_listing,
            "state_problem",
            lambda *_: "",
            check_changed_map,
            "a_changed_map_is_refused",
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


def round_digests(seed: int, mapped: bool) -> tuple[str, str]:
    configs, rounds = hashlib.sha256(), hashlib.sha256()
    for turn in range(CONFIG_ROUNDS):
        told: list[list[str]] = []

        class KeptServer(FakeServer):
            def __init__(self, world: World, told: list[list[str]] = told):
                super().__init__(world)
                told.append(self.output)

        with patched((_sim_screen, "FakeServer", KeptServer)):
            world = play(seed * SEED_STEP + turn, mapped)
        for path in sorted(world.files):
            if "/configs/" in path:
                configs.update((path + world.files[path]).encode())
        kept = [[line for line in lines if WEEKLY not in line] for lines in told]
        seen: list[Any] = [kept, world.files, sorted(world.images), sorted(world.truth.removed)]
        seen += [summary_of(world)] if mapped else []
        rounds.update(json.dumps(seen, sort_keys=True).encode())
    return configs.hexdigest(), rounds.hexdigest()


def summary_of(world: World) -> str:
    printed, server = io.StringIO(), cast(Server, FakeServer(world))
    with contextlib.redirect_stdout(printed):
        screen.act(server, world.places, "summary", False, None)
    return printed.getvalue()


def measure_screen(seed: int, result: Result) -> dict[str, str]:
    mapped_rounds(result)
    check_left(result)
    check_dotted_names(result)
    check_bugs(result)
    measure_sign(result)
    measure_ledger(result)
    measure_files(result)
    old_words = (screen_listing, "counts_words", lambda _: True)
    old_end = (screen.Screen, "last_blind", lambda _: "")
    old_launch = (screen.Screen, "check_config", lambda *_: None)
    with patched(old_words, (World, "words", True), old_end, old_launch):
        return recorded_rounds(seed, result)


def recorded_rounds(seed: int, result: Result) -> dict[str, str]:
    configs, unmapped = round_digests(seed, False)
    return {
        "configs_without_a_map": configs,
        "rounds_without_a_map": unmapped,
        "rounds_with_a_map": round_digests(seed, True)[1],
        "dry_runs_without_notes": measure_dry(seed, result),
        **check_old_state(seed, result),
    }

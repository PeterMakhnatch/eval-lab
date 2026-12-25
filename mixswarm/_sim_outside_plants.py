from typing import Any

from midgame._sim_fakes import patched
from mixswarm import outside, patches
from mixswarm.harbor_agent import SwarmAgent
from mixswarm.seat import Seat

SETUP, SAVE_FILES, GOES_ON = SwarmAgent.setup, SwarmAgent.save_files, SwarmAgent.goes_on
MARK, TAKE, RESTORE, APPLY = outside.mark, outside.take, outside.restore, patches.apply
FIRST: dict[Any, tuple[dict, bytes]] = {}


async def tar_of_the_first_complete(environment: Any, checkout: str, name: str) -> Any:
    found = await TAKE(environment, checkout, name)
    seat = name.rpartition("-")[0]
    if name.endswith("-1"):
        FIRST[seat] = found
    return FIRST.get(seat, found)


async def tar_before_the_patch(self: SwarmAgent, seat: Seat, environment: Any, reply: Any) -> bool:
    if self.outside_files and seat.completes:
        await outside.take(environment, self.checkout, f"{seat.name}-{len(seat.completes)}")
    return await GOES_ON(self, seat, environment, reply)


async def nothing(*_: Any) -> None:
    return None


def opens_first(self: SwarmAgent, late: Any) -> None:
    waiting = [late]

    def make_chat(seat: int, model: str, session: str) -> Any:
        made = type(self).make_chat(self, seat, model, session)
        first_open = made.open

        async def opens() -> None:
            await first_open()
            if waiting:
                await waiting.pop()()

        made.open = opens
        return made

    vars(self)["make_chat"] = make_chat


async def mark_after_the_chat(self: SwarmAgent, environment: Any) -> None:
    before, self.outside_files = self.outside_files, False
    await SETUP(self, environment)
    self.outside_files = before
    if before:
        opens_first(self, lambda: MARK(environment))


async def files_after_the_chat(self: SwarmAgent, environment: Any) -> None:
    start, self.start_files = self.start_files, None
    await SETUP(self, environment)
    self.start_files = start
    if start:
        opens_first(self, lambda: RESTORE(environment, self.checkout, start))


async def files_before_the_patch(self: SwarmAgent, environment: Any) -> None:
    start, self.start_files = self.start_files, None

    async def restore_then_apply(place: Any, checkout: str, patch: Any) -> None:
        if start:
            await RESTORE(place, checkout, start)
        await APPLY(place, checkout, patch)

    with patched((patches, "apply", restore_then_apply)):
        await SETUP(self, environment)
    self.start_files = start


async def mark_without_the_option(self: SwarmAgent, environment: Any) -> None:
    await SETUP(self, environment)
    if self.snapshots and not self.outside_files:
        await MARK(environment)


async def counted_as_a_command(self: SwarmAgent, seat: Seat, environment: Any, place: int) -> dict:
    if seat.steps:
        seat.steps.append(dict(seat.steps[-1]))
    return await SAVE_FILES(self, seat, environment, place)


async def without_care(self: SwarmAgent, seat: Seat, environment: Any, place: int) -> dict:
    name = f"swarm-complete-{seat.name}-{place}.files.tar.gz"
    found, data = await TAKE(environment, self.checkout, f"{seat.name}-{place}")
    self.save(name, data)
    return {"name": name, **found}


OUTSIDE_PLANTS: dict[str, tuple[tuple[Any, str, Any], str]] = {
    "each complete gets the files of the first complete": (
        (outside, "take", tar_of_the_first_complete),
        "each_complete_has_its_files",
    ),
    "the files are taken before their complete": (
        (SwarmAgent, "goes_on", tar_before_the_patch),
        "the_files_are_taken_at_their_complete",
    ),
    "the files of the checkout are taken": (
        (outside, "FIND", outside.FIND.replace('-samefile "$real" -o ', "")),
        "no_file_of_the_checkout_or_the_plugin_is_taken",
    ),
    "the private folder is one of the fixed folders": (
        (outside, "ROOTS", (*outside.ROOTS, "opt")),
        "no_file_of_the_checkout_or_the_plugin_is_taken",
    ),
    "the files of the image are taken": (
        (outside, "FIND", outside.FIND.replace('-cnewer "$t/mark"', "")),
        "each_complete_has_its_files",
    ),
    "the caches are taken": (
        (outside, "SKIPS", outside.SKIPS[2:]),
        "each_complete_has_its_files",
    ),
    "the mark is set after the chat opens": (
        (SwarmAgent, "setup", mark_after_the_chat),
        "the_mark_is_set_once_and_first",
    ),
    "the files have no limit of their number": (
        (outside, "ENTRIES_MAX", 1 << 20),
        "the_bounds_of_the_files_hold",
    ),
    "the files have no limit of their bytes": (
        (outside, "CONTENT_BYTES_MAX", 1 << 40),
        "the_bounds_of_the_files_hold",
    ),
    "the start files come before the patch": (
        (SwarmAgent, "setup", files_before_the_patch),
        "the_start_files_come_after_the_patch_and_first",
    ),
    "the start files come after the chat opens": (
        (SwarmAgent, "setup", files_after_the_chat),
        "the_start_files_come_after_the_patch_and_first",
    ),
    "the start files are not unpacked": (
        (outside, "restore", nothing),
        "the_start_files_are_unpacked",
    ),
    "an unsafe member is taken": (
        (outside, "unsafe", lambda member, links: ""),
        "an_unsafe_member_is_refused",
    ),
    "the mark is set without the option": (
        (SwarmAgent, "setup", mark_without_the_option),
        "nothing_new_without_outside_files",
    ),
    "the tar counts as a command of the chat": (
        (SwarmAgent, "save_files", counted_as_a_command),
        "a_row_for_each_command",
    ),
    "a lost archive ends the chat": (
        (SwarmAgent, "save_files", without_care),
        "a_failed_seat_ends_no_other",
    ),
}

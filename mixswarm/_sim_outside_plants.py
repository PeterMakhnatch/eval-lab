import gzip
import tarfile
from typing import Any

from midgame._sim_fakes import patched
from mixswarm import box, outside, patches
from mixswarm.harbor_agent import SwarmAgent
from mixswarm.seat import Seat

SETUP, SAVE_FILES, GOES_ON = SwarmAgent.setup, SwarmAgent.save_files, SwarmAgent.goes_on
MARK, TAKE, RESTORE, APPLY = outside.mark, outside.take, outside.restore, patches.apply
PLAIN = outside.plain
PROBLEM, ROOM, UNSAFE = outside.problem_text, outside.check_room, outside.unsafe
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


async def no_text(*_: Any) -> str:
    return ""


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


def unpack_text(words: str) -> Any:
    return lambda: patches.limited(f"tar {words} 2>&1")


def without_owner(member: tarfile.TarInfo) -> tarfile.TarInfo:
    made = PLAIN(member)
    made.mode, made.uid, made.gid, made.mtime = 0o600, 0, 0, 0
    return made


def no_limit_of_the_archive(data: bytes) -> bytes:
    return gzip.decompress(data)


def no_limit_of_the_room(members: list[tarfile.TarInfo]) -> tuple[int, int, int]:
    folders = sum(member.isdir() for member in members)
    return len(members) - folders, folders, sum(member.size for member in members)


async def clean_with_an_error(environment: Any, name: str) -> str:
    await box.ask(environment, outside.clean_command(name), 60, user="root")
    return ""


def without_a_part(place: int) -> Any:
    def text(*parts: Any) -> str:
        rows = [*parts[:place], type(parts[place])(), *parts[place + 1 :]]
        return PROBLEM(*rows)

    return text


def one_byte_more(members: list[tarfile.TarInfo]) -> tuple[int, int, int]:
    files, folders, content = ROOM(members)
    return files, folders, content + 1


def negative_is_taken(member: tarfile.TarInfo, hidden: frozenset[str]) -> str:
    return "" if member.size < 0 else UNSAFE(member, hidden)


def links_before_names(archive: tarfile.TarFile, strict: bool) -> Any:
    members = outside.read_members(archive)
    hidden = outside.through_links(members)
    rows = [(member, outside.name_fault(member) or UNSAFE(member, hidden)) for member in members]
    if strict and any(why for _, why in rows):
        raise ValueError("; ".join(why for _, why in rows if why))
    left_out = tuple(member.name for member, why in rows if why)
    return [member for member, why in rows if not why], left_out


async def no_count_of_the_bytes(environment: Any, checkout: str, name: str) -> Any:
    found, data = await TAKE(environment, checkout, name)
    return ({**found, "content_bytes": 0} if data else found), data


async def cleanup_not_told(environment: Any, checkout: str, name: str) -> Any:
    try:
        found, data = await outside.collect(environment, checkout, name)
    finally:
        trouble = await outside.clean(environment, name)
    return {**found, "problem": "; ".join(filter(None, (found["problem"], trouble)))}, data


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
    "the start files are unpacked in the start folder": (
        (outside, "restore_command", unpack_text(f"--numeric-owner -xpzf {outside.UPLOAD}")),
        "the_restore_is_at_the_root_and_keeps_the_owner",
    ),
    "the unpacked files lose their mode and owner": (
        (outside, "restore_command", unpack_text(f"-xzf {outside.UPLOAD} -C /")),
        "the_restore_is_at_the_root_and_keeps_the_owner",
    ),
    "a name with a new line breaks the list": (
        (outside, "PACK", outside.PACK.replace("--null ", "")),
        "the_take_has_its_guards",
    ),
    "the packed archive has no limit in the container": (
        (outside, "PACK", outside.PACK.replace('| head -c "$most" ', "")),
        "the_take_has_its_guards",
    ),
    "pipes and devices are taken": (
        (outside, "FIND", outside.FIND.replace("-type f -o -type l -o -type d", "-true")),
        "the_take_has_its_guards",
    ),
    "a file that goes away loses the archive": (
        (outside, "PACK", outside.PACK.replace("--ignore-failed-read ", "")),
        "the_take_has_its_guards",
    ),
    "the unpacked archive has no limit": (
        (outside, "unpacked", no_limit_of_the_archive),
        "an_archive_above_a_limit_is_refused",
    ),
    "the archive has no limit of its members": (
        (outside, "read_members", list),
        "an_archive_above_a_limit_is_refused",
    ),
    "the host does not test the limits": (
        (outside, "check_room", no_limit_of_the_room),
        "an_archive_above_a_limit_is_refused",
    ),
    "a sparse file is taken": (
        (tarfile.TarInfo, "issparse", lambda self: False),
        "an_archive_above_a_limit_is_refused",
    ),
    "a name has no limit": (
        (outside, "NAME_BYTES_MAX", 1 << 30),
        "an_archive_above_a_limit_is_refused",
    ),
    "an error of tarfile is not named": (
        (outside, "BROKEN", outside.BROKEN[:5]),
        "an_archive_above_a_limit_is_refused",
    ),
    "the members lose their owner, mode and time": (
        (outside, "plain", without_owner),
        "each_member_keeps_its_owner_mode_and_time",
    ),
    "a member that is left out is not named": (
        (outside, "problem_text", without_a_part(1)),
        "partial_files_are_named",
    ),
    "a file that went away is not named": (
        (outside, "problem_text", without_a_part(2)),
        "partial_files_are_named",
    ),
    "an error of the cleanup loses the archive": (
        (outside, "clean", clean_with_an_error),
        "lost_files_are_named",
    ),
    "the container keeps the archive": (
        (outside, "clean", no_text),
        "the_container_is_left_clean",
    ),
    "a negative size is taken": (
        (outside, "unsafe", negative_is_taken),
        "an_archive_above_a_limit_is_refused",
    ),
    "a negative size cancels the sum": (
        (outside, "check_room", no_limit_of_the_room),
        "no_size_cancels_the_sum",
    ),
    "the links are read before the names": (
        (outside, "safe_members", links_before_names),
        "a_zero_byte_hides_no_link",
    ),
    "the bytes of the files are 1 too many": (
        (outside, "check_room", one_byte_more),
        "the_files_are_described",
    ),
    "the bytes of the files are not recorded": (
        (outside, "take", no_count_of_the_bytes),
        "the_files_are_described",
    ),
    "a file with zeros for its end is saved": (
        (outside, "PACK", outside.PACK.replace("Read error|padding with zeros", "no such text")),
        "each_complete_has_its_files",
    ),
    "the errors of tar are thrown away": (
        (outside, "PACK", outside.PACK.replace('2> "$t/$n.errors"', "2>/dev/null")),
        "the_take_has_its_guards",
    ),
    "the errors of tar are not named": (
        (outside, "problem_text", without_a_part(3)),
        "partial_files_are_named",
    ),
    "a failed cleanup of a lost archive is not named": (
        (outside, "take", cleanup_not_told),
        "a_failed_cleanup_is_named",
    ),
    "a lost archive ends the chat": (
        (SwarmAgent, "save_files", without_care),
        "a_failed_seat_ends_no_other",
    ),
}

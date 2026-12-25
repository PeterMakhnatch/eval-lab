import asyncio
import fnmatch
import hashlib
import io
import random
import re
import shlex
import tarfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harbor.environments.base import ExecResult

from mixswarm import outside, patches

FOLDERS = ("tmp", "var/tmp", "root", "home")
SKIPPED = ("__pycache__", "*.pyc", ".cache", ".pytest_cache", "node_modules", "uv-cache")
FILES_LIMIT, BYTES_LIMIT = 2_000, 64 << 20
OUTSIDE_FAULTS = (
    "files_fail",
    "files_partial",
    "files_stall",
    "files_too_many",
    "files_too_big",
    "unpack_fails",
    "files_go_away",
    "clean_fails",
)
LATE_FAULTS = ("files_torn", "files_and_clean_fail")
SAFE_LINKS = {"tmp/link": "help.py", "root/abs": "/tmp/help.py", "var/tmp/up": "../../tmp/a b"}
GUARDS = (
    *("--null --no-recursion", "--hard-dereference", "--ignore-failed-read", "--numeric-owner"),
    *('| head -c "$most" >', "most=100663297\n", "code=${PIPESTATUS[0]}"),
    *("LC_ALL=C tar ", '2> "$t/$n.errors"'),
    "\\( -type f -o -type l -o -type d \\)",
)
UNPACK_WORDS = {"--numeric-owner", "-C", "/", "2>&1", "/opt/mixswarm-start.files"}
LOST_LINKS = {"tmp/python": "/usr/bin/python3", "root/up": "../app"}


@dataclass(frozen=True)
class Entry:
    kind: str
    body: str = ""
    size: int = 0
    origin: str = "chat"
    at: float = 0.0


def below(name: str, folder: str) -> bool:
    return name == folder or name.startswith(f"{folder}/")


def owner_of(name: str) -> tuple[int, int, int, int]:
    seed = zlib.crc32(name.encode())
    return 0o400 | seed % 0o400, 1 + seed % 5000, 1 + seed % 4999, 1_700_000_000 + seed % 9999


def set_owner(member: tarfile.TarInfo) -> None:
    member.mode, member.uid, member.gid, member.mtime = owner_of(member.name)


def changed_owners(data: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        rows = {row.name: (row.mode, row.uid, row.gid, row.mtime) for row in archive}
    return [name for name, row in rows.items() if row != owner_of(name)]


def tar_of(entries: dict[str, Entry]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=1) as archive:
        for name, entry in entries.items():
            member, body = tarfile.TarInfo(name), entry.body.encode()
            set_owner(member)
            if entry.kind == "f":
                body += b"\0" * (entry.size - len(body))
                member.size = len(body)
            elif entry.kind == "l":
                member.type, member.linkname = tarfile.SYMTYPE, entry.body
            else:
                member.type = tarfile.DIRTYPE
            archive.addfile(member, io.BytesIO(body) if entry.kind == "f" else None)
    return buffer.getvalue()


def content_of(data: bytes) -> dict[str, tuple[str, str]]:
    found = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            body = archive.extractfile(member) if member.isfile() else None
            text = body.read().decode() if body else member.linkname
            kind = "l" if member.issym() else "d" if member.isdir() else "f"
            found[member.name] = (kind, text)
    return found


def pairs(entries: dict[str, Entry]) -> dict[str, tuple[str, str]]:
    return {name: (entry.kind, entry.body) for name, entry in entries.items()}


class FakeOutside:
    def __init__(self, world: Any) -> None:
        self.world = world
        self.rng = random.Random(f"outside/{world.result.seed}")
        self.mark: float | None = None
        self.entries = {
            "tmp/of-the-image": Entry("f", "image", 5, "image", -1.0),
            "root/.profile": Entry("f", "image", 5, "image", -1.0),
            "opt/mixswarm-start/tree": Entry("f", "private", 7, "private", 1e9),
        }
        self.wanted: dict[str, dict[str, Entry]] = {}
        self.archives: dict[str, bytes] = {}
        self.partial: set[str] = set()
        self.gone: dict[str, int] = {}
        self.first: dict[str, tuple[str, str]] | None = None
        self.restored = 0
        self.unclean: set[str] = set()
        self.failed: set[str] = set()

    def due(self, name: str) -> bool:
        return self.world.outside_fault == name and not self.world.injected[name]

    def write(self, seat: str) -> None:
        if not (self.world.outside_files or self.world.start_files):
            return
        rng, now = self.rng, asyncio.get_running_loop().time()
        text = f"{seat} {rng.randrange(1000)}"
        plain = ("tmp/help.py", "tmp/a b", "root/.profile", f"home/{seat}/note", "var/tmp/x")
        skipped = ("tmp/__pycache__/help.cpython.pyc", "root/.cache/pip/x", "tmp/uv-cache/y")
        name = rng.choice((*plain, *plain, *skipped))
        self.entries[name] = Entry("f", text, len(text), "chat", now)
        own = f"{self.world.app[1:]}/run2.py"
        self.entries[own] = Entry("f", text, len(text), "chat", now)
        if rng.random() < 0.3:
            name, target = rng.choice([*SAFE_LINKS.items(), *LOST_LINKS.items()])
            self.entries[name] = Entry("l", target, len(target), "chat", now)
        if rng.random() < 0.2:
            self.entries["tmp/work"] = Entry("d", "", 0, "chat", now)
        if rng.random() < 0.1:
            self.entries.pop("tmp/help.py", None)
        if self.due("files_too_many"):
            self.world.inject("files_too_many")
            many = {f"tmp/many/{place}": Entry("f", "", 0, "chat", now) for place in range(2001)}
            self.entries |= many
        if self.due("files_too_big"):
            self.world.inject("files_too_big")
            self.entries["tmp/big"] = Entry("f", "", BYTES_LIMIT + 1, "chat", now)

    def ideal(self) -> dict[str, Entry]:
        return {
            name: entry
            for name, entry in self.entries.items()
            if entry.origin in ("chat", "restored")
            and not below(name, self.world.app[1:])
            and not any(fnmatch.fnmatch(part, skip) for part in name.split("/") for skip in SKIPPED)
        }

    def names(self) -> dict[str, str]:
        seats = [(chat.seat, len(chat.completes.rows)) for chat in self.world.chats.values()]
        return {
            outside.take_command(self.world.app, f"{seat}-{place}"): f"{seat}-{place}"
            for seat, most in seats
            for place in range(1, most + 1)
        }

    def knows(self, command: str) -> bool:
        if "/opt/mixswarm-start" not in command:
            return False
        names = self.names()
        cleans = [outside.clean_command(name) for name in names.values()]
        fixed = (outside.mark_command(), f"rm -f {outside.UPLOAD}")
        return self.unpacks(command) or command in (*names, *cleans, *fixed)

    def unpacks(self, command: str) -> bool:
        return " tar " in command.replace("'", " ") and "/opt/mixswarm-start.files" in command

    def run(self, command: str, user: str | int | None) -> ExecResult:
        world = self.world
        opened = any(chat.opened for chat in world.chats.values())
        world.require("outside", "root_runs_the_commands_of_the_plugin", user == "root", command)
        if self.unpacks(command):
            words = shlex.split(shlex.split(command)[-1])
            good = words[0] == "tar" and " -C / " in " ".join([*words, ""])
            good = (
                good and set(words[1:]) - UNPACK_WORDS == {"-xpzf"} and "--numeric-owner" in words
            )
            world.require("setup", "the_restore_is_at_the_root_and_keeps_the_owner", good, words)
            return self.unpack(opened)
        if command == f"rm -f {outside.UPLOAD}":
            world.git.data.pop(outside.UPLOAD, None)
            return ExecResult(stdout="", return_code=0)
        world.require("outside", "nothing_new_without_outside_files", world.outside_files, command)
        if command == outside.mark_command():
            good = self.mark is None and not opened and not self.restored
            world.require("setup", "the_mark_is_set_once_and_first", good, self.mark)
            once = 'test ! -e "$t/mark"' in command
            world.require("setup", "the_mark_is_set_once_and_first", once, command)
            self.mark = asyncio.get_running_loop().time()
        names = self.names()
        if command in names:
            return self.take(names[command], command)
        for label in names.values():
            if command == outside.clean_command(label):
                return self.clean(label)
        return ExecResult(stdout="", return_code=0)

    def clean(self, label: str) -> ExecResult:
        both = "files_and_clean_fail"
        if self.due("clean_fails") or (self.world.outside_fault == both and label in self.failed):
            self.world.inject(self.world.outside_fault)
            self.unclean.add(label)
            if self.rng.random() < 0.5:
                raise RuntimeError("the cleanup did not answer")
            return ExecResult(stdout="rm: no such device", return_code=1)
        for word in outside.clean_command(label).split():
            self.world.git.data.pop(word, None)
        return ExecResult(stdout="", return_code=0)

    def unpack(self, opened: bool) -> ExecResult:
        world = self.world
        good = world.git.applied == 1 and not opened and not self.restored
        world.require("setup", "the_start_files_come_after_the_patch_and_first", good)
        if self.due("unpack_fails"):
            world.inject("unpack_fails")
            return ExecResult(stdout="tar: no space left", return_code=2)
        self.restored += 1
        now = asyncio.get_running_loop().time()
        wrong = changed_owners(world.git.data[outside.UPLOAD])
        world.require("setup", "each_member_keeps_its_owner_mode_and_time", not wrong, wrong)
        for name, (kind, body) in content_of(world.git.data[outside.UPLOAD]).items():
            self.entries[name] = Entry(kind, body, len(body), "restored", now)
        return ExecResult(stdout="", return_code=0)

    def seen(self, text: str) -> dict[str, Entry]:
        roots = re.findall(r'roots="([^"]*)"', text)[0].split()
        skips = re.findall(r"-name (\S+)", text)
        skips = [shlex.split(skip)[0] for skip in skips]
        fresh, own = '-cnewer "$t/mark"' in text, '-samefile "$real"' in text
        assert self.mark is not None and "-prune" in text
        missing = [guard for guard in GUARDS if guard not in text]
        self.world.require("outside", "the_take_has_its_guards", not missing, missing)
        return {
            name: entry
            for name, entry in self.entries.items()
            if any(below(name, root) for root in roots)
            and (entry.at > self.mark or not fresh)
            and not (own and below(name, self.world.app[1:]))
            and not any(fnmatch.fnmatch(part, skip) for part in name.split("/") for skip in skips)
        }

    def take(self, name: str, command: str) -> ExecResult:
        world, text = self.world, shlex.split(command)[-1]
        seat, _, place = name.rpartition("-")
        talk = world.chats[seat]
        good = int(place) == len(talk.completes.rows) and len(talk.asked) == talk.replies
        world.require(seat, "the_files_are_taken_at_their_complete", good, name)
        self.wanted[name], found = self.ideal(), self.seen(text)
        room, entries = (int(re.findall(rf"{word}=(\d+)", text)[0]) for word in ("room", "entries"))
        files = [entry for entry in found.values() if entry.kind != "d"]
        folders, content = len(found) - len(files), sum(entry.size for entry in files)
        looked, code, data, warnings, torn = 0, 0, b"", "", 0
        if self.due("files_partial"):
            world.inject("files_partial")
            self.partial.add(name)
            looked, code = self.rng.choice(((1, 0), (0, 1)))
        if self.due("files_fail"):
            world.inject("files_fail")
            code = 2
        if self.due("files_and_clean_fail"):
            self.failed.add(name)
            code = 2
        if max(len(files), folders) <= entries and content <= room:
            if found and self.due("files_go_away"):
                world.inject("files_go_away")
                self.gone[name] = 1
                lost = self.rng.choice(sorted(found))
                found.pop(lost)
                self.wanted[name].pop(lost, None)
                warnings = f"tar: {lost}: Warning: Cannot stat: No such file or directory\n"
            if files and self.due("files_torn"):
                world.inject("files_torn")
                torn_name = next(name for name, entry in found.items() if entry.kind != "d")
                found[torn_name] = Entry("f", "\0" * 9, 9)
                kinds = (
                    "Warning: Read error at byte 0",
                    "File shrank by 9 bytes; padding with zeros",
                )
                warnings = f"tar: x: {self.rng.choice(kinds)}\n"
                tests = re.findall(r'grep -cE "([^"]*)"', text)
                torn = sum(bool(re.search(test, warnings)) for test in tests)
            data = tar_of(found)
        world.git.data[f"{patches.START}/{name}.files"] = data
        world.git.data[f"{patches.START}/{name}.errors"] = warnings.encode()
        numbers = f"{looked} {code} {len(files)} {folders} {content} {len(data)} {torn}"
        said = f"\ntar said:\n{warnings}\n{numbers}"
        return ExecResult(stdout=said, return_code=0)


def check_tar(world: Any, logs: Path, seat: str, place: int, found: dict) -> None:
    label, wanted = f"{seat}-{place}", world.outside.wanted.get(f"{seat}-{place}", {})
    kept = {
        name: entry
        for name, entry in wanted.items()
        if not (entry.kind == "l" and LOST_LINKS.get(name) == entry.body)
    }
    file = logs / f"swarm-complete-{label}.files.tar.gz"
    assert found["name"] == file.name
    data = file.read_bytes()
    inside, world.outside.archives[label] = content_of(data), data
    own = [name for name in inside if below(name, world.app[1:]) or below(name, "opt")]
    world.require(seat, "no_file_of_the_checkout_or_the_plugin_is_taken", not own, own)
    good = inside == pairs(kept)
    world.require(seat, "each_complete_has_its_files", good, (sorted(inside), sorted(kept)))
    folders = sum(entry.kind == "d" for entry in kept.values())
    counts = [found[key] for key in ("count", "folders", "bytes", "left_out")]
    content = sum(entry.size for entry in kept.values() if entry.kind == "f")
    good = counts == [len(kept) - folders, folders, len(data), len(wanted) - len(kept)]
    good = good and found["content_bytes"] == content
    good = good and found["sha256"] == hashlib.sha256(data).hexdigest()
    world.require(seat, "the_files_are_described", good, found)
    parts = {
        "a file changed": label in world.outside.partial,
        f"{len(wanted) - len(kept)} unsafe": len(wanted) > len(kept),
        "1 files or folders went away": label in world.outside.gone,
        "tar said: tar: ": label in world.outside.gone,
        "the cleanup failed": label in world.outside.unclean,
    }
    said = found["problem"]
    good = all((text in said) == wanted for text, wanted in parts.items())
    good = good and bool(said) == any(parts.values())
    world.require(seat, "partial_files_are_named", good, (said, parts))
    wrong = changed_owners(data)
    world.require(seat, "each_member_keeps_its_owner_mode_and_time", not wrong, wrong)


def check_files(world: Any, logs: Path, row: dict, place: int, found: dict) -> None:
    seat, files = row["seat"], found["files"]
    label, injected = f"{seat}-{place}", world.injected
    if files is None:
        good = found["patch"] is None or row["ending"] == "cancelled"
        world.require(seat, "each_saved_patch_has_its_files", good, found)
        return
    world.require(seat, "no_files_without_a_patch", found["patch"] is not None, found)
    wanted = world.outside.wanted.get(label, {})
    count = sum(entry.kind != "d" for entry in wanted.values())
    content = sum(entry.size for entry in wanted.values() if entry.kind != "d")
    over = count > FILES_LIMIT or content > BYTES_LIMIT
    world.require(seat, "the_bounds_of_the_files_hold", not (over and files["name"]), files)
    line = f"swarm-complete-{label}.files.tar.gz: {files['problem']}"
    good = (line in row["problems"]) == bool(files["problem"])
    world.require(seat, "each_problem_of_the_files_is_in_the_list", good, row["problems"])
    if files["name"]:
        check_tar(world, logs, seat, place, files)
        return
    if over and "above" in files["problem"]:
        good = (files["count"], files["content_bytes"]) == (count, content)
        world.require(seat, "files_above_a_bound_are_counted", good, files)
    good = ("the cleanup failed" in files["problem"]) == (label in world.outside.unclean)
    world.require(seat, "a_failed_cleanup_is_named", good or world.lost, files)
    broken = over or world.lost or injected["files_fail"] or injected["files_stall"]
    broken = broken or injected["files_torn"] or injected["files_and_clean_fail"]
    told = any(
        f"swarm-complete-{label}.files.tar.gz: not saved" in text for text in row["problems"]
    )
    good = bool(broken) and told and files["problem"].startswith("not saved")
    world.require(seat, "lost_files_are_named", good, (files, row["problems"]))


def check_outside(world: Any, logs: Path, record: dict) -> None:
    options, given = record["options"], world.start_files
    good = options.get("outside_files", False) == world.outside_files
    found = options.get("start_files")
    digest = {"bytes": len(given), "sha256": hashlib.sha256(given).hexdigest()}
    good = good and found == ({"name": "given.tar.gz", **digest} if given else None)
    good = good and "start_files" not in options if not given else good
    world.require("record", "the_outside_options_are_recorded", good, options)
    world.require("setup", "the_start_files_are_unpacked", world.outside.restored == bool(given))
    left = [name for name in world.git.data if name.endswith((".files", ".errors"))]
    good = not left or bool(world.outside.unclean) or world.lost
    world.require("outside", "the_container_is_left_clean", good, left)
    names = {path.name for path in logs.glob("swarm-complete-*.files.tar.gz")}
    known = set()
    for row in record["seats"]:
        for place, complete in enumerate(row.get("completes", ()), 1):
            if not world.outside_files:
                good = "files" not in complete
                world.require(row["seat"], "nothing_new_without_outside_files", good, complete)
                continue
            check_files(world, logs, row, place, complete)
            known.add((complete["files"] or {}).get("name"))
    world.require("record", "each_file_archive_is_recorded", names == known - {None}, names)
    if given and world.outside.first is not None:
        good = world.outside.first == content_of(given)
        world.require("setup", "a_restore_gives_the_same_files", good, world.outside.first)


def write_start_files(world: Any) -> dict[str, str]:
    if not world.start_files:
        return {}
    file = world.root / "given.tar.gz"
    file.write_bytes(world.start_files)
    return {"start_files": str(file)}


def first_look(world: Any) -> None:
    if world.outside.first is None:
        entries = world.outside.entries.items()
        world.outside.first = pairs({n: e for n, e in entries if e.origin == "restored"})

import asyncio
import io
import random
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from midgame._sim_fakes import Result, patched
from mixswarm import box, outside
from mixswarm._sim_outside import LATE_FAULTS, OUTSIDE_FAULTS, Entry, tar_of
from mixswarm._sim_world import play_swarm
from mixswarm.harbor_agent import SwarmAgent

GOOD = {"tmp/good.py": Entry("f", "good", 4), "tmp/link": Entry("l", "good.py")}
UNSAFE: dict[str, dict[str, Entry]] = {
    "a whole path": {"/tmp/x": Entry("f")},
    "a path with 2 dots": {"tmp/../etc/x": Entry("f")},
    "a path that starts with 2 dots": {"../tmp/x": Entry("f")},
    "another folder": {"etc/passwd": Entry("f")},
    "a folder with a near name": {"tmpx/a": Entry("f")},
    "a whole link that goes out": {"tmp/x": Entry("l", "/etc/passwd")},
    "a link with 2 dots that goes out": {"tmp/a/x": Entry("l", "../../../etc")},
    "a path through a link": {"tmp/l": Entry("l", "/root"), "tmp/l/x": Entry("f")},
    "a link in the place of a folder": {"tmp": Entry("l", "/root")},
}


def with_member(kind: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in ("tmp/one", "tmp/two" if kind != tarfile.REGTYPE else "tmp/one"):
            archive.addfile(tarfile.TarInfo(name))
        member = tarfile.TarInfo("tmp/three")
        member.type, member.linkname = kind, "tmp/one"
        archive.addfile(member)
    return buffer.getvalue()


def taken(data: bytes) -> str:
    with tempfile.TemporaryDirectory(prefix="mixswarm-sim-") as raw:
        patch, files = Path(raw) / "one.patch", Path(raw) / "one.tar.gz"
        patch.write_text("x")
        files.write_bytes(data)
        try:
            SwarmAgent(Path(raw), seats="a", start_patch=str(patch), start_files=str(files))
        except ValueError as error:
            return str(error)
        except Exception as error:
            return f"not named: {type(error).__name__}"
    return ""


def check_unsafe(result: Result) -> None:
    whole = tar_of(GOOD)
    cases = {name: tar_of(GOOD | members) for name, members in UNSAFE.items()}
    cases |= {"a hard link": with_member(tarfile.LNKTYPE), "a pipe": with_member(tarfile.FIFOTYPE)}
    cases |= {"2 members with 1 name": with_member(tarfile.REGTYPE)}
    cases |= {"no archive": b"text", "a torn archive": whole[:-20]}
    for name, data in cases.items():
        said = taken(data)
        good = said.startswith("start_files is not usable: ")
        result.require("options", "an_unsafe_member_is_refused", good, (name, said))
    result.require("options", "good_start_files_are_taken", not taken(whole), taken(whole))


def one(name: str, size: int = 0, **changes: Any) -> tuple[tarfile.TarInfo, bytes]:
    member = tarfile.TarInfo(name)
    member.size = size
    for key, value in changes.items():
        setattr(member, key, value)
    return member, b"\0" * size


def pax_tar(rows: list[tuple[tarfile.TarInfo, bytes]], **shared: str) -> bytes:
    buffer = io.BytesIO()
    kind = tarfile.PAX_FORMAT
    with tarfile.open(fileobj=buffer, mode="w:gz", format=kind, pax_headers=shared) as archive:
        for member, body in rows:
            archive.addfile(member, io.BytesIO(body))
    return buffer.getvalue()


def bound_cases(entries: int, content: int, archive: int) -> dict[str, tuple[str, bytes]]:
    files = [one(f"tmp/{place}") for place in range(2 * entries + 1)]
    folders = [one(f"tmp/{place}", type=tarfile.DIRTYPE) for place in range(entries + 1)]
    sparse = {"GNU.sparse.map": "0,1", "GNU.sparse.size": str(1 << 20)}
    below = one("tmp/y", pax_headers={"GNU.sparse.realsize": str(-content)})
    long = "/".join(["tmp", *["a"] * 2100])
    return {
        "files": (f"it has {entries + 1} files", pax_tar(files[: entries + 1])),
        "folders": (f"{entries + 1} folders", pax_tar(folders)),
        "members": (f"more than {2 * entries} members", pax_tar(files)),
        "content": (f"and {content + 1} bytes", pax_tar([one("tmp/x", content + 1)])),
        "archive": (f"it is above {archive} bytes", pax_tar([one("tmp/x", archive)])),
        "sparse": ("it is a sparse file", pax_tar([one("tmp/x", 1, pax_headers=sparse)])),
        "negative size": ("its size is below 0", pax_tar([below])),
        "cancelled sum": ("its size is below 0", pax_tar([one("tmp/x", content + 1), below])),
        "long name": ("above 4096 bytes", pax_tar([one(long)])),
        "long link": ("above 4096 bytes", pax_tar([one("tmp/x", type=b"2", linkname=long)])),
        "zero byte": ("has a zero byte", pax_tar([one("tmp/x", pax_headers={"path": "tmp/x\0y"})])),
        "shared headers": ("global headers", pax_tar([one("tmp/x")], comment="x")),
        "no real time": ("infinity", pax_tar([one("tmp/x", pax_headers={"mtime": "inf"})])),
    }


def check_bounds(result: Result, entries: int, content: int, archive: int) -> None:
    copied, add = [], tarfile.TarFile.addfile

    def counted(self: tarfile.TarFile, member: tarfile.TarInfo, body: Any = None) -> None:
        copied.append(member.name)
        add(self, member, body)

    cases = bound_cases(entries, content, archive)
    limits = [("ENTRIES_MAX", entries), ("CONTENT_BYTES_MAX", content)]
    changes = [(outside, *limit) for limit in (*limits, ("ARCHIVE_BYTES_MAX", archive))]
    with patched(*changes, (tarfile.TarFile, "addfile", counted)):
        for name, (text, data) in cases.items():
            copied.clear()
            said = taken(data)
            good = said.startswith("start_files is not usable: ") and text in said
            result.require("bounds", "an_archive_above_a_limit_is_refused", good, (name, said))
            good = not copied
            result.require("bounds", "a_refused_archive_is_not_copied", good, (name, len(copied)))
        for name in ("sparse", "negative size", "long name", "long link", "zero byte"):
            pack = outside.checked(cases[name][1], strict=False)
            good = not pack.names and len(pack.left_out) == 1
            result.require("bounds", "a_bad_member_is_left_out_and_counted", good, name)


def check_order(result: Result) -> None:
    link: dict[str, Any] = {"type": tarfile.SYMTYPE, "linkname": "good"}
    rows = [one("tmp/l", **link), one("tmp/z", **link, pax_headers={"path": "tmp/l\0a"})]
    names = outside.checked(pax_tar([*rows, one("tmp/l/x")]), strict=False).names
    result.require("bounds", "a_zero_byte_hides_no_link", names == ("tmp/l",), names)
    try:
        outside.check_room([one("tmp/x", 9)[0], one("tmp/y", -9)[0]])
    except ValueError as error:
        good = "less than 0 bytes" in str(error)
    else:
        good = False
    result.require("bounds", "no_size_cancels_the_sum", good)


def check_own(result: Result) -> None:
    pack = outside.checked(tar_of({"home/dev/app/x": Entry("f")}), strict=True)
    start = outside.StartFiles("one", 1, "0", pack)
    nobody: Any = None
    try:
        asyncio.run(outside.restore(nobody, "/home/dev/app", start))
    except box.BoxError as error:
        good = "is in the checkout" in str(error)
    result.require("setup", "no_start_file_goes_in_the_checkout", good)


def outside_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-outside/{result.seed}")
    check_unsafe(result)
    check_own(result)
    check_bounds(result, 20, 1 << 14, 1 << 16)
    check_order(result)
    late = random.Random(f"mixswarm-outside-late/{result.seed}")

    def choices() -> dict[str, Any]:
        return {
            "outside_files": True,
            "outside_fault": rng.choice(("", "", *OUTSIDE_FAULTS)),
            "app": rng.choice(("/app", "/home/dev/app", "/root/app")),
            "nudge": rng.choice((0, 1, 2, 3)),
            "snapshots": True,
            "blocks": rng.choice((1, 1, 3)),
            "queue_rate": 0.4,
            "extra_rate": rng.choice((0.0, 0.4)),
            "stall_rate": rng.choice((0.0, 0.0, 0.1)),
            "again_rate": 0.3,
            "cuts": rng.choice(((), (), (2, 3, 3))),
        }

    first = choices()
    if late.random() < 0.2:
        first["outside_fault"] = late.choice(LATE_FAULTS)
    budget = rng.choice(("told", "hidden"))
    world = play_swarm(result, rng, budget, rng.choice((1, 1, 2)), first)
    names = sorted(world.outside.archives.keys() & world.git.saved.keys())
    if not names:
        return
    name = rng.choice(names)
    start = {"start_patch": world.git.saved[name], "start_files": world.outside.archives[name]}
    again = {**choices(), "app": world.app, **start}
    if rng.random() < 0.3:
        again |= {"outside_files": False, "nudge": 0, "snapshots": rng.random() < 0.5}
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2)), again)

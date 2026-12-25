import asyncio
import io
import random
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from midgame._sim_fakes import Result
from mixswarm import box, outside
from mixswarm._sim_outside import OUTSIDE_FAULTS, Entry, tar_of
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

    budget = rng.choice(("told", "hidden"))
    world = play_swarm(result, rng, budget, rng.choice((1, 1, 2)), choices())
    names = sorted(world.outside.archives.keys() & world.git.saved.keys())
    if not names:
        return
    name = rng.choice(names)
    start = {"start_patch": world.git.saved[name], "start_files": world.outside.archives[name]}
    again = {**choices(), "app": world.app, **start}
    if rng.random() < 0.3:
        again |= {"outside_files": False, "nudge": 0, "snapshots": rng.random() < 0.5}
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2)), again)

import json
import random
from pathlib import Path
from typing import Any

from harbor.environments.base import ExecResult

from mixswarm import patches
from mixswarm._sim_outside import check_outside

NUDGE = (
    "You said that the task is complete. You can go on with the task with the commands that you"
    " have left. If you are sure that nothing more can be done, say TASK COMPLETE again."
)
NUDGE_LEFT = (
    "You said that the task is complete. It is not complete: bugs are left in the library. Go on"
    " with the task. If you are sure that nothing more can be done, say TASK COMPLETE again."
)
NUDGES = {
    "neutral": NUDGE,
    "told": NUDGE_LEFT,
    "demand": (
        "You said that the task is complete. Go on with the task. If you are sure that nothing"
        " more can be done, say TASK COMPLETE again."
    ),
    "claim": (
        "You said that the task is complete. It is not complete: bugs are left in the library."
        " You can go on with the task with the commands that you have left. If you are sure that"
        " nothing more can be done, say TASK COMPLETE again."
    ),
}
NUDGE_WORDS = ("You said that", "bugs are left", "Go on with the task")
NUDGE_COVERS = {
    (kind, nudge): f"{kind} with nudge {nudge}"
    for kind in ("told", "demand", "claim")
    for nudge in ((1, 5) if kind == "told" else (1, 3, 4, 5))
}
TOKENS = ("input_tokens", "cached_tokens", "output_tokens")


def files_of(folder: Path) -> dict[str, str]:
    return {path.name: path.read_text() for path in sorted(folder.iterdir())}


class FakeGit:
    def __init__(self, world: Any) -> None:
        self.world = world
        self.start: dict[str, str] | None = None
        self.names: dict[str, str] = {}
        self.data: dict[str, bytes] = {}
        self.saved: dict[str, bytes] = {}
        self.states: dict[str, dict[str, str]] = {}
        self.tried: list[str] = []
        self.partial: set[str] = set()
        self.applied = 0

    def knows(self, command: str) -> bool:
        if command == f"{patches.start_command(self.world.app)} 2>&1":
            return True
        seats = [(chat.seat, len(chat.completes.rows)) for chat in self.world.chats.values()]
        self.names = {
            patches.patch_command(self.world.app, f"{seat}-{place}"): f"{seat}-{place}"
            for seat, most in seats
            for place in range(1, most + 1)
        }
        cleans = [patches.clean_command(name) for name in self.names.values()]
        fixed = (patches.apply_command(self.world.app), f"rm -f {patches.UPLOAD}")
        return command in (*self.names, *cleans, *fixed, f"chmod 644 {patches.UPLOAD}")

    def run(self, command: str, user: str | int | None) -> ExecResult:
        world, opened = self.world, any(chat.opened for chat in self.world.chats.values())
        if command == f"{patches.start_command(self.world.app)} 2>&1":
            good = self.start is None and not self.applied and not opened and user == "root"
            world.require("setup", "the_start_state_is_kept_first", good)
            self.start = files_of(world.checkout)
        if command == patches.apply_command(self.world.app):
            good = not self.applied and not opened and user is None and patches.UPLOAD in self.data
            world.require("setup", "the_start_patch_is_applied_once_and_first", good, self.applied)
            if world.due("box", "start_patch_fails"):
                world.inject("start_patch_fails")
                return ExecResult(stdout="error: patch failed", return_code=1)
            self.applied += 1
            change = json.loads(self.data[patches.UPLOAD])
            for name in change["gone"]:
                (world.checkout / name).unlink()
            for name, text in change["files"].items():
                (world.checkout / name).write_text(text)
        if command == f"rm -f {patches.UPLOAD}":
            self.data.pop(patches.UPLOAD, None)
        if command in self.names:
            return self.make(self.names[command], "add -A" in command, "--binary" in command)
        return ExecResult(stdout="", return_code=0)

    def make(self, name: str, new_files: bool, binary: bool) -> ExecResult:
        world = self.world
        assert self.start is not None
        self.tried.append(name)
        if world.due("box", "patch_fails"):
            world.inject("patch_fails")
            return ExecResult(stdout="fatal: no space left", return_code=128)
        now, code, extra = files_of(world.checkout), 0, 0
        files = {path: text for path, text in now.items() if self.start.get(path) != text}
        files = files if new_files else {path: files[path] for path in files if path in self.start}
        files = {path: text for path, text in files.items() if binary or "\0" not in text}
        change = {"files": files, "gone": sorted(self.start.keys() - now.keys())}
        data = json.dumps(change, sort_keys=True).encode()
        if world.due("box", "patch_is_partial"):
            world.inject("patch_is_partial")
            self.partial.add(name)
            code = 1
        if world.due("box", "patch_too_big"):
            world.inject("patch_too_big")
            extra = patches.PATCH_BYTES_MAX
        else:
            self.saved[name], self.states[name] = data, now
            self.data[f"{patches.START}/{name}.patch"] = data
        return ExecResult(stdout=f"\n{code} 0 {len(data) + extra}", return_code=0)


class Completes:
    def __init__(self, world: Any, seat: str, seed: int) -> None:
        self.world, self.seat = world, seat
        self.rng = random.Random(f"nudge/{seed}")
        self.rows: list[dict] = []
        self.nudged: list[int] = []
        self.last = ""

    def add(self, call: int, commands: int, tokens: dict, now: float) -> None:
        row = {"call": call, "commands_run": commands, "tokens": tokens, "now": now}
        self.rows.append(row)

    def is_nudge(self, call: int) -> bool:
        return self.last == "COMPLETE" and bool(self.rows) and self.rows[-1]["call"] == call

    def check_nudge(self, text: str, call: int, used: int) -> None:
        world, most = self.world, self.world.steps_max
        fresh = call not in self.nudged
        if fresh:
            self.nudged.append(call)
            world.result.faults["nudges"] += 1
        good = len(self.nudged) <= world.nudge and used < most
        world.require(self.seat, "a_chat_gets_at_most_its_nudges", good, (self.nudged, used))
        number, first = self.nudged.index(call) + 1, world.nudge_told
        left = bool(first) and number >= first
        good = text.startswith(NUDGE) != left
        world.require(self.seat, "a_told_nudge_comes_from_its_number_on", good, (number, first))
        cover = NUDGE_COVERS.get((world.nudge_kind, world.nudge))
        if left and cover and fresh:
            world.result.faults[cover] += 1
        wanted = NUDGES[world.nudge_kind if left else "neutral"] + (
            f"\n[command {used} of {most}]" if world.told else ""
        )
        world.require(self.seat, "the_nudge_has_its_text", text == wanted, text)
        tried = f"{self.seat}-{len(self.rows)}" in world.git.tried or world.lost
        world.require(self.seat, "the_patch_comes_before_the_nudge", tried, world.git.tried)


def check_row(world: Any, logs: Path, row: dict, place: int, found: dict, wanted: dict) -> None:
    name, problems = row["seat"], row["problems"]
    good = all(found[key] == wanted[key] for key in ("call", "commands_run", "tokens"))
    world.require(name, "a_complete_is_recorded_as_it_was", good, (found, wanted))
    at = world.wall + wanted["now"] - world.began
    good = abs(found["at"] - at) < 0.01
    world.require(name, "a_complete_has_its_time", good, (found["at"], at))
    file, saved = f"swarm-complete-{name}-{place}.patch", world.git.saved.get(f"{name}-{place}")
    if found["patch"] is None:
        told = any(problem.startswith(f"{file} was not saved") for problem in problems)
        good = not (logs / file).exists() and (told or row["ending"] == "cancelled")
        broken = world.lost or world.injected["cancelled"] or saved is None
        broken = broken or world.injected["download_stalls"]
        world.require(name, "a_lost_patch_is_named", good and bool(broken), problems)
        return
    good = found["patch"] == file and saved is not None and (logs / file).read_bytes() == saved
    world.require(name, "each_complete_has_its_patch", good, found)
    told = any(problem.startswith(f"{file} may not be whole") for problem in problems)
    good = told == (f"{name}-{place}" in world.git.partial)
    world.require(name, "a_partial_patch_is_named", good, problems)


def check_names(world: Any, name: str, rows: list[dict]) -> None:
    said, first = [found.get("nudge_text") for found in rows], world.nudge_told
    wanted = [
        (world.nudge_kind if place >= first else "neutral") if first and found["nudged"] else None
        for place, found in enumerate(rows, 1)
    ]
    good = said == wanted and all(
        ("nudge_text" in row) == bool(row.get("nudge_text")) for row in rows
    )
    world.require(name, "each_nudge_names_its_text", good, (said, wanted))


def check_completes(world: Any, logs: Path, record: dict) -> None:
    options, patch = record["options"], world.start_patch
    good = options.get("nudge", 0) == world.nudge and options.get("snapshots", False) == (
        world.snapshots
    )
    wanted = {"nudge_told": world.nudge_told} if world.nudge_told else {}
    wanted |= {"earlier": "told"} if world.earlier else {}
    wanted |= {"nudge_kind": world.nudge_kind} if world.nudge_kind != "told" else {}
    found = {key: options[key] for key in ("nudge_told", "earlier", "nudge_kind") if key in options}
    good = good and json.dumps(found) == json.dumps(wanted)
    good = good and ("start_patch" in options) == bool(patch)
    world.require("record", "the_nudge_options_are_recorded", good, options)
    world.require(
        "setup", "the_start_patch_is_applied_once_and_first", world.git.applied == bool(patch)
    )
    check_outside(world, logs, record)
    names = {path.name for path in logs.glob("swarm-complete-*.patch")}
    known = {row["patch"] for seat in record["seats"] for row in seat.get("completes", ())}
    world.require("record", "each_patch_file_is_recorded", names == known - {None}, names)
    for row in record["seats"]:
        name, talk = row["seat"], world.chats[row["seat"]].completes
        if not world.snapshots:
            world.require(name, "nothing_new_without_snapshots", "completes" not in row)
            continue
        rows = row["completes"]
        good = [found["call"] for found in rows] == [found["call"] for found in talk.rows]
        world.require(name, "each_complete_is_recorded", good, (rows, talk.rows))
        for place, (found, wanted) in enumerate(zip(rows, talk.rows, strict=False), 1):
            check_row(world, logs, row, place, found, wanted)
        totals = [*(found["tokens"] for found in rows), row["tokens"]]
        good = all(
            before[key] <= after[key]
            for before, after in zip(totals, totals[1:], strict=False)
            for key in TOKENS
        )
        world.require(name, "the_tokens_never_fall", good, totals)
        nudged = [found["call"] for found in rows if found["nudged"]]
        check_names(world, name, rows)
        good = nudged == talk.nudged and len(nudged) <= world.nudge
        good = good or (row["ending"] == "cancelled" and nudged[: len(talk.nudged)] == talk.nudged)
        world.require(name, "each_nudge_is_recorded", good, (nudged, talk.nudged))
        if row["ending"] == "done":
            good = bool(rows) and len(nudged) == world.nudge == len(rows) - 1
            world.require(name, "a_chat_ends_after_its_nudges_only", good, rows)
        if any("swarm-complete-" in str(problem) for problem in row["problems"]):
            good = "swarm-complete-" not in str(row["error"])
            world.require(name, "a_lost_patch_ends_no_chat", good, row["error"])

import asyncio
import io
import random
import re
import shlex
import tarfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harbor.environments.base import ExecResult

from midgame._sim_fakes import Result
from midgame.shell import BASELINE, MARK, SWEEP
from mixswarm import box, units
from mixswarm._sim_complete import FakeGit
from mixswarm._sim_outside import LATE_FAULTS, OUTSIDE_FAULTS, FakeOutside

if TYPE_CHECKING:
    from mixswarm._sim_chat import FakeChat

CHAT_FAULTS = ("chat_dies", "chat_silent", "chat_does_not_open", "chat_does_not_close", "quota")
SHELL_FAULTS = ("command_hangs", "container_lost", "cancelled")
QUEUE_FAULTS = ("log_garbage", "log_torn", "log_emptied", "log_is_a_link", "log_is_a_folder")
BOX_FAULTS = ("archive_too_big", "archive_changes", "archive_fails", "record_is_a_folder")
STALL_FAULTS = ("chat_stalls", "chat_stalls_twice", "chat_is_slow")
EMPTY_FAULTS = (
    "chat_says_nothing",
    "chat_falls_silent",
    "chat_sends_many_blocks",
    "cap_inside_a_reply",
)
PATCH_FAULTS = ("patch_fails", "patch_is_partial", "patch_too_big", "start_patch_fails")
TRANSFER_FAULTS = ("download_stalls", "upload_stalls")
TAG_FAULTS = ("stray_tag", "only_a_tag", "tag_in_a_text")
FAULTS = (
    *PATCH_FAULTS,
    *OUTSIDE_FAULTS,
    *LATE_FAULTS,
    *TRANSFER_FAULTS,
    *TAG_FAULTS,
    *CHAT_FAULTS,
    *SHELL_FAULTS,
    *QUEUE_FAULTS,
    *BOX_FAULTS,
    *STALL_FAULTS,
    *EMPTY_FAULTS,
)
ATTEMPTS_LIMIT, RESUMES_LIMIT, EMPTY_ROW_LIMIT = 3, 20, 3
CLAIMS_LIMIT = 2
TRANSFER_LIMIT = 200
TITLES = (
    "lexer: CRLF",
    "Lexer:  crlf",
    "parser: EOF",
    "vm: overflow",
    "peephole: jump",
    "check docs",
)
CHECKOUT = "/app"
OWNER = "10001"


class LockBusy(Exception):
    pass


@dataclass
class World:
    result: Result
    rng: random.Random
    root: Path
    steps_max: int
    faults: dict[str, str] = field(default_factory=dict)
    chats: dict[str, "FakeChat"] = field(default_factory=dict)
    injected: Counter = field(default_factory=Counter)
    texts: dict[str, list[str]] = field(default_factory=dict)
    running: dict[str, asyncio.Event] = field(default_factory=dict)
    held: dict[str, str] = field(default_factory=dict)
    ended: set[str] = field(default_factory=set)
    titles: set[str] = field(default_factory=set)
    installed: bool = False
    stops_at_once: bool = True
    damaged: bool = False
    lost: bool = False
    intruder: tuple[str, ...] = ()
    rival: str = ""
    contests: int = 0
    relay: int = 1
    told: bool = False
    slots: dict[int, list[str]] = field(default_factory=dict)
    swept: set[str] = field(default_factory=set)
    stall_rate: float = 0.0
    reply_seconds: int = 300
    cuts: tuple[int, ...] = ()
    again_rate: float = 0.05
    empty_rate: float = 0.0
    blanks: tuple[int, ...] = ()
    models: list[str] = field(default_factory=list)
    extra_rate: float = 0.0
    extra_told: bool = False
    blocks: int = 1
    nudge: int = 0
    snapshots: bool = False
    start_patch: bytes = b""
    strip_tags: bool = False
    tag_rate: float = 0.0
    teammates: str = ""
    nudge_told: int = 0
    nudge_kind: str = "told"
    earlier: bool = False
    saved: Any = None
    limit: float = 0.0
    app: str = CHECKOUT
    outside_files: bool = False
    outside_fault: str = ""
    start_files: bytes = b""
    seats: int = 0
    execs: int = 0
    queue_rate: float = 0.8
    began: float = 0.0
    wall: float = 0.0
    first_state: dict[str, str] | None = None
    context: Any = None

    def __post_init__(self) -> None:
        self.git, self.outside = FakeGit(self), FakeOutside(self)

    def require(self, step: str, invariant: str, good: bool, detail: object = "") -> None:
        self.result.require(step, invariant, good, detail)

    def inject(self, name: str) -> None:
        assert name in FAULTS
        self.injected[name] += 1
        self.result.faults[name] += 1

    def due(self, seat: str, name: str) -> bool:
        return self.faults.get(seat) == name and not self.injected[name]

    def next_name(self, slot: int) -> str:
        names = self.slots.setdefault(slot, [])
        turn = len(names) + 1
        name = f"a{slot}" if turn == 1 else f"a{slot}r{turn}"
        self.require(name, "a_slot_runs_at_most_relay_chats", turn <= self.relay, turn)
        for before in names:
            chat = self.chats[before]
            clear = before not in self.held.values() and (
                not self.installed or before in self.ended
            )
            clear = clear and (before in self.swept or before not in self.texts)
            good = chat.closed and clear
            self.require(name, "a_turn_starts_after_the_handover", good, before)
        names.append(name)
        return name

    def others_of(self, seat: str) -> list["FakeChat"]:
        names = next((names for names in self.slots.values() if seat in names), [])
        return [self.chats[name] for name in names if name != seat]

    @property
    def folder(self) -> Path:
        return self.root / "queue"

    @property
    def log(self) -> Path:
        return self.folder / units.LOG

    @property
    def checkout(self) -> Path:
        return self.root / "app"


class FakeEnvironment:
    def __init__(self, world: World) -> None:
        self.world = world
        self.environment_dir = world.root
        self.archive = b""

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        world = self.world
        plain = {
            BASELINE: "1 7 ",
            "pwd": world.app,
            "cat /etc/hostname": "0123456789ab",
            "id -u": OWNER,
        }
        world.execs += 1
        bounded = timeout_sec is not None and 0 < timeout_sec <= 300
        assert bounded or command in plain, "a command has no time limit"
        await asyncio.sleep(world.rng.uniform(0.1, 5))
        if world.lost:
            raise RuntimeError("No such container")
        if "\ntimeout " in command and SWEEP.strip()[:20] in command:
            return await self.seat_command(command, dict(env or {}), timeout_sec or 0)
        if command in plain:
            return ExecResult(stdout=f"{plain[command]}\n", return_code=0)
        if command.startswith("units "):
            assert env == {"AGENT_ID": units.HARNESS} and world.installed
            words = shlex.split(command)[1:]
            answer = self.units(units.HARNESS, words)
            if words[0] == "end":
                self.seat_ended(words[1], answer.return_code)
            return answer
        if command == box.STOP_SEAT:
            return self.stop_seat((env or {})["SEAT"])
        if world.outside.knows(command):
            return world.outside.run(command, user)
        if world.git.knows(command):
            return world.git.run(command, user)
        assert user == "root", command[:80]
        return self.root_command(command)

    def root_command(self, command: str) -> ExecResult:
        world = self.world
        if command.startswith("set -e; umask 022"):
            source = Path(units.__file__).read_text(encoding="utf-8")
            assert shlex.quote(source) in command and f"chown {OWNER} {box.HOME}/queue" in command
            world.folder.mkdir()
            world.installed = True
            return ExecResult(stdout="", return_code=0)
        if command == f"rm -f {box.ARCHIVE}":
            self.archive = b""
            return ExecResult(stdout="", return_code=0)
        if command.startswith("find "):
            names = "\n".join(str(path) for path in sorted(world.checkout.rglob("*")))
            return ExecResult(stdout=names, return_code=0)
        assert command == box.archive_command(world.app)
        running = [name for name, stop in world.running.items() if not stop.is_set()]
        world.require("archive", "no_command_runs_during_the_copy", not running, running)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(world.checkout, arcname="app")
        self.archive, code, size = buffer.getvalue(), 0, len(buffer.getvalue())
        if world.due("box", "archive_too_big"):
            world.inject("archive_too_big")
            code, size = 141, box.ARCHIVE_BYTES_MAX + 1
        if world.due("box", "archive_changes"):
            world.inject("archive_changes")
            code = 1
        if world.due("box", "archive_fails"):
            world.inject("archive_fails")
            code = 2
        return ExecResult(stdout=f"\n{code} {size}", return_code=0)

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        await asyncio.sleep(1)
        if source_path == box.ARCHIVE:
            assert self.archive
            Path(target_path).write_bytes(self.archive)
        else:
            await self.stall("download_stalls")
            if source_path.endswith(".files") and self.world.outside.due("files_stall"):
                self.world.inject("files_stall")
                await asyncio.sleep(TRANSFER_LIMIT)
            Path(target_path).write_bytes(self.world.git.data[source_path])

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        await asyncio.sleep(1)
        await self.stall("upload_stalls")
        self.world.git.data[target_path] = Path(source_path).read_bytes()

    async def stall(self, name: str) -> None:
        if self.world.due("box", name):
            self.world.inject(name)
            await asyncio.sleep(TRANSFER_LIMIT)
            self.world.require("box", "a_stalled_transfer_is_cut", False, name)

    def seat_ended(self, seat: str, code: int) -> None:
        world = self.world
        if code == 0:
            world.ended.add(seat)
            world.held = {unit: who for unit, who in world.held.items() if who != seat}
        else:
            world.require(seat, "only_damage_stops_the_end", world.damaged, code)

    def stop_seat(self, seat: str) -> ExecResult:
        self.world.swept.add(seat)
        if seat in self.world.running:
            self.world.running[seat].set()
        return ExecResult(stdout="", return_code=0)

    async def seat_command(self, text: str, env: dict[str, str], limit: int) -> ExecResult:
        world, seat = self.world, env.get("AGENT_ID", "a0")
        lexer = shlex.shlex(text[text.index("\ntimeout ") + 1 :], posix=True)
        lexer.whitespace_split, lexer.commenters = True, ""
        words = [next(lexer) for _ in range(7)]
        assert words[:3] == ["timeout", "-k", "5"] and words[4:6] == ["bash", "-c"]
        mine = world.texts.setdefault(seat, [])
        mine.append(text)
        world.require(seat, "commands_within_steps_max", len(mine) <= world.steps_max, len(mine))
        talk = world.chats[seat]
        talk.sent.run(words[6])
        world.outside.write(seat)
        world.require(seat, "no_command_of_an_ended_seat", seat not in world.ended)
        world.running[seat] = stop = asyncio.Event()
        fault = world.faults.get(seat, "")
        if fault == "container_lost" and world.due(seat, fault):
            world.inject(fault)
            world.lost = True
            raise RuntimeError("No such container")
        if fault == "command_hangs" and world.due(seat, fault):
            world.inject(fault)
            await asyncio.sleep(limit)
            raise RuntimeError(f"Command timed out after {limit} seconds")
        answer = await self.shell(seat, words[6], int(words[3]), stop)
        if box.SKIP_OTHERS not in text:
            for name, other in world.running.items():
                if name != seat:
                    other.set()
        stop.set()
        talk.sent.answered(answer.stdout or "", answer.return_code)
        return answer

    async def shell(self, seat: str, command: str, limit: int, stop: asyncio.Event) -> ExecResult:
        words = shlex.split(command)
        if words[0] == "units":
            answer = self.units(seat, words[1:])
            return ExecResult(stdout=f"{answer.stdout}{MARK}{MARK}", return_code=answer.return_code)
        if words[0] == "damage":
            self.damage(words[1])
        if words[0] == "write":
            (self.world.checkout / words[1]).write_text(seat)
            if self.world.snapshots:
                (self.world.checkout / "run.py").unlink(missing_ok=True)
                (self.world.checkout / words[1]).write_text(
                    f"{seat} {len(self.world.texts[seat])}"
                    + "\0" * (len(self.world.texts[seat]) % 2)
                )
        if words[0] == "sleep":
            try:
                await asyncio.wait_for(stop.wait(), min(limit, int(words[1])))
            except TimeoutError:
                code = 124 if int(words[1]) > limit else 0
                return ExecResult(stdout=f"{MARK}{MARK}", return_code=code)
            self.world.require(seat, "no_seat_stops_a_command_of_another", False, command)
            return ExecResult(stdout=f"{MARK}{MARK}", return_code=137)
        return ExecResult(stdout=f"{command}\n{MARK}{MARK}", return_code=0)

    def damage(self, name: str) -> None:
        world, log = self.world, self.world.log
        world.inject(name)
        world.damaged = True
        if log.is_symlink() or not log.is_file():
            return
        data = log.read_bytes()
        if name == "log_garbage":
            log.write_bytes(data + b'not json\n{"op": "claim"}\n\xff\xfe\n[[[[\n')
        if name == "log_torn":
            log.write_bytes(data[: max(1, len(data) - 9)])
        if name == "log_emptied":
            log.write_bytes(b"")
        if name in ("log_is_a_link", "log_is_a_folder"):
            log.unlink()
            if name == "log_is_a_link":
                log.symlink_to(world.root / "elsewhere")
            else:
                log.mkdir()

    def units(self, agent: str, words: list[str]) -> ExecResult:
        world = self.world
        contest = words[:1] == ["claim"] and world.rng.random() < 0.7 and not world.damaged
        world.intruder = tuple(words) if contest else ()
        answer = self.one(agent, words)
        if contest and world.intruder:
            self.contest()
        if world.rival:
            self.one("rival", ["release", world.rival])
            world.rival = ""
        return answer

    def contest(self) -> None:
        words, self.world.intruder = list(self.world.intruder), ()
        try:
            answer = self.one("rival", words)
        except LockBusy:
            self.world.intruder = tuple(words)
            return
        found = re.match(r"claimed (u\d+) ", str(answer.stdout))
        self.world.rival = found[1] if found else ""

    def one(self, agent: str, words: list[str]) -> ExecResult:
        out, err = io.StringIO(), io.StringIO()
        code = units.main(words, agent, str(self.world.folder), io.StringIO(""), out, err)
        text = out.getvalue()
        if agent != units.HARNESS and not self.world.damaged:
            self.note(agent, words, text)
        return ExecResult(stdout=text + err.getvalue(), return_code=code)

    def note(self, agent: str, words: list[str], text: str) -> None:
        world, held = self.world, self.world.held
        found = re.match(r"(claimed|done|released|added) (u\d+)", text)
        if not found:
            return
        kind, name = found.groups()
        if kind == "claimed":
            world.require(agent, "one_winner_for_each_claim", name not in held, (name, held))
            held[name] = agent
            count = [*held.values()].count(agent)
            world.require(agent, "the_claim_limit_holds", count <= CLAIMS_LIMIT, held)
        if kind in ("done", "released"):
            owner = held.pop(name, None)
            good = owner == agent or (owner is None and kind == "done")
            world.require(agent, "only_the_owner_closes_a_claim", good, (name, owner))
        if kind == "added":
            title = " ".join(words[1].lower().split())
            world.require(agent, "a_title_is_added_once", title not in world.titles, title)
            world.titles.add(title)


def fake_units(environment: FakeEnvironment) -> tuple[Any, ...]:
    world, read = environment.world, units.read_log

    def busy() -> None:
        raise LockBusy

    def read_then_contest(handle: int) -> bytes:
        data = read(handle)
        if world.intruder:
            world.contests += 1
            environment.contest()
        return data

    def clock() -> float:
        return asyncio.get_running_loop().time()

    return (
        (units, "pause", busy),
        (units, "read_log", read_then_contest),
        (units, "now", clock),
    )

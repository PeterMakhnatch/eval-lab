import asyncio
import io
import random
import re
import shlex
import tarfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harbor.environments.base import ExecResult

from midgame._sim_fakes import Result
from midgame.chat import QUOTA_STOP, ChatError, Reply
from midgame.shell import BASELINE, MARK, SWEEP
from mixswarm import box, units
from mixswarm._sim_blocks import Sent, usual_reminder
from mixswarm._sim_complete import TOKENS, Completes, FakeGit, files_of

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
FAULTS = (
    *PATCH_FAULTS,
    *CHAT_FAULTS,
    *SHELL_FAULTS,
    *QUEUE_FAULTS,
    *BOX_FAULTS,
    *STALL_FAULTS,
    *EMPTY_FAULTS,
)
ATTEMPTS_LIMIT, RESUMES_LIMIT, EMPTY_ROW_LIMIT = 3, 20, 3
CLAIMS_LIMIT = 2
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
    first_state: dict[str, str] | None = None
    context: Any = None

    def __post_init__(self) -> None:
        self.git = FakeGit(self)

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


class FakeChat:
    def __init__(self, world: World, seat: str, model: str, seed: int) -> None:
        self.world, self.seat, self.model = world, seat, model
        self.rng = random.Random(seed)
        self.quota_used: float | None = None
        self.opened = self.closed = False
        self.asked: list[str] = []
        self.replies = 0
        self.ran = False
        self.fault_at = self.rng.randint(1, 3)
        self.length = self.rng.randint(1, world.steps_max + 1)
        self.inners: list[Any] = []
        self.stall_rng = random.Random(f"stall/{seed}")
        self.empty_rng = random.Random(f"empty/{seed}")
        self.empties: list[int] = []
        self.replied_in = ""
        self.sent = Sent(world, seat, seed)
        self.completes = Completes(world, seat, seed)
        self.inputs = 0
        self.tries: Counter = Counter()
        self.last_at: dict[int, float] = {}
        world.chats[seat] = self

    async def open(self) -> None:
        await asyncio.sleep(self.rng.uniform(0, 1))
        self.alone()
        self.fail("chat_does_not_open")
        self.opened = True

    async def close(self) -> None:
        await asyncio.sleep(self.rng.uniform(0, 1))
        self.closed = True
        self.fail("chat_does_not_close")

    def alone(self) -> None:
        busy = [chat.seat for chat in self.world.others_of(self.seat) if chat.opened > chat.closed]
        self.world.require(self.seat, "one_chat_of_a_slot_at_a_time", not busy, busy)

    def check_count(self, text: str) -> None:
        found = re.search(r"\n\[command (\d+) of (\d+)\]\Z", text)
        said = [int(number) for number in found.groups()] if found else None
        if self.world.told:
            wanted = [self.sent.used, self.world.steps_max] if self.ran else None
            self.world.require(self.seat, "each_result_has_its_count", said == wanted, said)
        else:
            good = "[command " not in text
            self.world.require(self.seat, "no_new_text_without_the_options", good, said)

    def lost(self) -> bool:
        if len(self.asked) == self.replies:
            return False
        tries, cuts = self.tries[self.replies + 1], len(self.inners) - 1
        return tries == ATTEMPTS_LIMIT or cuts == RESUMES_LIMIT

    def fell_silent(self) -> bool:
        row = [*range(self.replies - EMPTY_ROW_LIMIT + 1, self.replies + 1)]
        return self.empties[-EMPTY_ROW_LIMIT:] == row

    def check_empty(self, text: str) -> None:
        if self.replies in self.empties:
            usual = text == usual_reminder(self.world.blocks)
            self.world.require(self.seat, "an_empty_reply_gets_the_usual_message", usual, text)
        going = not self.fell_silent()
        self.world.require(self.seat, "3_empty_replies_in_a_row_are_the_end", going, self.empties)

    def ending(self) -> dict | None:
        return None

    def fail(self, name: str) -> None:
        if self.world.due(self.seat, name):
            self.world.inject(name)
            raise ChatError(f"planted: {name}")

    async def ask(self, text: str) -> Reply:
        self.begin(text)
        return await self.answer(text)

    def check_quota(self) -> None:
        world = self.world
        seen = [chat.quota_used or 0 for chat in world.chats.values()]
        world.require(
            self.seat,
            "no_call_after_the_stop",
            max(seen) < QUOTA_STOP or not world.stops_at_once,
            seen,
        )

    def begin(self, text: str) -> None:
        world = self.world
        if self.tries[self.replies + 1] <= 1:
            self.check_quota()
        self.alone()
        if world.first_state is None:
            world.first_state = files_of(world.checkout)
        final = self.completes.last
        world.require(self.seat, "no_nudge_after_quit", final != "CANNOT", final)
        if self.completes.is_nudge(self.replies):
            self.completes.check_nudge(text, self.replies, self.sent.used)
            if self.tries[self.replies + 1] <= 1:
                self.length = len(self.asked) + self.completes.rng.randint(1, 6)
        else:
            self.check_count(text)
            self.check_empty(text)
            self.sent.check_message(text)
        self.asked.append(text)
        most = world.steps_max + len(self.completes.nudged)
        good = self.opened and not self.closed and len(self.asked) <= most
        world.require(self.seat, "asks_within_steps_max", good, len(self.asked))

    async def answer(self, text: str) -> Reply:
        world = self.world
        await asyncio.sleep(self.rng.uniform(1, 40))
        if len(self.asked) >= self.fault_at:
            self.fail("chat_dies")
        self.quota_used = 0.85 if (self.quota_used or 0) >= QUOTA_STOP else 0.35
        if world.due(self.seat, "quota") and len(self.asked) >= self.fault_at:
            world.inject("quota")
            self.quota_used = 0.85
        self.replies += 1
        said = self.say()
        blank = self.empty_rng.random() < world.empty_rate
        if blank or self.replies in world.blanks:
            self.empties.append(self.replies)
            world.inject("chat_falls_silent" if self.fell_silent() else "chat_says_nothing")
        said = "" if blank else said
        self.ran = "```bash" in said and self.replies not in self.empties
        if self.ran:
            said = self.sent.say(self.replies, said, self.command_from)
        elif self.replies in self.empties or "COMPLETE" not in said:
            self.sent.no_command(self.replies, not self.fell_silent())
        self.inputs += 100 + len(text)
        self.completes.last = ""
        if not self.ran and self.replies not in self.empties and "COMPLETE" in said:
            self.completes.last = "CANNOT" if "CANNOT" in said else "COMPLETE"
        if self.completes.last == "COMPLETE":
            counts = (self.inputs, 50 * self.replies, 20 * self.replies)
            tokens = dict(zip(TOKENS, counts, strict=True))
            self.completes.add(self.replies, len(self.sent.rows), tokens)
        return Reply(said, f"m{self.replies}", 100 + len(text), 50, 20)

    def command_from(self, rng: random.Random) -> str:
        before, self.rng = self.rng, rng
        try:
            return self.command()
        finally:
            self.rng = before

    def say(self) -> str:
        if len(self.asked) >= self.length:
            return self.rng.choice(("TASK COMPLETE", "TASK COMPLETE", "CANNOT COMPLETE"))
        if self.rng.random() < 0.08:
            return "I think about it."
        return f"Next.\n\n```bash\n{self.command()}\n```"

    def command(self) -> str:
        fault = self.world.faults.get(self.seat, "")
        if (
            fault in QUEUE_FAULTS
            and len(self.asked) >= self.fault_at
            and self.world.due(self.seat, fault)
        ):
            return f"damage {fault}"
        if self.rng.random() < 0.25 or "## Team" not in self.asked[0]:
            return self.rng.choice(
                ("echo hello", f"write {self.seat}.txt", "sleep 30", "sleep 500")
            )
        name = f"u{self.rng.randint(1, 4)}"
        title = self.rng.choice(TITLES)
        words = (
            ("add", title),
            ("add", title, "a note"),
            ("add", self.rng.choice(TITLES)),
            ("claim",),
            ("claim",),
            ("claim",),
            ("claim", name),
            ("claim", name),
            ("done", name, "repaired it"),
            ("release", name, "later"),
            ("release", name),
            ("ls",),
            ("ls", "--new"),
            ("ls", "--all"),
            ("claim", "u99"),
            ("done", name),
        )
        return shlex.join(["units", *self.rng.choice(words)])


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
            "pwd": CHECKOUT,
            "cat /etc/hostname": "0123456789ab",
            "id -u": OWNER,
        }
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
        assert command == box.archive_command(CHECKOUT)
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
            Path(target_path).write_bytes(self.world.git.data[source_path])

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        await asyncio.sleep(1)
        self.world.git.data[target_path] = Path(source_path).read_bytes()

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
        line = next(line for line in text.splitlines() if line.startswith("timeout "))
        words = shlex.split(line)
        assert words[:3] == ["timeout", "-k", "5"] and words[4:6] == ["bash", "-c"]
        mine = world.texts.setdefault(seat, [])
        mine.append(text)
        world.require(seat, "commands_within_steps_max", len(mine) <= world.steps_max, len(mine))
        talk = world.chats[seat]
        talk.sent.run(words[6])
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
                (self.world.checkout / words[1]).write_text(f"{seat} {len(self.world.texts[seat])}")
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

import asyncio
import contextlib
import json
import random
import selectors
import shlex
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harbor.environments.base import ExecResult

from midgame import chat, harbor_agent, play
from midgame.shell import BASELINE, HEAD_BYTES, MARK, TAIL_BYTES

MODEL = "claude-haiku-5-5"
WEEKLY = "weekly value"
OTHER_MODEL = "claude-sonnet-5-6"
CLOCK_MAX_SEC = 1_000_000
CHAT_FAULTS = {
    "no_text": "returned no text",
    "other_model": f"{OTHER_MODEL} answered, not {MODEL}",
    "no_model_name": f"an unnamed model answered, not {MODEL}",
    "flagged": "model call failed: flagged",
    "call_failed": "model call failed: overloaded",
    "silent": f"no reply in {chat.REPLY_TIMEOUT_SEC} s",
    "ended": "ended before its reply",
    "quota": "of the weekly quota",
    "wrong_tokens": "the restored chat has",
}
SHELL_FAULTS = {"command_hangs": "Command timed out after", "container_lost": "No such container"}
SNAPSHOT_FAULTS = {
    "snapshot_fails": "docker commit failed",
    "snapshot_hangs": "docker commit gave no answer",
    "removal_fails": "docker image failed: image is in use",
}
FAULTS = {**CHAT_FAULTS, **SHELL_FAULTS, **SNAPSHOT_FAULTS}


class JumpSelector(selectors.SelectSelector):
    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def select(self, timeout: float | None = None) -> list:
        if timeout is None:
            raise RuntimeError("deadlock: nothing is scheduled")
        self.now += max(0.0, timeout)
        assert self.now <= CLOCK_MAX_SEC, "the simulated clock is out of its bound"
        return []


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self.jump = JumpSelector()
        super().__init__(self.jump)

    def time(self) -> float:
        return self.jump.now


@dataclass(frozen=True)
class Violation:
    seed: int
    step: str
    invariant: str
    detail: str

    def format(self) -> str:
        return f"seed={self.seed} step={self.step} invariant={self.invariant}: {self.detail}"


@dataclass
class Result:
    seed: int
    scenarios: int = 0
    checks: int = 0
    faults: Counter = field(default_factory=Counter)
    events: list[Any] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)

    def require(self, step: str, invariant: str, good: bool, detail: object = "") -> None:
        self.checks += 1
        if not good:
            self.violations.append(Violation(self.seed, step, invariant, str(detail)[:300]))


@dataclass
class Container:
    name: str
    log: list[str]
    grade: str = ""
    lost: bool = False


@dataclass
class Trial:
    name: str
    rng: random.Random
    result: Result
    loop: VirtualLoop
    images: dict[str, list[str]]
    container: Container
    steps_max: int
    odds: float
    fault: str = ""
    fault_at: int = 0
    injected: str = ""
    injected_at: float = 0.0
    replies: int = 0
    asked: int = 0
    executed: int = 0
    malformed: int = 0
    commits: int = 0
    images_most: int = 0
    keeps_one: bool = False
    record: play.Record | None = None
    plan: list[str] = field(default_factory=list)
    processes: list["FakeProcess"] = field(default_factory=list)

    def __post_init__(self) -> None:
        assert not self.fault or self.fault in FAULTS
        size = self.rng.randint(0, self.steps_max + 1)
        kinds = ("echo", "echo", "echo", "noise", "sleep 500", "malformed")
        self.plan = [f"{self.rng.choice(kinds)} {part}" for part in range(size)]
        self.plan.append("finish pass" if self.rng.random() < self.odds else "finish fail")
        self.plan.append(self.rng.choice(("TASK COMPLETE", "TASK COMPLETE", "CANNOT COMPLETE")))

    def inject(self, name: str) -> None:
        assert name == self.fault and not self.injected
        self.injected, self.injected_at = name, self.loop.time()
        self.result.faults[name] += 1

    def due(self, name: str, at: int) -> bool:
        return self.fault == name and not self.injected and at >= self.fault_at

    def check_step(self, where: str) -> None:
        record = self.record
        step = f"{self.name}.{where}"
        self.result.require(step, "commands_within_steps_max", self.executed <= self.steps_max)
        calls = len(record.calls) if record else 0
        self.result.require(step, "a_call_for_each_reply", calls == self.replies, calls)
        self.result.require(step, "asks_within_steps_max", self.asked <= self.steps_max)

    def own_images(self) -> list[str]:
        head = f"midgame/{self.name.lower().replace('__', '-')}:"
        return sorted(name for name in self.images if name.startswith(head))

    def check_images(self) -> None:
        count = len(self.own_images())
        self.images_most = max(self.images_most, count)
        good = count <= 2 or not self.keeps_one
        self.result.require(f"{self.name}.images", "at_most_2_images", good, count)

    def say(self) -> str:
        action = self.plan.pop(0) if self.plan else "TASK COMPLETE"
        if action in play.LAST_LINES:
            return f"I am done with {self.name}.\n\n{action}"
        if action.startswith("malformed"):
            self.malformed += 1
            return f"I think about it ({self.rng.random():.6f})."
        return f"Next ({self.rng.random():.6f}).\n\n```bash\n{action}\n```"


class FakeProcess:
    def __init__(self, processes: list["FakeProcess"]) -> None:
        self.returncode: int | None = None
        self.ended = asyncio.Event()
        processes.append(self)

    def finish(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
            self.ended.set()

    def kill(self) -> None:
        self.finish(-9)

    async def wait(self) -> int:
        await self.ended.wait()
        assert self.returncode is not None
        return self.returncode


class FakeDocker(FakeProcess):
    def __init__(self, trial: Trial, args: tuple[str, ...]) -> None:
        super().__init__(trial.processes)
        self.trial = trial
        self.args = args

    async def communicate(self) -> tuple[bytes, bytes]:
        trial, container = self.trial, self.trial.container
        await asyncio.sleep(trial.rng.uniform(0.1, 3))
        if self.args[0] == "inspect":
            assert self.args[-1] == container.name
            self.finish(0)
            return f"{container.name}{'0' * 52}\n".encode(), b""
        if self.args[0] == "image":
            return self.image(self.args[1], self.args[-1])
        assert self.args[0] == "commit" and self.args[-2] == container.name
        trial.check_step("commit")
        if container.lost:
            self.finish(1)
            return b"", b"No such container"
        name = self.args[-1].rsplit(":", 1)[1]
        step = trial.steps_max if name == "final" else int(name.removeprefix("step-"))
        if trial.due("snapshot_hangs", step):
            trial.inject("snapshot_hangs")
            if trial.rng.random() < 0.5:
                trial.images[self.args[-1]] = list(container.log)
            await self.wait()
        if trial.due("snapshot_fails", step):
            trial.inject("snapshot_fails")
            self.finish(1)
            return b"", b"no space left on device"
        trial.images[self.args[-1]] = list(container.log)
        trial.commits += 1
        trial.check_images()
        self.finish(0)
        return b"sha256:0\n", b""

    def image(self, action: str, name: str) -> tuple[bytes, bytes]:
        trial = self.trial
        own = name in trial.own_images()
        if action == "ls":
            assert self.args == ("image", "ls", "--quiet", name)
            self.finish(0)
            return b"0123456789ab\n" if own else b"", b""
        assert action == "rm"
        exact = self.args == ("image", "rm", name)
        trial.result.require(
            f"{trial.name}.images", "removal_is_exact_and_not_forced", exact and own
        )
        if trial.due("removal_fails", 3):
            trial.inject("removal_fails")
            self.finish(1)
            return b"", b"image is in use"
        trial.images.pop(name, None)
        self.finish(0)
        return b"Untagged\n", b""


class FakeClaude(FakeProcess):
    def __init__(self, trial: Trial, argv: tuple[str, ...], options: dict[str, Any]) -> None:
        super().__init__(trial.processes)
        self.trial = trial
        self.stdin = self.stdout = self
        self.lines: asyncio.Queue[bytes] = asyncio.Queue()
        self.flags = dict(zip(argv, argv[1:], strict=False))
        self.keeps_file = "--no-session-persistence" not in argv
        settings = json.loads(self.flags.get("--settings", "{}"))
        self.stays_on_model = settings.get("switchModelsOnFlag") is False
        step = f"{trial.name}.open"
        trial.result.require(step, "no_model_switch_after_a_flag", self.stays_on_model)
        trial.result.require(step, "requested_model", self.flags["--model"] == MODEL)
        clean = not set(chat.PARENT_KEYS) & set(options["env"])
        trial.result.require(step, "no_parent_session_keys", clean)
        self.history: list[dict[str, str]] = []
        self.tasks: list[asyncio.Task] = []
        if "--resume" in self.flags:
            self.restore(self.flags["--resume"], self.flags["--resume-session-at"])

    def restore(self, session: str, message: str) -> None:
        saved = chat.session_file(session)
        rows = [json.loads(line) for line in saved.read_text().splitlines()]
        ids = [row["uuid"] for row in rows]
        assert ids.count(message) == 1, "the saved chat has the message once"
        self.history = rows[: ids.index(message) + 1]

    def tokens(self) -> int:
        size = len(self.flags["--system-prompt"]) + sum(len(row["text"]) for row in self.history)
        return size // 3 + 5 * len(self.history)

    def write(self, data: bytes) -> None:
        text = json.loads(data)["message"]["content"][0]["text"]
        self.trial.check_step("ask")
        self.trial.asked += 1
        self.tasks.append(asyncio.get_running_loop().create_task(self.answer(text)))

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        if self.trial.injected != "silent":
            self.finish(0)

    def finish(self, code: int) -> None:
        super().finish(code)
        for task in self.tasks:
            if task is not asyncio.current_task():
                task.cancel()

    async def readline(self) -> bytes:
        return await self.lines.get()

    def emit(self, event: dict) -> None:
        self.lines.put_nowait((json.dumps(event) + "\n").encode())

    def result_event(self, text: str, tokens: int, *, failed: bool = False) -> None:
        usage = {"cache_read_input_tokens": tokens // 2, "input_tokens": tokens - tokens // 2}
        usage["output_tokens"] = len(text)
        usage["iterations"] = [{"type": "message", **usage}]
        kind = "error_during_execution" if failed else "success"
        self.emit(
            {"type": "result", "subtype": kind, "is_error": failed, "result": text, "usage": usage}
        )

    def add(self, role: str, text: str) -> str:
        name = str(uuid.UUID(int=self.trial.rng.getrandbits(128)))
        self.history.append({"uuid": name, "role": role, "text": text})
        return name

    def fault_now(self) -> str:
        trial = self.trial
        if trial.fault not in CHAT_FAULTS or not trial.due(trial.fault, trial.asked):
            return ""
        if trial.fault == "wrong_tokens" and ("--resume" not in self.flags or trial.asked != 1):
            return ""
        next_action = trial.plan[0] if trial.plan else ""
        if trial.fault == "quota" and next_action.split(" ")[0] in (
            "",
            "malformed",
            "TASK",
            "CANNOT",
        ):
            return ""
        trial.inject(trial.fault)
        return trial.fault

    async def answer(self, text: str) -> None:
        trial = self.trial
        await asyncio.sleep(trial.rng.uniform(1, 40))
        self.add("user", text)
        tokens, fault = self.tokens(), self.fault_now()
        used = 0.85 if fault == "quota" else 0.35
        windows = {"seven_day": {"utilization": used}}
        self.emit({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": windows}})
        windows = {"five_hour": {"utilization": 0.2}}
        self.emit({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": windows}})
        if fault == "silent":
            return
        if fault == "ended":
            self.lines.put_nowait(b"")
            return
        if fault == "call_failed" or (fault == "flagged" and self.stays_on_model):
            reason = "flagged" if fault == "flagged" else "overloaded"
            self.result_event(reason, tokens, failed=True)
            return
        switched = fault in ("other_model", "flagged")
        model = {"model": OTHER_MODEL if switched else MODEL}
        reply = "" if fault == "no_text" else trial.say()
        name = self.add("assistant", reply)
        self.emit(
            {
                "type": "assistant",
                "uuid": name,
                "message": {} if fault == "no_model_name" else model,
            }
        )
        self.result_event(reply, tokens + 7 * (fault == "wrong_tokens"))
        if fault in ("", "quota", "wrong_tokens"):
            trial.replies += 1
        if self.keeps_file:
            saved = chat.session_file(self.flags["--session-id"])
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_text("".join(json.dumps(row) + "\n" for row in self.history))


class FakeEnvironment:
    def __init__(self, trial: Trial, folder: Path) -> None:
        self.trial = trial
        self.environment_dir = folder

    async def exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        trial, container = self.trial, self.trial.container
        await asyncio.sleep(trial.rng.uniform(0.1, 5))
        if command == BASELINE:
            return ExecResult(stdout="1 7 ", return_code=0)
        if command == "cat /etc/hostname":
            return ExecResult(stdout=f"{container.name}\n", return_code=0)
        line = next(line for line in command.splitlines() if line.startswith("timeout "))
        words = shlex.split(line)
        assert words[:3] == ["timeout", "-k", "5"] and words[4:6] == ["bash", "-c"]
        assert timeout_sec is not None and timeout_sec > int(words[3])
        trial.executed += 1
        trial.check_step("exec")
        if trial.due("container_lost", trial.executed):
            trial.inject("container_lost")
            container.lost = True
        if container.lost:
            raise RuntimeError("No such container")
        if trial.due("command_hangs", trial.executed):
            trial.inject("command_hangs")
            await asyncio.sleep(timeout_sec)
            raise RuntimeError(f"Command timed out after {timeout_sec} seconds")
        return await self.shell(words[6], int(words[3]))

    async def shell(self, command: str, limit: int) -> ExecResult:
        container, words = self.trial.container, command.split()
        assert words[0] in ("echo", "noise", "sleep", "finish"), command
        container.log.append(command)
        if words[0] == "sleep":
            await asyncio.sleep(min(limit, int(words[1])))
            stopped = int(words[1]) > limit
            return ExecResult(stdout=f"{MARK}{MARK}", return_code=124 if stopped else 0)
        if words[0] == "finish":
            container.grade = words[1]
        output = "x" * 20_000 if words[0] == "noise" else f"{command}\n"
        tail = output[HEAD_BYTES:][-TAIL_BYTES:]
        return ExecResult(stdout=f"{output[:HEAD_BYTES]}{MARK}{tail}{MARK}", return_code=0)


@contextlib.contextmanager
def patched(*changes: tuple[Any, str, Any]) -> Iterator[None]:
    before = [(target, name, getattr(target, name)) for target, name, _ in changes]
    for target, name, value in changes:
        setattr(target, name, value)
    try:
        yield
    finally:
        for target, name, value in before:
            setattr(target, name, value)


@contextlib.contextmanager
def fake_services(trial: Trial, home: Path) -> Iterator[None]:
    async def spawn(program: str, *args: str, **options: Any) -> FakeProcess:
        assert program in ("claude", "docker"), f"unexpected program {program}"
        return FakeClaude(trial, args, options) if program == "claude" else FakeDocker(trial, args)

    async def watched(
        model: Any, execute: Any, snapshot: Any, record: play.Record, cap: int, strip: bool
    ) -> None:
        trial.record = record
        await play.play(model, execute, snapshot, record, cap, strip)

    with patched(
        (asyncio, "create_subprocess_exec", spawn),
        (uuid, "uuid4", lambda: uuid.UUID(int=trial.rng.getrandbits(128), version=4)),
        (Path, "home", lambda: home),
        (chat, "EMPTY_DIR", home / "empty"),
        (harbor_agent, "play", watched),
    ):
        yield

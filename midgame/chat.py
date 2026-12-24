import asyncio
import contextlib
import json
import os
import re
import shlex
from dataclasses import dataclass, replace
from pathlib import Path

from midgame.runs import dig, number
from midgame.stops import Signs, Watch

LINE_BYTES_MAX = 8 * 1024 * 1024
REPLY_TIMEOUT_SEC = 300
EVENTS_PER_REPLY_MAX = 2000
QUOTA_STOP = 0.80
EMPTY_DIR = Path("/tmp/midgame-empty")
CLI = shlex.split(
    "claude -p --tools '' --strict-mcp-config --mcp-config '{\"mcpServers\":{}}' --setting-sources ''"
    " --input-format stream-json --output-format stream-json --verbose"
)
MEASURED_SETTINGS = json.dumps({"switchModelsOnFlag": False}, separators=(",", ":"))
PARENT_KEYS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")
SAME_CONTEXT_ON_EVERY_MACHINE = {
    "CLAUDE_CODE_DISABLE_ENVIRONMENT_INFO": "1",
    "CLAUDE_CODE_DISABLE_CURRENT_DATE": "1",
}


def clean_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in PARENT_KEYS}
    return {**env, **SAME_CONTEXT_ON_EVERY_MACHINE}


class ChatError(RuntimeError):
    pass


@dataclass(frozen=True)
class Reply:
    text: str
    message: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    signs: Signs = Signs()


@dataclass(frozen=True)
class Branch:
    session: str
    message: str


def session_file(session: str) -> Path:
    assert re.fullmatch(r"[0-9a-f-]{36}", session), f"not a session id: {session!r}"
    folder = re.sub(r"[^A-Za-z0-9]", "-", str(EMPTY_DIR.resolve()))
    return Path.home() / ".claude" / "projects" / folder / f"{session}.jsonl"


def user_event(text: str) -> dict:
    assert text.strip(), "a user message needs text"
    return {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def weekly_use(event: dict, before: float | None) -> float | None:
    assert event.get("type") == "rate_limit_event"
    told = dig(event, "rate_limit_info", "unifiedWindows", "seven_day", "utilization")
    if isinstance(told, str):
        with contextlib.suppress(ValueError):
            told = float(told)
    told = number(told)
    return before if told is None else float(told)


def read_reply(event: dict, message: str) -> Reply:
    assert event.get("type") == "result"
    if event.get("is_error") or event.get("subtype") != "success":
        raise ChatError(
            f"model call failed: {str(event.get('result') or event.get('subtype'))[:300]}"
        )
    text = str(event.get("result") or "")
    if not text.strip() or not message:
        raise ChatError("model call returned no text")
    usage = event.get("usage") or {}
    cached = int(usage.get("cache_read_input_tokens") or 0)
    written = int(usage.get("cache_creation_input_tokens") or 0)
    fresh = int(usage.get("input_tokens") or 0)
    spent = int(usage.get("output_tokens") or 0)
    return Reply(text, message, cached + written + fresh, cached, spent)


class ClaudeChat:
    def __init__(self, model: str, system: str, *, session: str, branch: Branch | None) -> None:
        assert model and system
        assert session_file(session)
        self.model = model
        self.system = system
        self.session = session
        self.branch = branch
        self.quota_used: float | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.watch = Watch()
        self.failed = False

    def command(self) -> list[str]:
        start = ["--session-id", self.session]
        if self.branch:
            start = ["--resume", self.branch.session, "--fork-session", "--no-session-persistence"]
            start += ["--resume-session-at", self.branch.message]
        fixed = ["--settings", MEASURED_SETTINGS, "--model", self.model]
        return [*CLI, *fixed, "--system-prompt", self.system, *start]

    async def open(self) -> None:
        assert self.process is None, "a chat opens once"
        EMPTY_DIR.mkdir(exist_ok=True)
        self.process = await asyncio.create_subprocess_exec(
            *self.command(),
            cwd=EMPTY_DIR,
            env=clean_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=LINE_BYTES_MAX,
        )

    async def ask(self, text: str) -> Reply:
        assert self.process is not None and self.process.stdin is not None
        self.watch.begin()
        self.failed = True
        self.process.stdin.write((json.dumps(user_event(text), ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()
        try:
            reply = await asyncio.wait_for(self.next_reply(), REPLY_TIMEOUT_SEC)
            self.failed = False
            return replace(reply, signs=self.watch.signs)
        except TimeoutError as error:
            raise ChatError(f"no reply in {REPLY_TIMEOUT_SEC} s") from error
        except ChatError:
            if self.process.stdout is not None:
                await self.watch.rest(self.process.stdout)
            raise

    def check_model(self, event: dict) -> str:
        assert event.get("type") == "assistant"
        answered = (event.get("message") or {}).get("model") or "an unnamed model"
        if answered != self.model:
            raise ChatError(f"{answered} answered, not {self.model}")
        return str(event.get("uuid") or "")

    def ending(self) -> dict | None:
        return self.watch.ending() if self.failed or self.watch.refused else None

    async def next_reply(self) -> Reply:
        assert self.process is not None and self.process.stdout is not None
        message = ""
        for _ in range(EVENTS_PER_REPLY_MAX):
            line = await self.process.stdout.readline()
            if not line:
                raise ChatError("the model process ended before its reply")
            event = json.loads(line)
            self.watch.see(event)
            if event.get("type") == "assistant":
                message = self.check_model(event)
            if event.get("type") == "rate_limit_event":
                self.quota_used = weekly_use(event, self.quota_used)
            if event.get("type") == "result":
                return read_reply(event, message)
        raise ChatError(f"more than {EVENTS_PER_REPLY_MAX} events without a reply")

    async def close(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), 10)
        if process.returncode is None:
            process.kill()
            await process.wait()

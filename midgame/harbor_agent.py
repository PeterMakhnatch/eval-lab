import asyncio
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from midgame.chat import QUOTA_STOP, Branch, ChatError, ClaudeChat, session_file
from midgame.keep_one import KeepOne
from midgame.play import (
    CHAT_FILE,
    RECORD_FILE,
    START_FILE,
    SYSTEM,
    Call,
    Record,
    first_message,
    play,
)
from midgame.shell import BASELINE, COMMAND_TIMEOUT_SEC, Outcome, unwrap, wrap
from midgame.stops import Signs, token_check

DOCKER_TIMEOUT_SEC = 300
KEEP_AFTER_COMPOSE_DOWN = "LABEL com.docker.compose.project=midgame-snapshot"


class FirstRequestUnknownError(ChatError):
    pass


async def docker(*args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), DOCKER_TIMEOUT_SEC)
    except TimeoutError as error:
        raise RuntimeError(f"docker {args[0]} gave no answer in {DOCKER_TIMEOUT_SEC} s") from error
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {err.decode(errors='replace')[:300]}")
    return out.decode().strip()


class MidgameAgent(BaseAgent):
    def __init__(
        self,
        logs_dir: Path,
        *args,
        steps_max: int = 24,
        record: bool = False,
        resume: bool = False,
        record_one: str | None = None,
        record_final: bool = False,
        strip_tags: bool = False,
        first_request_check: bool = False,
        **kwargs,
    ):
        super().__init__(logs_dir, *args, **kwargs)
        self.steps_max = int(steps_max)
        self.record = bool(record)
        self.restore = bool(resume)
        if record_one is not None and (record or resume):
            raise ValueError("record_one works only without record and without resume")
        if record_final and record_one is None:
            raise ValueError("record_final works only with record_one")
        if not isinstance(strip_tags, bool):
            raise ValueError("strip_tags needs true or false")
        if not isinstance(first_request_check, bool):
            raise ValueError("first_request_check needs true or false")
        self.strip_tags = strip_tags
        self.first_request_check = first_request_check
        self.record_final = bool(record_final)
        trial = self.logs_dir.parent.name
        self.run_tag = trial.lower().replace("__", "-")
        self.keeper = (
            None
            if record_one is None
            else KeepOne(self.run_tag, str(record_one), trial, docker, self.commit)
        )
        self.baseline = ""
        self.container = ""

    @staticmethod
    def name() -> str:
        return "midgame"

    def version(self) -> str:
        return "0.1.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        self.baseline = ((await environment.exec(BASELINE)).stdout or "").strip()
        self.container = ((await environment.exec("cat /etc/hostname")).stdout or "").strip()
        assert self.baseline.startswith("1"), f"unexpected process list: {self.baseline!r}"
        known = await docker("inspect", "--format", "{{.Id}}", self.container)
        assert known.startswith(self.container), "the host name is not the container id"

    async def commit(self, image: str) -> None:
        await docker("commit", "--change", KEEP_AFTER_COMPOSE_DOWN, self.container, image)

    async def snapshot(self, step: int) -> str:
        if self.keeper is not None and step > 0:
            return await self.keeper.after_step(step)
        if not self.record:
            return ""
        image = f"midgame/{self.run_tag}:step-{step}"
        await self.commit(image)
        return image

    async def end(self, chat: ClaudeChat, record: Record, played: bool) -> None:
        try:
            try:
                await chat.close()
            except Exception as error:
                record.cleanup_problem = f"{type(error).__name__}: {str(error)[:200]}"
                if played:
                    raise
            if self.keeper is not None:
                await self.keeper.finish(len(record.calls), self.record_final and played)
        finally:
            images = self.keeper.as_dict() if self.keeper is not None else {}
            (self.logs_dir / RECORD_FILE).write_text(
                json.dumps(record.as_dict() | images, ensure_ascii=False)
            )

    def begin(self, instruction: str, folder: Path) -> tuple[Record, Branch | None, int]:
        session = str(uuid.uuid4())
        start: dict[str, Any] = (
            json.loads((folder / START_FILE).read_text()) if self.restore else {"step": 0}
        )
        if start["step"] == 0:
            return Record(session, [first_message(instruction)], 0), None, 0
        assert start["history"][0] == first_message(instruction), "the saved chat has another task"
        saved = session_file(start["session"])
        if not saved.exists():
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(folder / CHAT_FILE, saved)
        branch = Branch(start["session"], start["message"])
        return Record(session, start["history"], start["step"]), branch, start["next_input_tokens"]

    def check_tokens(self, first: Call, wanted: int) -> dict:
        signs = Signs(**(first.signs or {}))
        return token_check(first.input_tokens, signs, wanted, self.first_request_check)

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        record, branch, expected = self.begin(instruction, environment.environment_dir)
        assert self.model_name, "the agent needs a model name"
        model = self.model_name.split("/")[-1]
        chat = ClaudeChat(model, SYSTEM, session=record.session, branch=branch)

        async def execute(command: str) -> Outcome:
            used = chat.quota_used
            if used is not None and used >= QUOTA_STOP:
                raise ChatError(f"stopped at {used:.0%} of the weekly quota")
            limit = COMMAND_TIMEOUT_SEC + 60
            result = await environment.exec(wrap(command, self.baseline), timeout_sec=limit)
            return unwrap((result.stdout or "") + (result.stderr or ""), result.return_code)

        await self.snapshot(0)
        await chat.open()
        played = False
        try:
            await play(chat, execute, self.snapshot, record, self.steps_max, self.strip_tags)
            played = True
        finally:
            record.ending = chat.ending()
            if branch and record.calls:
                record.token_check = self.check_tokens(record.calls[0], expected)
            await self.end(chat, record, played)
        if self.keeper is not None and self.keeper.problems:
            raise RuntimeError(self.keeper.problems[0])
        check = record.token_check or {"outcome": "good"}
        if check["outcome"] == "unknown":
            raise FirstRequestUnknownError(f"the first request is not known: {check['reason']}")
        if check["outcome"] == "bad":
            seen = "an unknown number of" if check["seen"] is None else check["seen"]
            raise ChatError(f"the restored chat has {seen} tokens, not {expected}")
        if self.record or self.keeper is not None:
            shutil.copyfile(session_file(record.session), self.logs_dir / CHAT_FILE)
        context.n_input_tokens = record.tokens("input_tokens")
        context.n_cache_tokens = record.tokens("cached_tokens")
        context.n_output_tokens = record.tokens("output_tokens")
        context.metadata = {
            "outcome": record.outcome,
            "calls": len(record.calls),
            "quota_used": chat.quota_used,
        }

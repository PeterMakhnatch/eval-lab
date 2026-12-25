import asyncio
import contextlib
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import replace

from midgame.chat import Branch, ChatError, ClaudeChat, Reply
from midgame.runs import dig
from midgame.stops import Watch, spent_of

REPLY_SECONDS_MIN, REPLY_SECONDS_MAX = 10, 300
ATTEMPTS_MAX, RESUMES_MAX = 3, 20
CUT_NAME, EMPTY_NAME = "MIXSWARM_CUT_CALLS", "MIXSWARM_EMPTY_CALLS"
CUT_SECONDS, TEST_CALLS_MAX = 0.5, 20
NO_TEXT = "model call returned no text"
NOT_SAVED = "--no-session-persistence"


def planned_calls(name: str) -> tuple[int, ...]:
    assert name in (CUT_NAME, EMPTY_NAME)
    text = os.environ.get(name, "")
    if not text:
        return ()
    if not re.fullmatch(r"[1-9][0-9]{0,2}(,[1-9][0-9]{0,2})*", text):
        raise ValueError(f"{name} needs call numbers with a comma between them")
    calls = tuple(int(part) for part in text.split(","))
    if len(calls) > TEST_CALLS_MAX:
        raise ValueError(f"{name} needs at most {TEST_CALLS_MAX} call numbers")
    if any(calls.count(call) >= ATTEMPTS_MAX for call in calls):
        raise ValueError(f"{name} needs each call number at most {ATTEMPTS_MAX - 1} times")
    return calls


def no_check() -> None:
    return None


class SwarmWatch(Watch):
    def __init__(self, model: str) -> None:
        super().__init__(model)
        self.models: set[str] = set()

    def begin(self) -> None:
        super().begin()
        self.result: dict | None = None

    def see_answer(self, event: dict) -> None:
        super().see_answer(event)
        self.models.add(str(dig(event, "message", "model") or "no name"))

    def see_result(self, event: dict) -> None:
        super().see_result(event)
        self.result = event


class SwarmChat(ClaudeChat):
    def __init__(self, model: str, system: str, *, session: str, branch: Branch | None) -> None:
        super().__init__(model, system, session=session, branch=branch)
        self.watch: SwarmWatch = SwarmWatch(model)
        self.problem: ChatError | None = None
        self.message = ""

    def command(self) -> list[str]:
        words = super().command()
        if self.branch is None:
            return words
        assert words.count(NOT_SAVED) == 1 and "--session-id" not in words
        return [*(word for word in words if word != NOT_SAVED), "--session-id", self.session]

    def models_seen(self) -> set[str]:
        return self.watch.models

    def check_model(self, event: dict) -> str:
        self.message = super().check_model(event)
        return self.message

    async def next_reply(self) -> Reply:
        self.message = ""
        try:
            return await super().next_reply()
        except ChatError as error:
            empty = self.empty_reply(error)
            if empty is None:
                self.problem = error
                raise
            return empty

    def empty_reply(self, error: ChatError) -> Reply | None:
        result = self.watch.result
        if str(error) != NO_TEXT or self.watch.cause is not None or not self.message:
            return None
        assert result is not None and not str(result.get("result") or "").strip()
        if result.get("is_error") or result.get("api_error_status") is not None:
            return None
        return Reply("", self.message, *spent_of(result.get("usage") or {}))

    def silent(self) -> bool:
        return self.problem is None and self.watch.cause is None

    async def stop(self) -> None:
        if self.process is not None:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
        await self.close()


class SteadyChat:
    def __init__(
        self,
        model: str,
        system: str,
        *,
        session: str,
        reply_seconds: int,
        cuts: tuple[int, ...] = (),
        empties: tuple[int, ...] = (),
        start: Branch | None = None,
    ) -> None:
        assert REPLY_SECONDS_MIN <= reply_seconds <= REPLY_SECONDS_MAX
        self.model, self.system, self.session = model, system, session
        self.reply_seconds, self.cuts, self.empties = reply_seconds, cuts, empties
        self.inner = SwarmChat(model, system, session=session, branch=start)
        self.before_resume: Callable[[], None] = no_check
        self.first_asks = 0
        self.earlier_quota: float | None = None
        self.earlier_models: set[str] = set()
        self.message = start.message if start else ""
        self.replied_in = start.session if start else ""
        self.calls = 0
        self.resumes: list[dict] = []

    @property
    def quota_used(self) -> float | None:
        now = self.inner.quota_used
        return self.earlier_quota if now is None else now

    @property
    def models_seen(self) -> list[str]:
        return sorted(self.earlier_models | self.inner.models_seen())

    def ending(self) -> dict | None:
        return self.inner.ending()

    async def open(self) -> None:
        await self.inner.open()

    async def close(self) -> None:
        await self.inner.close()

    async def ask(self, text: str) -> Reply:
        self.calls += 1
        clock = asyncio.get_running_loop().time
        for attempt in range(1, ATTEMPTS_MAX):
            started = clock()
            reply = await self.early_try(text, attempt)
            if reply is not None:
                break
            await self.leave(round(clock() - started, 3))
        else:
            reply = await self.send(text)
        self.message, self.replied_in = reply.message, self.session
        return replace(reply, text="") if self.calls in self.empties else reply

    async def send(self, text: str) -> Reply:
        self.first_asks += self.calls == 1
        return await self.inner.ask(text)

    async def leave(self, waited: float) -> None:
        await self.inner.stop()
        if len(self.resumes) >= RESUMES_MAX:
            limit = f"after {RESUMES_MAX} resumes, the limit for 1 chat"
            raise ChatError(f"no reply in {waited:.0f} s {limit}")
        self.before_resume()
        self.resumes.append({"call": self.calls, "waited_seconds": waited})
        await self.resume()

    async def early_try(self, text: str, attempt: int) -> Reply | None:
        cut = attempt <= self.cuts.count(self.calls)
        limit = CUT_SECONDS if cut else self.reply_seconds
        job = asyncio.ensure_future(self.send(text))
        try:
            await asyncio.wait({job}, timeout=limit)
            if not job.done() and not self.inner.silent():
                await asyncio.wait({job})
        finally:
            if not job.done():
                job.cancel()
                await asyncio.wait({job})
        if job.cancelled():
            return None
        error = job.exception()
        late = isinstance(error, ChatError) and isinstance(error.__cause__, TimeoutError)
        return None if late and self.inner.silent() else job.result()

    async def resume(self) -> None:
        self.earlier_quota = self.quota_used
        self.earlier_models = set(self.models_seen)
        branch = Branch(self.replied_in, self.message) if self.message else None
        self.session = str(uuid.uuid4())
        self.inner = SwarmChat(self.model, self.system, session=self.session, branch=branch)
        await self.inner.open()

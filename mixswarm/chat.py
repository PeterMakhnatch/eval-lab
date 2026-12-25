import asyncio
import contextlib
import os
import re
import uuid
from collections.abc import Callable

from midgame.chat import Branch, ChatError, ClaudeChat, Reply

REPLY_SECONDS_MIN, REPLY_SECONDS_MAX = 10, 300
RESUMES_MAX = 20
CUT_NAME, CUT_SECONDS, CUT_CALLS_MAX = "MIXSWARM_CUT_CALLS", 0.5, 20
NOT_SAVED = "--no-session-persistence"


def cut_calls() -> tuple[int, ...]:
    text = os.environ.get(CUT_NAME, "")
    if not text:
        return ()
    if not re.fullmatch(r"[1-9][0-9]{0,2}(,[1-9][0-9]{0,2})*", text):
        raise ValueError(f"{CUT_NAME} needs call numbers with a comma between them")
    calls = tuple(int(part) for part in text.split(","))
    if len(calls) > CUT_CALLS_MAX:
        raise ValueError(f"{CUT_NAME} needs at most {CUT_CALLS_MAX} call numbers")
    return calls


def no_check() -> None:
    return None


class SwarmChat(ClaudeChat):
    def __init__(self, model: str, system: str, *, session: str, branch: Branch | None) -> None:
        super().__init__(model, system, session=session, branch=branch)
        self.problem: ChatError | None = None

    def command(self) -> list[str]:
        words = super().command()
        if self.branch is None:
            return words
        assert words.count(NOT_SAVED) == 1 and "--session-id" not in words
        return [*(word for word in words if word != NOT_SAVED), "--session-id", self.session]

    async def next_reply(self) -> Reply:
        try:
            return await super().next_reply()
        except ChatError as error:
            self.problem = error
            raise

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
    ) -> None:
        assert REPLY_SECONDS_MIN <= reply_seconds <= REPLY_SECONDS_MAX
        self.model, self.system, self.session = model, system, session
        self.reply_seconds, self.cuts = reply_seconds, cuts
        self.inner = SwarmChat(model, system, session=session, branch=None)
        self.before_resume: Callable[[], None] = no_check
        self.earlier_quota: float | None = None
        self.message = ""
        self.calls = 0
        self.resumes: list[dict] = []

    @property
    def quota_used(self) -> float | None:
        now = self.inner.quota_used
        return self.earlier_quota if now is None else now

    def ending(self) -> dict | None:
        return self.inner.ending()

    async def open(self) -> None:
        await self.inner.open()

    async def close(self) -> None:
        await self.inner.close()

    async def ask(self, text: str) -> Reply:
        self.calls += 1
        clock = asyncio.get_running_loop().time
        started = clock()
        reply = await self.first_try(text)
        if reply is None:
            waited = round(clock() - started, 3)
            await self.inner.stop()
            if len(self.resumes) >= RESUMES_MAX:
                limit = f"after {RESUMES_MAX} resumes, the limit for 1 chat"
                raise ChatError(f"no reply in {waited:.0f} s {limit}")
            self.before_resume()
            self.resumes.append({"call": self.calls, "waited_seconds": waited})
            await self.resume()
            reply = await self.inner.ask(text)
        self.message = reply.message
        return reply

    async def first_try(self, text: str) -> Reply | None:
        limit = CUT_SECONDS if self.calls in self.cuts else self.reply_seconds
        job = asyncio.ensure_future(self.inner.ask(text))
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
        branch = Branch(self.session, self.message) if self.message else None
        self.session = str(uuid.uuid4())
        self.inner = SwarmChat(self.model, self.system, session=self.session, branch=branch)
        await self.inner.open()

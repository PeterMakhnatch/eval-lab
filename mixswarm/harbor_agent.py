import asyncio
import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from midgame.chat import QUOTA_STOP, ChatError, ClaudeChat, Reply
from midgame.play import STEPS_MAX, SYSTEM, Record, first_message, play
from midgame.shell import BASELINE, COMMAND_TIMEOUT_SEC, Outcome, unwrap
from mixswarm import box

SEATS_MAX = 8
RECORD_FILE, QUEUE_FILE = "swarm-record.json", "swarm-queue.jsonl"
CHECKOUT_FILES = {"tar": "swarm-checkout.tar.gz", "listing": "swarm-checkout.txt"}
TEAM_FILE = Path(__file__).with_name("team.txt")
SWITCH = {"on": True, "off": False, "true": True, "false": False}
SETUP_TIMEOUT_SEC = 60


class SwarmError(RuntimeError):
    pass


class QuotaStop(ChatError):
    pass


def told(error: BaseException) -> str:
    return f"{type(error).__name__}: {str(error)[:300]}"


async def no_snapshot(step: int) -> str:
    return ""


@dataclass
class Seat:
    name: str
    model: str
    chat: Any
    record: Record
    ending: str = "open"
    error: Exception | None = None
    steps: list[dict] = field(default_factory=list)
    asked_at: list[float] = field(default_factory=list)
    started_at: float = 0.0
    ended_at: float = 0.0
    released: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        names = ("input_tokens", "cached_tokens", "output_tokens")
        return {
            "seat": self.name,
            "model": self.model,
            "ending": self.ending,
            "error": told(self.error) if self.error else None,
            "service_ending": self.record.ending,
            "asks": len(self.asked_at),
            "calls": len(self.record.calls),
            "tokens": {name: self.record.tokens(name) for name in names},
            "asked_at": self.asked_at,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "claims_given_back": self.released,
            "problems": self.problems,
            "steps": self.steps,
        }


class SwarmAgent(BaseAgent):
    def __init__(
        self,
        logs_dir: Path,
        *args,
        seats: str = "",
        steps_max: int | str = 24,
        queue: str | bool = "",
        **kwargs,
    ):
        super().__init__(logs_dir, *args, **kwargs)
        self.models = [name.strip() for name in str(seats).split(",")]
        if not 1 <= len(self.models) <= SEATS_MAX or not all(self.models):
            raise ValueError(f"seats needs 1 to {SEATS_MAX} model names with a comma between them")
        self.steps_max = int(steps_max)
        if not 0 < self.steps_max <= STEPS_MAX:
            raise ValueError(f"steps_max needs a number from 1 to {STEPS_MAX}")
        choice = str(queue).lower() or ("on" if len(self.models) > 1 else "off")
        if choice not in SWITCH:
            raise ValueError("queue needs on or off")
        self.queue = SWITCH[choice]
        self.baseline = self.checkout = ""
        self.seats: list[Seat] = []
        self.clock = (0.0, 0.0)

    @staticmethod
    def name() -> str:
        return "mixswarm"

    def version(self) -> str:
        return "0.1.0"

    def make_chat(self, seat: int, model: str, session: str) -> Any:
        return ClaudeChat(model, SYSTEM, session=session, branch=None)

    def now(self) -> float:
        wall, loop = self.clock
        return round(wall + asyncio.get_running_loop().time() - loop, 3)

    async def setup(self, environment: BaseEnvironment) -> None:
        self.baseline = await box.ask(environment, BASELINE, SETUP_TIMEOUT_SEC)
        assert self.baseline.startswith("1"), f"unexpected process list: {self.baseline!r}"
        self.checkout = await box.ask_line(environment, "pwd", SETUP_TIMEOUT_SEC)
        if self.queue:
            await box.install(environment)

    def quota_used(self) -> float | None:
        known = [seat.chat.quota_used for seat in self.seats if seat.chat.quota_used is not None]
        return max(known, default=None)

    def guard(self, seat: Seat) -> None:
        used = self.quota_used()
        if used is not None and used >= QUOTA_STOP:
            raise QuotaStop(f"stopped at {used:.0%} of the weekly quota")

    async def ask(self, seat: Seat, text: str) -> Reply:
        self.guard(seat)
        seat.asked_at.append(self.now())
        return await seat.chat.ask(text)

    async def execute(self, seat: Seat, environment: BaseEnvironment, command: str) -> Outcome:
        self.guard(seat)
        row = {"at": self.now(), "command": command, "seconds": None, "code": None}
        seat.steps.append(row | {"output_chars": None})
        text = box.seat_wrap(command, self.baseline, len(self.seats))
        limit, env = COMMAND_TIMEOUT_SEC + 60, {"AGENT_ID": seat.name}
        result = await environment.exec(text, timeout_sec=limit, env=env)
        outcome = unwrap((result.stdout or "") + (result.stderr or ""), result.return_code)
        seconds = round(self.now() - row["at"], 3)
        seat.steps[-1] |= {
            "seconds": seconds,
            "code": outcome.code,
            "output_chars": len(outcome.output),
        }
        return outcome

    def make_seats(self, instruction: str) -> list[Seat]:
        text = first_message(instruction)
        if self.queue:
            team = TEAM_FILE.read_text(encoding="utf-8").rstrip("\n")
            text += team.format(others=len(self.models) - 1, units="units")
        rows = []
        for place, model in enumerate(self.models):
            session = str(uuid.uuid4())
            chat = self.make_chat(place, model.split("/")[-1], session)
            rows.append(Seat(f"a{place}", model, chat, Record(session, [text], 0)))
        return rows

    async def run_seat(self, seat: Seat, environment: BaseEnvironment) -> None:
        execute = partial(self.execute, seat, environment)
        seat.started_at = self.now()
        try:
            await seat.chat.open()
            player = SeatChat(self, seat)
            await play(player, execute, no_snapshot, seat.record, self.steps_max)
            seat.ending = seat.record.outcome
        except QuotaStop as error:
            seat.ending, seat.error = "quota", error
        except Exception as error:
            seat.ending, seat.error = "failed", error
        except asyncio.CancelledError:
            seat.ending = "cancelled"
            raise
        finally:
            seat.record.ending = seat.chat.ending()
            await self.end_seat(seat, environment)

    async def end_seat(self, seat: Seat, environment: BaseEnvironment) -> None:
        try:
            await seat.chat.close()
        except Exception as error:
            seat.problems.append(f"the chat did not close: {told(error)}")
        try:
            if seat.steps and seat.steps[-1]["code"] is None:
                await box.stop_seat(environment, seat.name)
        except Exception as error:
            seat.problems.append(f"the last command may still run: {told(error)}")
        try:
            if self.queue:
                await self.give_back(seat, environment)
        except Exception as error:
            seat.problems.append(f"the claims did not go back: {told(error)}")
        seat.ended_at = self.now()

    async def give_back(self, seat: Seat, environment: BaseEnvironment) -> None:
        seat.released = await box.end_agent(environment, seat.name, f"ended: {seat.ending}")

    def save(self, name: str, data: bytes) -> None:
        handle, path = tempfile.mkstemp(dir=self.logs_dir, prefix=".swarm-")
        with open(handle, "wb") as file:
            file.write(data)
        os.chmod(path, 0o644)
        target = self.logs_dir / name
        if target.is_dir() and not target.is_symlink():
            target.rename(f"{path}-{name}")
        os.replace(path, target)

    def save_record(self, queue: dict | None, checkout: dict | None) -> None:
        for seat in self.seats:
            chat = {key: value for key, value in seat.record.as_dict().items() if key != "session"}
            text = json.dumps(chat | {"seat": seat.name, "model": seat.model}, ensure_ascii=False)
            self.save(f"swarm-seat-{seat.name}.json", text.encode())
        found = {
            "version": 1,
            "options": {"seats": self.models, "steps_max": self.steps_max, "queue": self.queue},
            "started_at": self.clock[0],
            "ended_at": self.now(),
            "quota_used": self.quota_used(),
            "failed_seats": [seat.name for seat in self.seats if seat.error],
            "seats": [seat.as_dict() for seat in self.seats],
            "queue": queue,
            "checkout": checkout,
        }
        self.save(RECORD_FILE, json.dumps(found, ensure_ascii=False, indent=1).encode())

    async def finish(self, environment: BaseEnvironment) -> None:
        queue, checkout = None, None
        for seat in self.seats:
            if not seat.ended_at:
                seat.ending = "cancelled" if seat.ending == "open" else seat.ending
                await self.end_seat(seat, environment)
        self.save_record(queue, checkout)
        if self.queue:
            events: list[dict] = []
            try:
                found = await box.read_queue(environment)
                events = found.pop("events")
                queue = {**found, "events": len(events), "problem": ""}
            except Exception as error:
                queue = {"whole": False, "damaged": None, "events": 0, "problem": told(error)}
            self.save(QUEUE_FILE, "".join(f"{json.dumps(row)}\n" for row in events).encode())
        try:
            checkout, data = await box.save_checkout(environment, self.checkout)
            self.save(CHECKOUT_FILES[checkout["saved"]], data)
        except Exception as error:
            checkout = {"path": self.checkout, "saved": "", "problem": told(error)}
        self.save_record(queue, checkout)

    async def finish_whole(self, environment: BaseEnvironment) -> None:
        job = asyncio.ensure_future(self.finish(environment))
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            await job
            raise

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        self.clock = (time.time(), asyncio.get_running_loop().time())
        self.seats = self.make_seats(instruction)
        try:
            jobs = [self.run_seat(seat, environment) for seat in self.seats]
            ends = await asyncio.gather(*jobs, return_exceptions=True)
        finally:
            await self.finish_whole(environment)
        lost = [error for error in ends if error is not None]
        if lost:
            raise SwarmError(f"the swarm itself failed: {told(lost[0])}") from lost[0]
        self.report(context)
        self.judge()

    def report(self, context: AgentContext) -> None:
        def total(name: str) -> int | None:
            counts = [seat.record.tokens(name) for seat in self.seats]
            return None if None in counts else sum(count or 0 for count in counts)

        context.n_input_tokens = total("input_tokens")
        context.n_cache_tokens = total("cached_tokens")
        context.n_output_tokens = total("output_tokens")
        context.metadata = {
            "endings": {seat.name: seat.ending for seat in self.seats},
            "failed_seats": [seat.name for seat in self.seats if seat.error],
            "models": self.models,
            "calls": sum(len(seat.record.calls) for seat in self.seats),
            "quota_used": self.quota_used(),
        }

    def judge(self) -> None:
        failed = [seat for seat in self.seats if seat.error]
        stopped = [seat.error for seat in failed if isinstance(seat.error, QuotaStop)]
        if stopped and stopped[0]:
            raise stopped[0]
        if len(failed) == len(self.seats):
            first = failed[0].error
            assert first is not None
            if len(failed) == 1:
                raise first
            told_all = "; ".join(f"{seat.name}: {seat.error}" for seat in failed)
            raise SwarmError(f"every seat failed: {told_all[:600]}") from first


@dataclass(frozen=True)
class SeatChat:
    swarm: SwarmAgent
    seat: Seat

    async def ask(self, text: str) -> Reply:
        return await self.swarm.ask(self.seat, text)

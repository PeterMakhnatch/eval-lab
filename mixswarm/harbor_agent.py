import asyncio
import json
import os
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from midgame.chat import QUOTA_STOP, ChatError, Reply
from midgame.play import BLOCK, REMINDER, STEPS_MAX, Call, Record, Step, parse, play
from midgame.shell import BASELINE, COMMAND_TIMEOUT_SEC, Outcome, render, unwrap
from mixswarm import box, messages, patches
from mixswarm.chat import (
    CUT_NAME,
    EMPTY_NAME,
    REPLY_SECONDS_MAX,
    REPLY_SECONDS_MIN,
    SteadyChat,
    planned_calls,
)

SEATS_MAX = 8
RELAY_MAX = 8
BLOCKS_MAX = 8
NUDGE_MAX = 5
TOKENS = ("input_tokens", "cached_tokens", "output_tokens")
EMPTY_ROW_MAX = 3
RECORD_FILE, QUEUE_FILE = "swarm-record.json", "swarm-queue.jsonl"
CHECKOUT_FILES = {"tar": "swarm-checkout.tar.gz", "listing": "swarm-checkout.txt"}
BUDGETS = {"told": True, "hidden": False}
EXTRAS = {"told": True, "silent": False}
SNAPSHOTS = {"on": True, "off": False}
SWITCH = {"on": True, "off": False, "true": True, "false": False}
SETUP_TIMEOUT_SEC = 60


class SwarmError(RuntimeError):
    pass


class QuotaStop(ChatError):
    pass


class CommandCap(Exception):
    pass


def told(error: BaseException) -> str:
    return f"{type(error).__name__}: {str(error)[:300]}"


@dataclass
class Seat:
    name: str
    model: str
    chat: Any
    record: Record
    slot: int = 0
    turn: int = 1
    ending: str = "open"
    error: Exception | None = None
    steps: list[dict] = field(default_factory=list)
    asked_at: list[float] = field(default_factory=list)
    started_at: float = 0.0
    ended_at: float = 0.0
    empty_replies: list[int] = field(default_factory=list)
    blocks: list[int] = field(default_factory=list)
    dropped: list[int] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)
    batch: list[tuple[str, Outcome]] = field(default_factory=list)
    completes: list[dict] | None = None
    lost_patches: list[str] = field(default_factory=list)
    fixed: int = 0
    released: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def nudges(self) -> int:
        return sum(row["nudged"] for row in self.completes or ())

    def as_dict(self) -> dict:
        extra = [count for count in self.dropped if count]
        return {
            "seat": self.name,
            "slot": self.slot,
            "turn": self.turn,
            "model": self.model,
            "ending": self.ending,
            "error": told(self.error) if self.error else None,
            "service_ending": self.record.ending,
            "asks": len(self.asked_at),
            "calls": len(self.record.calls),
            "tokens": {name: self.record.tokens(name) for name in TOKENS},
            "resumes": self.chat.resumes,
            "empty_replies": self.empty_replies,
            "extra_blocks": {"replies": len(extra), "blocks": sum(extra)},
            "commands_run": len(self.steps),
            "models_seen": self.chat.models_seen,
            **({} if self.completes is None else {"completes": self.completes}),
            "asked_at": self.asked_at,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "claims_given_back": self.released,
            "problems": [*self.problems, *self.lost_patches],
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
        budget: str = "hidden",
        relay: int | str = 1,
        reply_seconds: int | str = REPLY_SECONDS_MAX,
        extra_blocks: str = "silent",
        blocks: int | str = 1,
        nudge: int | str = 0,
        snapshots: str = "off",
        start_patch: str = "",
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
        if budget not in BUDGETS:
            raise ValueError("budget needs told or hidden")
        self.budget = budget
        if extra_blocks not in EXTRAS:
            raise ValueError("extra_blocks needs told or silent")
        self.extra_blocks = extra_blocks
        self.blocks = int(str(blocks))
        if not 1 <= self.blocks <= BLOCKS_MAX:
            raise ValueError(f"blocks needs a number from 1 to {BLOCKS_MAX}")
        self.nudge = int(str(nudge))
        if not 0 <= self.nudge <= NUDGE_MAX:
            raise ValueError(f"nudge needs a number from 0 to {NUDGE_MAX}")
        if snapshots not in SNAPSHOTS or (self.nudge and not SNAPSHOTS[snapshots]):
            raise ValueError("snapshots needs on or off, and nudge above 0 needs on")
        self.snapshots = SNAPSHOTS[snapshots]
        self.start_patch = patches.read_start_patch(start_patch)
        self.system, self.reminder = (
            messages.system_text(self.blocks),
            messages.reminder(self.blocks),
        )
        self.relay = int(str(relay))
        if not 1 <= self.relay <= RELAY_MAX:
            raise ValueError(f"relay needs a number from 1 to {RELAY_MAX}")
        self.reply_seconds = int(str(reply_seconds))
        if not REPLY_SECONDS_MIN <= self.reply_seconds <= REPLY_SECONDS_MAX:
            span = f"{REPLY_SECONDS_MIN} to {REPLY_SECONDS_MAX}"
            raise ValueError(f"reply_seconds needs a number from {span}")
        self.cuts, self.empties = planned_calls(CUT_NAME), planned_calls(EMPTY_NAME)
        self.baseline = self.checkout = ""
        self.seats: list[Seat] = []
        self.clock = (0.0, 0.0)

    @staticmethod
    def name() -> str:
        return "mixswarm"

    def version(self) -> str:
        return "0.1.0"

    def make_chat(self, seat: int, model: str, session: str) -> Any:
        return SteadyChat(
            model,
            self.system,
            session=session,
            reply_seconds=self.reply_seconds,
            cuts=self.cuts,
            empties=self.empties,
        )

    def now(self) -> float:
        wall, loop = self.clock
        return round(wall + asyncio.get_running_loop().time() - loop, 3)

    async def setup(self, environment: BaseEnvironment) -> None:
        self.baseline = await box.ask(environment, BASELINE, SETUP_TIMEOUT_SEC)
        assert self.baseline.startswith("1"), f"unexpected process list: {self.baseline!r}"
        self.checkout = await box.ask_line(environment, "pwd", SETUP_TIMEOUT_SEC)
        if self.snapshots:
            await patches.keep_start(environment, self.checkout)
        if self.start_patch:
            await patches.apply(environment, self.checkout, self.start_patch)
        if self.queue:
            await box.install(environment)

    def quota_used(self) -> float | None:
        known = [seat.chat.quota_used for seat in self.seats if seat.chat.quota_used is not None]
        return max(known, default=None)

    def guard(self, seat: Seat) -> None:
        used = self.quota_used()
        if used is not None and used >= QUOTA_STOP:
            raise QuotaStop(f"stopped at {used:.0%} of the weekly quota")

    def used(self, seat: Seat) -> int:
        return len(seat.record.steps)

    def room(self, seat: Seat) -> int:
        return min(self.blocks, self.steps_max - self.used(seat))

    def check_cap(self, seat: Seat) -> None:
        if self.used(seat) >= self.steps_max:
            raise CommandCap

    async def ask(self, seat: Seat, environment: BaseEnvironment) -> Reply:
        self.settle(seat)
        self.check_cap(seat)
        self.guard(seat)
        text = self.completed(seat, seat.record.history[-1])
        for _ in range(self.nudge + 1):
            seat.asked_at.append(self.now())
            reply = await seat.chat.ask(text)
            self.choose(seat, reply.text)
            if not reply.text.strip():
                seat.empty_replies.append(len(seat.record.calls) + 1)
            if parse(reply.text)[0] != "done" or not self.snapshots:
                return reply
            if not await self.goes_on(seat, environment, reply):
                return reply
            text = seat.record.history[-1]
        raise AssertionError("a chat got more nudges than the option allows")

    def may_nudge(self, seat: Seat) -> bool:
        return seat.nudges() < self.nudge and self.used(seat) < self.steps_max

    def keep_reply(self, seat: Seat, reply: Reply) -> None:
        fresh, cached, spent = (getattr(reply, name) for name in TOKENS)
        call = Call(reply.message, fresh, cached, spent, asdict(reply.signs))
        seat.record.calls.append(call)
        seat.record.history.append(reply.text)

    async def goes_on(self, seat: Seat, environment: BaseEnvironment, reply: Reply) -> bool:
        assert seat.completes is not None
        tokens = {}
        for name in TOKENS:
            before, now = seat.record.tokens(name), getattr(reply, name)
            tokens[name] = None if before is None or now is None else before + now
        row: dict[str, Any] = {"call": len(seat.record.calls) + 1, "commands_run": len(seat.steps)}
        row |= {"at": self.now(), "tokens": tokens, "patch": None, "nudged": False}
        seat.completes.append(row)
        try:
            row["patch"] = await self.save_patch(seat, environment, len(seat.completes))
        except asyncio.CancelledError:
            self.keep_reply(seat, reply)
            raise
        if not self.may_nudge(seat):
            return False
        self.keep_reply(seat, reply)
        self.guard(seat)
        row["nudged"] = True
        text = messages.nudge(self.used(seat), self.steps_max, BUDGETS[self.budget])
        seat.record.history.append(text)
        return True

    async def save_patch(self, seat: Seat, environment: BaseEnvironment, place: int) -> str | None:
        name = f"swarm-complete-{seat.name}-{place}.patch"
        try:
            made = await patches.make_patch(environment, self.checkout, f"{seat.name}-{place}")
            data, problem = made
            self.save(name, data)
        except Exception as error:
            seat.lost_patches.append(f"{name} was not saved: {told(error)}")
            return None
        if problem:
            seat.lost_patches.append(f"{name} may not be whole: {problem}")
        return name

    def choose(self, seat: Seat, text: str) -> None:
        blocks, room = BLOCK.findall(text), self.room(seat)
        if self.blocks > 1:
            blocks = [block for block in blocks if block.strip()]
            room = room if parse(text)[0] == "command" else 0
        seat.plan = [block.strip("\n") for block in blocks[:room]]
        seat.blocks.append(len(blocks))
        seat.dropped.append(len(blocks) - len(seat.plan))

    async def run_blocks(self, seat: Seat, environment: BaseEnvironment, first: str) -> Outcome:
        assert seat.plan[:1] == [first] and not seat.batch
        for command in seat.plan:
            seat.batch.append((command, await self.execute(seat, environment, command)))
        return seat.batch[0][1]

    def settle(self, seat: Seat) -> None:
        record, batch, seat.batch = seat.record, seat.batch, []
        call = len(record.calls)
        fresh = len(record.steps) > seat.fixed
        if fresh:
            record.steps[-1] = replace(record.steps[-1], index=call)
        seat.fixed = len(record.steps)
        if record.steps and not record.steps[-1].command and record.history[-1] == REMINDER:
            record.history[-1] = self.reminder
            record.steps[-1] = replace(record.steps[-1], observation=self.reminder)
        if not batch or self.blocks == 1 or seat.blocks[-1] == 1:
            return
        if fresh:
            record.steps.pop()
            record.history[-1] = messages.several([row[1] for row in batch], seat.blocks[-1])
        reply = record.history[2 * call - 1]
        record.steps += [
            Step(call, reply, command, outcome.code, outcome.stopped, render(outcome), "")
            for command, outcome in batch
        ]
        seat.fixed = len(record.steps)

    async def check_row(self, seat: Seat, step: int) -> str:
        calls = len(seat.record.calls)
        assert step + seat.nudges() == calls, "a call for each step and each nudge"
        row = [*range(calls - EMPTY_ROW_MAX + 1, calls + 1)]
        if seat.empty_replies[-EMPTY_ROW_MAX:] == row:
            raise ChatError(f"empty reply {EMPTY_ROW_MAX} times in a row")
        return ""

    def completed(self, seat: Seat, text: str) -> str:
        record = seat.record
        if not record.steps or not record.steps[-1].command:
            return text
        alone = self.blocks == 1 or seat.blocks[-1] == 1
        assert text == record.history[-1]
        assert not alone or text == record.steps[-1].observation
        if EXTRAS[self.extra_blocks] and seat.dropped[-1]:
            text = messages.with_note(text, seat.blocks[-1], len(seat.plan))
        if BUDGETS[self.budget]:
            text = messages.with_count(text, self.used(seat), self.steps_max)
        record.history[-1] = text
        if alone:
            record.steps[-1] = replace(record.steps[-1], observation=text)
        return text

    async def execute(self, seat: Seat, environment: BaseEnvironment, command: str) -> Outcome:
        self.guard(seat)
        row = {"at": self.now(), "command": command, "seconds": None, "code": None}
        seat.steps.append(row | {"output_chars": None, "call": len(seat.record.calls)})
        text = box.seat_wrap(command, self.baseline, len(self.models))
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

    def make_seat(self, instruction: str, slot: int, turn: int) -> Seat:
        assert 0 <= slot < len(self.models) and turn >= 1
        budget = self.steps_max if BUDGETS[self.budget] else None
        others = len(self.models) - 1
        text = messages.opening(instruction, others, self.queue, turn, budget, self.blocks)
        model, session = self.models[slot], str(uuid.uuid4())
        chat = self.make_chat(slot, model.split("/")[-1], session)
        name = f"a{slot}" if turn == 1 else f"a{slot}r{turn}"
        seat = Seat(name, model, chat, Record(session, [text], 0), slot, turn)
        seat.completes = [] if self.snapshots else None
        chat.before_resume = partial(self.guard, seat)
        return seat

    def turns(self) -> range:
        return range(1, self.relay + 1)

    async def run_slot(self, first: Seat, instruction: str, environment: BaseEnvironment) -> None:
        seat = first
        for turn in self.turns():
            if turn > 1:
                if seat.problems:
                    reason = "; ".join(seat.problems)
                    seat.error = SwarmError(f"the next chat did not start: {reason}")
                    return
                seat = self.make_seat(instruction, first.slot, turn)
                self.seats.append(seat)
            await self.run_seat(seat, environment)
            if seat.error:
                return

    async def run_seat(self, seat: Seat, environment: BaseEnvironment) -> None:
        execute = partial(self.run_blocks, seat, environment)
        seat.started_at = self.now()
        try:
            await seat.chat.open()
            player = SeatChat(self, seat, environment)
            check_row = partial(self.check_row, seat)
            await play(player, execute, check_row, seat.record, self.steps_max)
            seat.ending = seat.record.outcome
        except CommandCap:
            seat.ending = seat.record.outcome = "cap"
        except QuotaStop as error:
            seat.ending, seat.error = "quota", error
        except Exception as error:
            seat.ending, seat.error = "failed", error
        except asyncio.CancelledError:
            seat.ending = "cancelled"
            raise
        finally:
            self.settle(seat)
            seat.record.ending = seat.chat.ending()
            await self.end_seat(seat, environment)

    async def end_seat(self, seat: Seat, environment: BaseEnvironment) -> None:
        try:
            await seat.chat.close()
        except Exception as error:
            seat.problems.append(f"the chat did not close: {told(error)}")
        try:
            if seat.steps and (self.relay > 1 or seat.steps[-1]["code"] is None):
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
            for step in chat["steps"]:
                step["call"] = step["index"]
            text = json.dumps(chat | {"seat": seat.name, "model": seat.model}, ensure_ascii=False)
            self.save(f"swarm-seat-{seat.name}.json", text.encode())
        found = {
            "version": 1,
            "options": {
                "seats": self.models,
                "steps_max": self.steps_max,
                "queue": self.queue,
                "budget": self.budget,
                "relay": self.relay,
                "reply_seconds": self.reply_seconds,
                "extra_blocks": self.extra_blocks,
                "blocks": self.blocks,
                **({"nudge": self.nudge} if self.nudge else {}),
                **({"snapshots": True} if self.snapshots else {}),
                **({"start_patch": self.start_patch.as_dict()} if self.start_patch else {}),
                **({"test_cut_calls": self.cuts} if self.cuts else {}),
                **({"test_empty_calls": self.empties} if self.empties else {}),
            },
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
        self.seats.sort(key=lambda seat: (seat.slot, seat.turn))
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
        self.seats = [self.make_seat(instruction, slot, 1) for slot in range(len(self.models))]
        try:
            jobs = [self.run_slot(seat, instruction, environment) for seat in self.seats]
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
        assert len({seat.slot for seat in failed}) == len(failed), "a slot fails once"
        if len(failed) == len(self.models):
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
    environment: BaseEnvironment

    async def ask(self, text: str) -> Reply:
        assert text == self.seat.record.history[-1]
        return await self.swarm.ask(self.seat, self.environment)

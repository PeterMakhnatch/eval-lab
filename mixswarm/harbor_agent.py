import asyncio
import json
import os
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from midgame.chat import QUOTA_STOP, ChatError, Reply
from midgame.play import BLOCK, REMINDER, Call, Record, Step, parse, play, strip_closing_tags
from midgame.shell import BASELINE, COMMAND_TIMEOUT_SEC, Outcome, render, unwrap
from mixswarm import box, messages, options, outside, patches
from mixswarm.chat import (
    CUT_NAME,
    EMPTY_NAME,
    REPLY_SECONDS_MAX,
    SteadyChat,
    planned_calls,
)
from mixswarm.saved import saved_reply_choice
from mixswarm.seat import TOKENS, Seat, told

SEATS_MAX = 8
EMPTY_ROW_MAX = 3
RECORD_FILE, QUEUE_FILE = "swarm-record.json", "swarm-queue.jsonl"
CHECKOUT_FILES = {"tar": "swarm-checkout.tar.gz", "listing": "swarm-checkout.txt"}
SETUP_TIMEOUT_SEC = 60


class SwarmError(RuntimeError):
    pass


class QuotaStop(ChatError):
    pass


class CommandCap(Exception):
    pass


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
        strip_tags: str = "off",
        teammates: str = "",
        nudge_told: int | str = 0,
        earlier: str = "hidden",
        nudge_kind: str = "told",
        resume_session: str = "",
        resume_message: str = "",
        first_message: str = "",
        first_count: int | str = "",
        outside_files: str = "off",
        start_files: str = "",
        **kwargs,
    ):
        super().__init__(logs_dir, *args, **kwargs)
        self.models = [name.strip() for name in str(seats).split(",")]
        if not 1 <= len(self.models) <= SEATS_MAX or not all(self.models):
            raise ValueError(f"seats needs 1 to {SEATS_MAX} model names with a comma between them")
        self.steps_max = options.number("steps_max", steps_max)
        self.queue = options.queue_choice(queue, len(self.models))
        self.teammates = options.teammates_choice(teammates, self.queue)
        self.tell_budget = options.switch("budget", budget)
        self.tell_extra = options.switch("extra_blocks", extra_blocks)
        self.budget, self.extra_blocks = budget, extra_blocks
        self.blocks = options.number("blocks", blocks)
        self.nudge = options.number("nudge", nudge)
        self.snapshots = options.switch("snapshots", snapshots)
        if self.nudge and not self.snapshots:
            raise ValueError("snapshots needs on or off, and nudge above 0 needs on")
        self.strip_tags = options.switch("strip_tags", strip_tags)
        self.start_patch = patches.read_start_patch(start_patch)
        self.outside_files = options.outside_files_choice(outside_files, self.snapshots)
        self.start_files = outside.read_start_files(start_files, self.start_patch is not None)
        self.nudge_told = options.nudge_told_choice(nudge_told, self.nudge)
        self.nudge_kind = options.nudge_kind_choice(nudge_kind, self.nudge_told)
        self.earlier = options.earlier_choice(earlier, self.start_patch is not None)
        self.system = messages.system_text(self.blocks)
        self.reminder = messages.reminder(self.blocks)
        self.relay = options.number("relay", relay)
        self.reply_seconds = options.number("reply_seconds", reply_seconds)
        self.saved = saved_reply_choice(
            resume_session, resume_message, first_message, str(first_count), self.saved_needs()
        )
        self.cuts, self.empties = planned_calls(CUT_NAME), planned_calls(EMPTY_NAME)
        self.baseline = self.checkout = ""
        self.seats: list[Seat] = []
        self.clock = (0.0, 0.0)

    def saved_needs(self) -> dict[str, bool]:
        return {
            "start_patch": self.start_patch is not None,
            "1 seat": len(self.models) == 1,
            "queue=off": not self.queue,
            "relay=1": self.relay == 1,
            "earlier=hidden": not self.earlier,
        }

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
            start=self.saved.branch() if self.saved else None,
        )

    def now(self) -> float:
        wall, loop = self.clock
        return round(wall + asyncio.get_running_loop().time() - loop, 3)

    async def setup(self, environment: BaseEnvironment) -> None:
        if self.saved:
            self.saved.check(self.models[0].split("/")[-1])
        self.baseline = await box.ask(environment, BASELINE, SETUP_TIMEOUT_SEC)
        assert self.baseline.startswith("1"), f"unexpected process list: {self.baseline!r}"
        self.checkout = await box.ask_line(environment, "pwd", SETUP_TIMEOUT_SEC)
        if self.snapshots:
            await patches.keep_start(environment, self.checkout)
        if self.outside_files:
            await outside.mark(environment)
        if self.start_patch:
            await patches.apply(environment, self.checkout, self.start_patch)
        if self.start_files:
            await outside.restore(environment, self.checkout, self.start_files)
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

    def tells_left(self, number: int) -> bool:
        assert number >= 1
        return 0 < self.nudge_told <= number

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
        if self.outside_files:
            row["files"] = None
        seat.completes.append(row)
        try:
            row["patch"] = await self.save_patch(seat, environment, len(seat.completes))
            if self.outside_files and row["patch"]:
                row["files"] = await self.save_files(seat, environment, len(seat.completes))
        except asyncio.CancelledError:
            self.keep_reply(seat, reply)
            raise
        if not self.may_nudge(seat):
            return False
        self.keep_reply(seat, reply)
        self.guard(seat)
        kind = self.nudge_kind if self.tells_left(seat.nudges() + 1) else "neutral"
        row["nudged"] = True
        if self.nudge_told:
            row["nudge_text"] = kind
        text = messages.nudge(self.used(seat), self.steps_max, self.tell_budget, kind)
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

    async def save_files(self, seat: Seat, environment: BaseEnvironment, place: int) -> dict:
        name, label = f"swarm-complete-{seat.name}-{place}.files.tar.gz", f"{seat.name}-{place}"
        try:
            found, data = await outside.take(environment, self.checkout, label)
            if data:
                self.save(name, data)
        except Exception as error:
            found, data = {"problem": f"not saved: {told(error)}"}, b""
        if found["problem"]:
            seat.lost_patches.append(f"{name}: {found['problem']}")
        return {"name": name if data else None, **found}

    def clean(self, command: str) -> tuple[str, int]:
        return strip_closing_tags(command) if self.strip_tags else (command, 0)

    def choose(self, seat: Seat, text: str) -> None:
        blocks, room = BLOCK.findall(text), self.room(seat)
        if self.blocks > 1:
            blocks = [block for block in blocks if block.strip()]
            room = room if parse(text)[0] == "command" else 0
        chosen = [self.clean(block.strip("\n")) for block in blocks[:room]]
        seat.plan = [command for command, _ in chosen]
        seat.tags = [removed for _, removed in chosen]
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
        counts = seat.tags if self.strip_tags else [None] * len(batch)
        record.steps += [
            Step(call, reply, command, outcome.code, outcome.stopped, render(outcome), "", tags)
            for (command, outcome), tags in zip(batch, counts, strict=False)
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
        if self.tell_extra and seat.dropped[-1]:
            text = messages.with_note(text, seat.blocks[-1], len(seat.plan))
        if self.tell_budget:
            text = messages.with_count(text, self.used(seat), self.steps_max)
        record.history[-1] = text
        if alone:
            record.steps[-1] = replace(record.steps[-1], observation=text)
        return text

    async def execute(self, seat: Seat, environment: BaseEnvironment, command: str) -> Outcome:
        self.guard(seat)
        row = {"at": self.now(), "command": command, "seconds": None, "code": None}
        seat.steps.append(row | {"output_chars": None, "call": len(seat.record.calls)})
        seat.steps[-1] |= seat.tag_count(len(seat.batch))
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

    def first_text(self) -> str:
        assert self.saved is not None
        kind, count = self.saved.kind, self.saved.count
        return messages.nudge(0, self.steps_max, self.tell_budget, kind, count)

    def make_seat(self, instruction: str, slot: int, turn: int) -> Seat:
        assert 0 <= slot < len(self.models) and turn >= 1
        budget = self.steps_max if self.tell_budget else None
        others = len(self.models) - 1
        tell = self.teammates == "told"
        text = messages.opening(
            instruction, others, self.queue, turn, budget, self.blocks, tell, self.earlier
        )
        if self.saved:
            text = self.first_text()
        model, session = self.models[slot], str(uuid.uuid4())
        chat = self.make_chat(slot, model.split("/")[-1], session)
        name = f"a{slot}" if turn == 1 else f"a{slot}r{turn}"
        seat = Seat(name, model, chat, Record(session, [text], 0), slot, turn)
        seat.completes = [] if self.snapshots else None
        seat.strip_tags = self.strip_tags
        seat.resumed_from = self.saved.as_dict() if self.saved else None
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
            await play(player, execute, check_row, seat.record, self.steps_max, self.strip_tags)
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
            if self.saved and chat["calls"]:
                chat["calls"][0] |= self.saved.first()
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
                **({"outside_files": True} if self.outside_files else {}),
                **({"start_files": self.start_files.as_dict()} if self.start_files else {}),
                **({"strip_tags": True} if self.strip_tags else {}),
                **({"teammates": "told"} if self.teammates == "told" and not self.queue else {}),
                **({"nudge_told": self.nudge_told} if self.nudge_told else {}),
                **({"earlier": "told"} if self.earlier else {}),
                **({"nudge_kind": self.nudge_kind} if self.nudge_kind != "told" else {}),
                **(self.saved.options() if self.saved else {}),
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
        assert self.checkout, "Harbor did not call setup"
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

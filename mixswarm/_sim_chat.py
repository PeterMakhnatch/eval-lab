import asyncio
import random
import re
import shlex
from collections import Counter
from typing import Any

from midgame.chat import QUOTA_STOP, ChatError, Reply
from mixswarm._sim_blocks import Sent, usual_reminder
from mixswarm._sim_complete import NUDGE_WORDS, TOKENS, Completes, files_of
from mixswarm._sim_fakes import (
    ATTEMPTS_LIMIT,
    EMPTY_ROW_LIMIT,
    QUEUE_FAULTS,
    RESUMES_LIMIT,
    TITLES,
    World,
)
from mixswarm._sim_outside import first_look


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
            first_look(world)
        final = self.completes.last
        world.require(self.seat, "no_nudge_after_quit", final != "CANNOT", final)
        if self.completes.is_nudge(self.replies):
            self.completes.check_nudge(text, self.replies, self.sent.used)
            if self.tries[self.replies + 1] <= 1:
                self.length = len(self.asked) + self.completes.rng.randint(1, 6)
        elif world.saved and not self.replies:
            world.saved.check_first(world, self.seat, text)
        else:
            self.check_count(text)
            self.check_empty(text)
            self.sent.check_message(text)
            left = bool(self.asked) and any(word in text for word in NUDGE_WORDS)
            world.require(self.seat, "only_a_complete_gets_a_told_nudge", not left, text)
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
            now = asyncio.get_running_loop().time()
            self.completes.add(self.replies, len(self.sent.rows), tokens, now)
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
        if self.rng.random() < 0.25 or "The work queue" not in self.asked[0]:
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

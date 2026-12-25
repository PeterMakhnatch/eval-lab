import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

from midgame.play import REMINDER, SYSTEM
from midgame.shell import render, unwrap
from mixswarm._sim_tags import Marks

NOTE = (
    "\nNote: your reply had {} command blocks. Only the first one ran; the others were dropped."
    " Give exactly one command block in each reply."
)
NOTE_MANY = "\nNote: your reply had {} command blocks. The first {} ran; the others were dropped."
RULE = (
    "what you do next. Then give your command in a block. A reply can hold up to {} such blocks;"
    " they run in order, and you see all their results together:\n\n```bash\nyour command\n```\n"
)
BUDGET_ENDS = {
    False: "uses one of them. Each command result ends with the count that you have used.",
    True: "uses one of them. Each block that runs uses a command."
    " Each message with results ends with the count that you have used.",
}


def usual_reminder(blocks: int) -> str:
    return REMINDER if blocks == 1 else REMINDER.replace("give exactly one ```", "give a ```")


def check_system(world: Any, seat: str, system: str) -> None:
    good = system == SYSTEM
    if world.blocks > 1:
        head, rule, rest = system.partition(RULE.format(world.blocks))
        good = bool(rule) and SYSTEM.startswith(head) and SYSTEM.endswith(rest)
        good = good and len(rest) > 100 and "exactly one" not in system
    world.require(seat, "each_chat_has_the_system_text_of_its_run", good, system[:300])


BLOCKS_MOST = 10


class Sent:
    def __init__(self, world: Any, seat: str, seed: int) -> None:
        self.world, self.seat = world, seat
        self.rng = random.Random(f"extra/{seed}")
        self.call = self.count = self.ran = self.used = 0
        self.plan: list[str] = []
        self.marks = Marks(world, seed)
        self.cuts: list[int] = []
        self.cut: list[int] = []
        self.results: list[str] = []
        self.dropped: list[int] = []
        self.rows: list[tuple[int, str]] = []
        self.story: list[tuple[int, str, str]] = []

    def say(self, call: int, said: str, more: Callable[[random.Random], str]) -> str:
        world, first = self.world, said.partition("```bash\n")[2].partition("\n```")[0]
        rows = [self.marks.mark(first)]
        said = said.replace(f"```bash\n{first}\n```", f"```bash\n{rows[0][0]}\n```")
        if self.rng.random() < world.extra_rate:
            world.inject("chat_sends_many_blocks")
            for part in range(2, self.rng.randint(2, BLOCKS_MOST) + 1):
                plain = f"echo block {part}" if world.blocks == 1 else more(self.rng)
                rows.append(self.marks.mark(plain))
                said += f"\n\nDraining.\n\n```bash\n{rows[-1][0]}\n```"
        commands, self.cuts = [row[1] for row in rows], [row[2] for row in rows]
        room = min(world.blocks, world.steps_max - self.used)
        if room < min(world.blocks, len(commands)):
            world.inject("cap_inside_a_reply")
        self.call, self.count, self.plan = call, len(commands), commands[:room]
        self.results, self.ran = [], 0
        self.used += len(self.plan)
        if len(commands) > room:
            self.dropped.append(len(commands) - room)
        return said

    def no_command(self, call: int, step: bool) -> None:
        self.call, self.count, self.plan, self.results, self.ran = call, 0, [], [], 0
        self.used += 1
        if step:
            self.story.append((call, "", usual_reminder(self.world.blocks)))

    def run(self, command: str) -> None:
        good = self.ran < len(self.plan) and command == self.plan[self.ran]
        self.ran += 1
        self.rows.append((self.call, command))
        self.cut += self.cuts[self.ran - 1 : self.ran]
        detail = (command, self.ran, self.plan)
        self.world.require(self.seat, "the_first_blocks_run_in_order", good, detail)

    def answered(self, raw: str, code: int) -> None:
        self.results.append(render(unwrap(raw, code)))
        self.story.append((self.call, self.rows[-1][1], self.results[-1]))

    def check_message(self, text: str) -> None:
        world, most = self.world, self.world.steps_max
        world.require(self.seat, "no_call_after_the_cap", self.used < most, self.used)
        ran, count = len(self.plan), self.count
        world.require(self.seat, "each_chosen_block_ran", self.ran == ran, (self.ran, ran))
        note = NOTE.format(count) if ran == 1 else NOTE_MANY.format(count, ran)
        note = note if world.extra_told and count > ran else ""
        end = f"\n[command {self.used} of {most}]" if world.told and ran else ""
        good = text.endswith(note + end) and text.count("Note: your reply had") == bool(note)
        world.require(self.seat, "the_note_is_there_for_extra_blocks_only", good, text[-300:])
        if not ran:
            usual = not self.count and (not self.call or text == usual_reminder(world.blocks))
            world.require(self.seat, "the_usual_message_fits_the_blocks", usual, text[:300])
            return
        body = "".join(self.results[:1])
        if world.blocks > 1 and count > 1:
            parts = [result.removesuffix("\n") for result in self.results]
            heads = [f"Command {place} of {count} in your reply:\n" for place in range(1, ran + 1)]
            body = "\n\n".join(head + part for head, part in zip(heads, parts, strict=False))
        wanted = body.removesuffix("\n") + note + end if note + end else body
        world.require(self.seat, "the_message_has_each_result_once", text == wanted, text[:300])


def check_blocks(world: Any, logs: Path, record: dict) -> None:
    options = record["options"]
    good = options["extra_blocks"] == ("told" if world.extra_told else "silent")
    good = good and options["blocks"] == world.blocks
    world.require("record", "the_block_options_are_recorded", good, options)
    for row in record["seats"]:
        name, talk = row["seat"], world.chats[row["seat"]]
        sent: Sent = talk.sent
        wanted = {"replies": len(sent.dropped), "blocks": sum(sent.dropped)}
        good = row["extra_blocks"] == wanted
        world.require(name, "each_extra_block_is_recorded", good, (row["extra_blocks"], wanted))
        rows = [(step["call"], step["command"]) for step in row["steps"]]
        good = rows[: len(sent.rows)] == sent.rows and row["commands_run"] == len(rows)
        world.require(name, "each_command_has_its_call", good, (rows, sent.rows))
        story = json.loads((logs / f"swarm-seat-{name}.json").read_text())
        steps = [(step["call"], step["command"]) for step in story["steps"]]
        known = [(call, command) for call, command, _ in sent.story]
        good = steps == known[: len(steps)]
        good = good and (row["ending"] == "cancelled" or len(steps) == len(known))
        world.require(name, "each_command_has_a_step", good, (steps, known))
        seen = [step["observation"] for step in story["steps"]]
        good = all(
            text.startswith(said.removesuffix("\n"))
            for text, (*_, said) in zip(seen, sent.story, strict=False)
        )
        world.require(name, "each_step_has_its_result", good, seen[-1:])
        if row["ending"] == "cap":
            good = sent.used == world.steps_max and sent.ran == len(sent.plan)
            world.require(name, "a_chat_at_the_cap_used_each_command", good, sent.used)
            last = story["history"][-1]
            good = all(result.removesuffix("\n") in last for result in sent.results)
            world.require(name, "the_last_results_are_saved", good, last[:300])
        if talk.asked and not world.saved:
            text, end = talk.asked[0], BUDGET_ENDS[world.blocks > 1]
            good = text.endswith(end) if world.told else "block" not in text
            world.require(name, "the_budget_has_the_block_rule", good, text[-300:])

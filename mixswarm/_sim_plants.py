import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from midgame.chat import QUOTA_STOP, ChatError, ClaudeChat, Reply
from midgame.play import BLOCK, REMINDER, SYSTEM, parse, play
from midgame.shell import wrap
from mixswarm import box, chat, harbor_agent, messages, patches, units
from mixswarm._sim_stall import FakeInner
from mixswarm.harbor_agent import QuotaStop, Seat, SwarmAgent

ASK, RESUME, MAKE_SEAT = chat.SteadyChat.ask, chat.SteadyChat.resume, SwarmAgent.make_seat
EARLY_TRY = chat.SteadyChat.early_try
SEVERAL, ROOM, SETTLE = messages.several, SwarmAgent.room, SwarmAgent.settle
GOES_ON, KEEP_START, APPLY = SwarmAgent.goes_on, patches.keep_start, patches.apply
USED, NUDGE = SwarmAgent.used, messages.nudge
WITH_NOTE, EXECUTE, COMPLETED = messages.with_note, SwarmAgent.execute, SwarmAgent.completed
EMPTY_REPLY, MAKE_CHAT, REPORT = chat.SwarmChat.empty_reply, SwarmAgent.make_chat, SwarmAgent.report


def own_quota_only(self: SwarmAgent, seat: Seat) -> None:
    used = seat.chat.quota_used
    if used is not None and used >= QUOTA_STOP:
        raise QuotaStop(f"stopped at {used:.0%} of the weekly quota")


async def nothing(*args: Any) -> None:
    return None


def sweep_everything(command: str, baseline: str, seats: int) -> str:
    return wrap(command, baseline)


def one_turn_more(self: SwarmAgent) -> range:
    return range(1, self.relay + 2)


async def all_turns_at_once(
    self: SwarmAgent, first: Seat, instruction: str, environment: Any
) -> None:
    seats = [first, *(self.make_seat(instruction, first.slot, turn) for turn in self.turns()[1:])]
    self.seats += seats[1:]
    await asyncio.gather(*(self.run_seat(seat, environment) for seat in seats))


def one_too_many(text: str, used: int, most: int) -> str:
    return f"{text}\n[command {used + 1} of {most}]"


def always_counted(self: SwarmAgent, seat: Seat, text: str) -> str:
    return messages.with_count(text, len(seat.record.calls), self.steps_max) if seat.steps else text


def after_resume(
    change: Callable[[chat.SteadyChat], None],
) -> Callable[[chat.SteadyChat], Awaitable[None]]:
    async def resume(self: chat.SteadyChat) -> None:
        await RESUME(self)
        change(self)

    return resume


def other_text(self: chat.SteadyChat) -> None:
    ask = self.inner.ask
    self.inner.ask = lambda text: ask(f"Again: {text}")  # ty: ignore[invalid-assignment]


def same_chat_again(self: chat.SteadyChat) -> None:
    ask = self.inner.ask

    async def twice(text: str) -> Reply:
        try:
            return await ask(text)
        except ChatError:
            return await ask(text)

    self.inner.ask = twice  # ty: ignore[invalid-assignment]


def forget_quota(self: chat.SteadyChat) -> None:
    self.earlier_quota = None


async def forget_the_talk(self: chat.SteadyChat) -> None:
    self.message = ""
    await RESUME(self)


async def hide_the_loss(self: chat.SteadyChat, text: str) -> Reply:
    try:
        return await ASK(self, text)
    except ChatError as error:
        if "no reply in" not in str(error):
            raise
        return Reply("TASK COMPLETE", "lost", 0, 0, 0)


async def wait_1_second(self: chat.SteadyChat, text: str, attempt: int) -> Reply | None:
    self.reply_seconds = 1
    return await EARLY_TRY(self, text, attempt)


def unguarded_seat(self: SwarmAgent, instruction: str, slot: int, turn: int) -> Seat:
    seat = MAKE_SEAT(self, instruction, slot, turn)
    seat.chat.before_resume = chat.no_check
    return seat


async def resume_the_lost_chat(self: chat.SteadyChat) -> None:
    self.replied_in = self.session
    await RESUME(self)


async def resume_with_the_usual_system(self: chat.SteadyChat) -> None:
    self.system = SYSTEM
    await RESUME(self)


async def free_empties(self: chat.SteadyChat, text: str) -> Reply:
    reply = await ASK(self, text)
    for _ in range(2):
        if not reply.text:
            reply = await ASK(self, REMINDER)
    return reply


async def drop_tokens(self: chat.SteadyChat, text: str) -> Reply:
    reply = await ASK(self, text)
    return reply if reply.text else Reply("", reply.message, 0, 0, 0)


async def hide_empties(self: chat.SteadyChat, text: str) -> Reply:
    reply = await ASK(self, text)
    return reply if reply.text else Reply("I think.", reply.message, 100 + len(text), 50, 20)


def any_cause(self: chat.SwarmChat, error: ChatError) -> Reply | None:
    self.watch.cause = None
    return EMPTY_REPLY(self, error)


async def shorter_turns(
    player: Any, execute: Any, snapshot: Any, record: Any, steps_max: int, strip_tags: bool
) -> None:
    await play(player, execute, snapshot, record, steps_max - int(player.seat.turn > 1), strip_tags)


def first_model(self: SwarmAgent, seat: int, model: str, session: str) -> Any:
    return MAKE_CHAT(self, seat, self.models[0], session)


def first_turns_only(self: SwarmAgent, context: Any) -> None:
    REPORT(self, context)
    named = [seat.name for seat in self.seats if seat.error and seat.turn == 1]
    context.metadata = context.metadata | {"failed_seats": named}


def always_noted(self: SwarmAgent, seat: Seat, text: str) -> str:
    before, self.tell_extra = self.tell_extra, True
    try:
        return COMPLETED(self, seat, text)
    finally:
        self.tell_extra = before


async def second_block_too(self: SwarmAgent, seat: Seat, environment: Any, command: str) -> Any:
    outcome = await EXECUTE(self, seat, environment, command)
    blocks = BLOCK.findall(seat.record.history[-1])
    if len(blocks) > 1:
        await EXECUTE(self, seat, environment, blocks[1].strip("\n"))
    return outcome


def note_after_count(text: str, used: int, most: int) -> str:
    head, mark, note = text.partition("\nNote: your reply had")
    return f"{head}\n[command {used} of {most}]{mark}{note}"


async def run_twice(self: SwarmAgent, seat: Seat, environment: Any, command: str) -> Any:
    await EXECUTE(self, seat, environment, command)
    return await EXECUTE(self, seat, environment, command)


def forget_the_rest(self: SwarmAgent, seat: Seat) -> None:
    del seat.batch[1:]
    SETTLE(self, seat)


def rest_of_the_reply(self: SwarmAgent, seat: Seat) -> int:
    return self.blocks


def one_nudge_more(self: SwarmAgent, seat: Seat) -> bool:
    return seat.nudges() <= self.nudge and self.used(seat) < self.steps_max


def nudges_of_the_run(self: SwarmAgent, seat: Seat) -> bool:
    return sum(other.nudges() for other in self.seats) < self.nudge


def quit_is_done(text: str) -> tuple[str, str]:
    kind, command = parse(text)
    return ("done" if kind == "quit" else kind), command


async def patch_without_care(self: SwarmAgent, seat: Seat, environment: Any, place: int) -> str:
    name = f"swarm-complete-{seat.name}-{place}.patch"
    data, _ = await patches.make_patch(environment, self.checkout, f"{seat.name}-{place}")
    self.save(name, data)
    return name


async def tokens_before_the_reply(
    self: SwarmAgent, seat: Seat, environment: Any, reply: Reply
) -> bool:
    answer = await GOES_ON(self, seat, environment, reply)
    assert seat.completes and reply.output_tokens
    seat.completes[-1]["tokens"]["output_tokens"] -= reply.output_tokens
    return answer


async def apply_twice(environment: Any, checkout: str, patch: Any) -> None:
    await APPLY(environment, checkout, patch)
    await APPLY(environment, checkout, patch)


async def start_after_the_patch(environment: Any, checkout: str, patch: Any) -> None:
    await APPLY(environment, checkout, patch)
    await KEEP_START(environment, checkout)


PLANTS: dict[str, tuple[tuple[Any, str, Any], str]] = {
    "the queue takes no lock": (
        (units, "lock", lambda handle: None),
        "one_winner_for_each_claim",
    ),
    "the claim limit is 3": ((units, "CLAIMS_MAX", 3), "the_claim_limit_holds"),
    "claims do not go back": ((SwarmAgent, "give_back", nothing), "ended_seats_hold_no_claim"),
    "a seat looks only at its own quota": (
        (SwarmAgent, "guard", own_quota_only),
        "no_call_after_the_stop",
    ),
    "a seat stops the processes of all seats": (
        (box, "seat_wrap", sweep_everything),
        "no_seat_stops_a_command_of_another",
    ),
    "a slot runs 1 chat too many": (
        (SwarmAgent, "turns", one_turn_more),
        "a_slot_runs_at_most_relay_chats",
    ),
    "the chats of a slot run at the same time": (
        (SwarmAgent, "run_slot", all_turns_at_once),
        "one_chat_of_a_slot_at_a_time",
    ),
    "a chat is not swept before the next one": (
        (box, "stop_seat", nothing),
        "a_turn_starts_after_the_handover",
    ),
    "a chat keeps its claims for the next one": (
        (SwarmAgent, "give_back", nothing),
        "a_turn_starts_after_the_handover",
    ),
    "the command count is 1 too high": (
        (messages, "with_count", one_too_many),
        "each_result_has_its_count",
    ),
    "the budget section is absent": (
        (messages, "BUDGET", ""),
        "the_first_message_has_the_budget",
    ),
    "the count is there without the option": (
        (SwarmAgent, "completed", always_counted),
        "no_new_text_without_the_options",
    ),
    "a resume asks another text": (
        (chat.SteadyChat, "resume", after_resume(other_text)),
        "a_new_chat_gets_the_same_text",
    ),
    "a lost call is asked again in the same chat": (
        (chat.SteadyChat, "resume", after_resume(same_chat_again)),
        "a_new_chat_gets_the_same_text",
    ),
    "a resume forgets the talk": (
        (chat.SteadyChat, "resume", forget_the_talk),
        "the_resume_point_is_the_last_reply",
    ),
    "the stalled chat stays open": (
        (FakeInner, "stop", nothing),
        "the_stalled_process_is_closed_first",
    ),
    "the stalled process goes on": (
        (chat.SwarmChat, "stop", nothing),
        "a_stalled_process_has_ended",
    ),
    "a chat has no resume limit": ((chat, "RESUMES_MAX", 99), "the_resumes_hold_the_limit"),
    "the last stall looks like a good end": (
        (chat.SteadyChat, "ask", hide_the_loss),
        "the_last_stall_fails_the_chat",
    ),
    "a healthy chat is resumed": (
        (chat.SteadyChat, "early_try", wait_1_second),
        "no_resume_without_a_stall",
    ),
    "a resume does not look at the quota": (
        (SwarmAgent, "make_seat", unguarded_seat),
        "no_call_after_the_stop",
    ),
    "a resume forgets the quota": (
        (chat.SteadyChat, "resume", after_resume(forget_quota)),
        "the_quota_is_known_after_a_resume",
    ),
    "a resumed chat is not saved": (
        (chat.SwarmChat, "command", ClaudeChat.command),
        "a_resumed_chat_is_saved",
    ),
    "an empty reply uses no step": (
        (chat.SteadyChat, "ask", free_empties),
        "an_empty_reply_is_a_step",
    ),
    "the tokens of an empty reply are dropped": (
        (chat.SteadyChat, "ask", drop_tokens),
        "tokens_are_summed",
    ),
    "an empty reply is not recorded": (
        (chat.SteadyChat, "ask", hide_empties),
        "each_empty_reply_is_recorded",
    ),
    "3 empty replies in a row go on": (
        (harbor_agent, "EMPTY_ROW_MAX", 99),
        "3_empty_replies_in_a_row_are_the_end",
    ),
    "the numbers of an empty reply are not read": (
        (chat, "spent_of", lambda usage: (0, 0, 0)),
        "an_empty_reply_has_its_tokens",
    ),
    "a refusal without text looks like an empty reply": (
        (chat.SwarmChat, "empty_reply", any_cause),
        "only_an_empty_reply_goes_on",
    ),
    "the text of the midgame error is another one": (
        (chat, "NO_TEXT", "another text"),
        "the_error_text_is_the_one_of_midgame",
    ),
    "a call has 4 attempts": ((chat, "ATTEMPTS_MAX", 4), "a_new_chat_gets_the_same_text"),
    "a resume starts from the lost chat": (
        (chat.SteadyChat, "resume", resume_the_lost_chat),
        "a_resumed_chat_is_saved",
    ),
    "a later chat has 1 reply fewer": (
        (harbor_agent, "play", shorter_turns),
        "a_chat_at_the_cap_used_each_command",
    ),
    "each chat has the model of the first seat": (
        (SwarmAgent, "make_chat", first_model),
        "each_chat_has_the_model_of_its_slot",
    ),
    "harbor does not get the failures of later chats": (
        (SwarmAgent, "report", first_turns_only),
        "harbor_gets_each_failed_chat",
    ),
    "the note has 1 block fewer": (
        (
            messages,
            "with_note",
            lambda text, blocks, ran: WITH_NOTE(text, max(ran + 1, blocks - 1), ran),
        ),
        "the_note_is_there_for_extra_blocks_only",
    ),
    "the note is there in the silent mode": (
        (SwarmAgent, "completed", always_noted),
        "the_note_is_there_for_extra_blocks_only",
    ),
    "the note comes after the count": (
        (messages, "with_count", note_after_count),
        "the_note_is_there_for_extra_blocks_only",
    ),
    "the second block also runs": (
        (SwarmAgent, "execute", second_block_too),
        "the_first_blocks_run_in_order",
    ),
    "extra blocks are not found": (
        (harbor_agent, "BLOCK", re.compile("(?!)")),
        "each_extra_block_is_recorded",
    ),
    "1 block more than allowed runs": (
        (SwarmAgent, "room", lambda self, seat: ROOM(self, seat) + 1),
        "the_first_blocks_run_in_order",
    ),
    "a command runs 2 times": ((SwarmAgent, "execute", run_twice), "the_first_blocks_run_in_order"),
    "the count is the one of the replies": (
        (SwarmAgent, "used", lambda self, seat: len(seat.record.calls)),
        "each_result_has_its_count",
    ),
    "a reply goes past the cap": (
        (SwarmAgent, "room", rest_of_the_reply),
        "commands_within_steps_max",
    ),
    "a chat is asked again at the cap": (
        (SwarmAgent, "check_cap", lambda self, seat: None),
        "no_call_after_the_cap",
    ),
    "dropped blocks are not told": (
        (messages, "with_note", lambda text, blocks, ran: text),
        "the_note_is_there_for_extra_blocks_only",
    ),
    "the results are in the wrong order": (
        (messages, "several", lambda rows, blocks: SEVERAL(rows[::-1], blocks)),
        "the_message_has_each_result_once",
    ),
    "the saved steps have only the first command": (
        (SwarmAgent, "settle", forget_the_rest),
        "each_command_has_a_step",
    ),
    "a resumed chat gets the system text for 1 block": (
        (chat.SteadyChat, "resume", resume_with_the_usual_system),
        "each_chat_has_the_system_text_of_its_run",
    ),
    "the reminder says exactly one with several blocks": (
        (messages, "A_BLOCK", messages.ONE_BLOCK),
        "the_usual_message_fits_the_blocks",
    ),
    "a chat gets 1 nudge too many": (
        (SwarmAgent, "may_nudge", one_nudge_more),
        "each_nudge_is_recorded",
    ),
    "the nudges are counted for the run": (
        (SwarmAgent, "may_nudge", nudges_of_the_run),
        "a_chat_ends_after_its_nudges_only",
    ),
    "a chat that quits gets a nudge": (
        (harbor_agent, "parse", quit_is_done),
        "no_nudge_after_quit",
    ),
    "a nudge uses a command": (
        (SwarmAgent, "used", lambda self, seat: USED(self, seat) + seat.nudges()),
        "each_result_has_its_count",
    ),
    "the nudge has a count without the option": (
        (messages, "nudge", lambda used, most, told, kind: NUDGE(used, most, True, kind)),
        "the_nudge_has_its_text",
    ),
    "no patch is made at a complete": (
        (SwarmAgent, "save_patch", nothing),
        "the_patch_comes_before_the_nudge",
    ),
    "a lost patch ends the chat": (
        (SwarmAgent, "save_patch", patch_without_care),
        "a_failed_seat_ends_no_other",
    ),
    "the tokens of a complete are too low": (
        (SwarmAgent, "goes_on", tokens_before_the_reply),
        "a_complete_is_recorded_as_it_was",
    ),
    "the start patch is applied 2 times": (
        (patches, "apply", apply_twice),
        "the_start_patch_is_applied_once_and_first",
    ),
    "the start state is kept after the start patch": (
        (patches, "apply", start_after_the_patch),
        "the_start_state_is_kept_first",
    ),
}

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from midgame.chat import QUOTA_STOP, ChatError, ClaudeChat, Reply
from midgame.shell import wrap
from mixswarm import box, chat, messages, units
from mixswarm._sim_stall import FakeInner
from mixswarm.harbor_agent import QuotaStop, Seat, SwarmAgent

ASK, RESUME, MAKE_SEAT = chat.SteadyChat.ask, chat.SteadyChat.resume, SwarmAgent.make_seat
FIRST_TRY = chat.SteadyChat.first_try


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


def third_try(self: chat.SteadyChat) -> None:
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


async def wait_1_second(self: chat.SteadyChat, text: str) -> Reply | None:
    self.reply_seconds = 1
    return await FIRST_TRY(self, text)


def unguarded_seat(self: SwarmAgent, instruction: str, slot: int, turn: int) -> Seat:
    seat = MAKE_SEAT(self, instruction, slot, turn)
    seat.chat.before_resume = chat.no_check
    return seat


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
        (SwarmAgent, "counted", always_counted),
        "no_new_text_without_the_options",
    ),
    "a resume asks another text": (
        (chat.SteadyChat, "resume", after_resume(other_text)),
        "a_stalled_call_is_asked_once_again",
    ),
    "a lost call is asked 3 times": (
        (chat.SteadyChat, "resume", after_resume(third_try)),
        "a_stalled_call_is_asked_once_again",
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
    "a second stall looks like a good end": (
        (chat.SteadyChat, "ask", hide_the_loss),
        "a_second_stall_fails_the_chat",
    ),
    "a healthy chat is resumed": (
        (chat.SteadyChat, "first_try", wait_1_second),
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
}

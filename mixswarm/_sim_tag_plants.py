import re
from collections.abc import Callable
from typing import Any

from midgame.chat import Reply
from mixswarm import box, harbor_agent, messages, patches
from mixswarm._sim_plants import MAKE_SEAT
from mixswarm.harbor_agent import SwarmAgent
from mixswarm.seat import Seat

CHOOSE, CLEAN, OPENING = SwarmAgent.choose, SwarmAgent.clean, messages.opening
EXECUTE, COMPLETED, GOES_ON = SwarmAgent.execute, SwarmAgent.completed, SwarmAgent.goes_on
MAKE_PATCH, TEAM_TEXT = patches.make_patch, messages.team_text
LAST_TAG = re.compile(r"\s*</[a-z]+>\s*\Z")


def later_blocks_as_they_came(self: SwarmAgent, seat: Seat, text: str) -> None:
    CHOOSE(self, seat, text)
    blocks = [block.strip("\n") for block in harbor_agent.BLOCK.findall(text) if block.strip()]
    seat.plan[1:] = blocks[1 : len(seat.plan)]


def one_at_most(self: SwarmAgent, command: str) -> tuple[str, int]:
    kept, removed = CLEAN(self, command)
    return kept, min(removed, 1)


def simple_rule(command: str) -> tuple[str, int]:
    return LAST_TAG.subn("", command)


async def record_with_the_tag(self: SwarmAgent, seat: Seat, environment: Any, command: str) -> Any:
    outcome = await EXECUTE(self, seat, environment, command)
    if seat.steps[-1].get("tags_removed"):
        seat.steps[-1]["command"] += "\n</br>"
    return outcome


def told_of_the_tag(self: SwarmAgent, seat: Seat, text: str) -> str:
    text = COMPLETED(self, seat, text)
    return f"A tag was cut.\n{text}" if any(seat.tags) else text


def counted_seat(self: SwarmAgent, instruction: str, slot: int, turn: int) -> Seat:
    seat = MAKE_SEAT(self, instruction, slot, turn)
    seat.strip_tags = True
    return seat


def other_opening(change: Callable[[dict], dict]) -> Callable[..., str]:
    names = ("instruction", "others", "queue", "turn", "budget", "blocks", "teammates", "earlier")

    def opening(*values: Any) -> str:
        given = dict(zip(names, values, strict=True))
        return OPENING(**(given | change(given)))

    return opening


async def no_warning(environment: Any, checkout: str, name: str) -> tuple[bytes, str]:
    data, _ = await MAKE_PATCH(environment, checkout, name)
    return data, ""


async def time_of_the_start(self: SwarmAgent, seat: Seat, environment: Any, reply: Reply) -> bool:
    answer = await GOES_ON(self, seat, environment, reply)
    assert seat.completes
    seat.completes[-1]["at"] = seat.started_at
    return answer


TAG_PLANTS: dict[str, tuple[tuple[Any, str, Any], str]] = {
    "the tags of the later blocks stay": (
        (SwarmAgent, "choose", later_blocks_as_they_came),
        "the_first_blocks_run_in_order",
    ),
    "2 cut tags are counted as 1": ((SwarmAgent, "clean", one_at_most), "each_cut_tag_is_counted"),
    "a second rule cuts the last line of a text": (
        (harbor_agent, "strip_closing_tags", simple_rule),
        "the_first_blocks_run_in_order",
    ),
    "the record keeps the command with the tag": (
        (SwarmAgent, "execute", record_with_the_tag),
        "each_command_has_its_call",
    ),
    "the chat is told of a cut tag": (
        (SwarmAgent, "completed", told_of_the_tag),
        "the_message_has_each_result_once",
    ),
    "the tags are counted without the option": (
        (SwarmAgent, "make_seat", counted_seat),
        "no_tag_count_without_the_option",
    ),
    "the text without the queue has the queue": (
        (messages, "team_text", lambda others, queue: TEAM_TEXT(others, True)),
        "no_queue_word_without_the_queue",
    ),
    "the number of teammates is 1 too high": (
        (messages, "opening", other_opening(lambda given: {"others": given["others"] + 1})),
        "a_team_is_told_its_size",
    ),
    "teammates are told without the option": (
        (messages, "opening", other_opening(lambda given: {"teammates": True})),
        "no_new_text_without_the_options",
    ),
    "a new file is not in the patch": (
        (patches, "SAVE_PATCH", patches.SAVE_PATCH.replace("add -A", "add -u")),
        "a_patch_gives_the_same_files",
    ),
    "a partial patch has no warning": (
        (patches, "make_patch", no_warning),
        "a_partial_patch_is_named",
    ),
    "a complete has the time of the start": (
        (SwarmAgent, "goes_on", time_of_the_start),
        "a_complete_has_its_time",
    ),
    "a transfer has no time limit": (
        (box, "TRANSFER_TIMEOUT_SEC", 9999),
        "a_stalled_transfer_is_cut",
    ),
}

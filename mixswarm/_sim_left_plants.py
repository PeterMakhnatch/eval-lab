import json
from typing import Any

from midgame.chat import Reply
from mixswarm import messages, options, patches
from mixswarm._sim_plants import MAKE_SEAT
from mixswarm._sim_tag_plants import GOES_ON, OPENING, other_opening
from mixswarm.harbor_agent import RECORD_FILE, SwarmAgent
from mixswarm.seat import Seat

SAVE, TELLS_LEFT, NUDGES = SwarmAgent.save, SwarmAgent.tells_left, messages.NUDGES


def named_again(change: Any) -> Any:
    async def goes_on(self: SwarmAgent, seat: Seat, environment: Any, reply: Reply) -> bool:
        answer = await GOES_ON(self, seat, environment, reply)
        if answer and seat.completes:
            change(self, seat.completes[-1])
        return answer

    return goes_on


def always_neutral(self: SwarmAgent, row: dict) -> None:
    row |= {"nudge_text": "neutral"} if self.nudge_told else {}


def always_told(self: SwarmAgent, row: dict) -> None:
    row |= {"nudge_text": "told"} if row.get("nudge_text", "neutral") != "neutral" else {}


def more(kind: str) -> dict[str, str]:
    return NUDGES | {kind: f"{NUDGES[kind]} Bugs are left."}


def named_without_the_option(self: SwarmAgent, row: dict) -> None:
    row |= {} if self.nudge_told else {"nudge_text": "neutral"}


async def no_patches_with_tags(
    self: SwarmAgent, seat: Seat, environment: Any, reply: Reply
) -> bool:
    return not self.strip_tags and await GOES_ON(self, seat, environment, reply)


def first_slot_only(self: SwarmAgent, instruction: str, slot: int, turn: int) -> Seat:
    before, self.earlier = self.earlier, self.earlier and slot == 0
    try:
        return MAKE_SEAT(self, instruction, slot, turn)
    finally:
        self.earlier = before


def section_at_the_end(*values: Any) -> str:
    text = OPENING(*values)
    if messages.EARLIER_LEFT not in text:
        return text
    return text.replace(messages.EARLIER_LEFT, "") + messages.EARLIER_LEFT


def true_for_1(options: dict) -> dict:
    return options | ({"nudge_told": True} if options.get("nudge_told") == 1 else {})


def changed_options(change: Any) -> Any:
    def save(self: SwarmAgent, name: str, data: bytes) -> None:
        if name == RECORD_FILE:
            record = json.loads(data)
            record["options"] = change(record["options"])
            data = json.dumps(record).encode()
        SAVE(self, name, data)

    return save


LEFT_PLANTS: dict[str, tuple[tuple[Any, str, Any], str]] = {
    "the relay text on earlier work says that bugs are left": (
        (messages, "EARLIER", f"{messages.EARLIER} Bugs are left."),
        "the_earlier_text_is_exact",
    ),
    "the told text on earlier work has 1 sentence more": (
        (messages, "EARLIER_LEFT", f"{messages.EARLIER_LEFT} Bugs are left."),
        "the_earlier_text_is_exact",
    ),
    "the neutral nudge has 1 sentence more": (
        (messages, "NUDGES", more("neutral")),
        "the_nudge_has_its_text",
    ),
    "the told nudge has 1 sentence more": (
        (messages, "NUDGES", more("told")),
        "the_nudge_has_its_text",
    ),
    "the demand nudge has 1 sentence more": (
        (messages, "NUDGES", more("demand")),
        "the_nudge_has_its_text",
    ),
    "the claim nudge has 1 sentence more": (
        (messages, "NUDGES", more("claim")),
        "the_nudge_has_its_text",
    ),
    "the kinds demand and claim have changed places": (
        (messages, "NUDGES", NUDGES | {"demand": NUDGES["claim"], "claim": NUDGES["demand"]}),
        "the_nudge_has_its_text",
    ),
    "each kind sends the told text": (
        (messages, "NUDGES", NUDGES | {"demand": NUDGES["told"], "claim": NUDGES["told"]}),
        "the_nudge_has_its_text",
    ),
    "each kind is recorded as told": (
        (SwarmAgent, "goes_on", named_again(always_told)),
        "each_nudge_names_its_text",
    ),
    "the default kind is in the options": (
        (SwarmAgent, "save", changed_options(lambda options: {"nudge_kind": "told"} | options)),
        "the_nudge_options_are_recorded",
    ),
    "a kind is accepted without nudge_told": (
        (options, "nudge_kind_choice", lambda value, nudge_told: value),
        "a_kind_needs_nudge_told",
    ),
    "the told text on earlier work has a sentence before it": (
        (messages, "EARLIER_LEFT", f"\n\nRead `git diff` first.{messages.EARLIER_LEFT}"),
        "no_text_comes_before_a_section",
    ),
    "the record has true for a nudge_told of 1": (
        (SwarmAgent, "save", changed_options(true_for_1)),
        "the_nudge_options_are_recorded",
    ),
    "a told nudge is neutral when extra blocks are told": (
        (
            SwarmAgent,
            "tells_left",
            lambda self, number: TELLS_LEFT(self, number) and not self.tell_extra,
        ),
        "a_told_nudge_comes_from_its_number_on",
    ),
    "the record has an empty nudge_told": (
        (SwarmAgent, "save", changed_options(lambda options: {"nudge_told": None} | options)),
        "the_nudge_options_are_recorded",
    ),
    "the record has an empty earlier": (
        (SwarmAgent, "save", changed_options(lambda options: {"earlier": None} | options)),
        "the_nudge_options_are_recorded",
    ),
    "the told nudge comes 1 nudge early": (
        (SwarmAgent, "tells_left", lambda self, number: 0 < self.nudge_told <= number + 1),
        "a_told_nudge_comes_from_its_number_on",
    ),
    "only 1 nudge is a told one": (
        (SwarmAgent, "tells_left", lambda self, number: number == self.nudge_told),
        "a_told_nudge_comes_from_its_number_on",
    ),
    "the nudge is a told one without the option": (
        (SwarmAgent, "tells_left", lambda self, number: number >= self.nudge_told),
        "a_told_nudge_comes_from_its_number_on",
    ),
    "a reply without a command gets the told text": (
        (messages, "reminder", lambda blocks: messages.NUDGES["told"]),
        "only_a_complete_gets_a_told_nudge",
    ),
    "a told nudge is recorded as neutral": (
        (SwarmAgent, "goes_on", named_again(always_neutral)),
        "each_nudge_names_its_text",
    ),
    "the nudge text is recorded without the option": (
        (SwarmAgent, "goes_on", named_again(named_without_the_option)),
        "each_nudge_names_its_text",
    ),
    "only the first slot is told of the earlier work": (
        (SwarmAgent, "make_seat", first_slot_only),
        "the_earlier_section_is_there_once",
    ),
    "a later chat has 2 sections on earlier work": (
        (messages, "EARLIER", messages.EARLIER + messages.EARLIER_LEFT),
        "the_earlier_section_is_there_once",
    ),
    "the earlier work is told without the option": (
        (messages, "opening", other_opening(lambda given: {"earlier": True})),
        "no_new_text_without_the_options",
    ),
    "the earlier work comes after the budget": (
        (messages, "opening", section_at_the_end),
        "the_first_message_has_the_budget",
    ),
    "no patch is made when tags are cut": (
        (SwarmAgent, "goes_on", no_patches_with_tags),
        "each_complete_is_recorded",
    ),
    "a late chat is not told of its teammates": (
        (
            messages,
            "opening",
            other_opening(lambda given: {"teammates": given["teammates"] and given["turn"] <= 3}),
        ),
        "a_team_is_told_its_size",
    ),
    "a binary file is not in the patch": (
        (patches, "SAVE_PATCH", patches.SAVE_PATCH.replace(" --binary", "")),
        "a_patch_gives_the_same_files",
    ),
}

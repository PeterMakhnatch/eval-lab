import json
import random
import re
import tempfile
from pathlib import Path
from typing import Any

from midgame._sim_fakes import Result
from mixswarm import messages, nd_count, nd_measure, nd_recount, options, saved
from mixswarm._sim_saved import FIRST_TEXTS, LEFT, exact_text
from mixswarm._sim_start import play_saved
from mixswarm.harbor_agent import SwarmAgent
from mixswarm.saved import SavedReply

ONE = "0" * 8 + "-0000-4000-8000-" + "0" * 12
START = {"resume_session": ONE, "resume_message": ONE, "start_patch": __file__}
NEED_COUNT, NEED_EXACT = "first_message=exact needs first_count", "needs first_message=exact"
NEED_DIGITS = "first_count needs a number from 1 to 999"
PLAYED = (1, 2, 7, 999)
BAD_COUNTS = (
    "1\u0662",
    "0",
    "1000",
    "01",
    "+1",
    "-1",
    " 1",
    "1 ",
    "1\n",
    "1_0",
    "1.0",
    "a",
    "\u0661",
    0,
    True,
)
REFUSED: tuple[tuple[str, dict[str, Any]], ...] = (
    (NEED_COUNT, START | {"first_message": "exact"}),
    (NEED_EXACT, {"first_count": "7"}),
    (NEED_EXACT, START | {"first_count": "7"}),
    *(
        (NEED_EXACT, START | {"first_message": kind, "first_count": "7"})
        for kind in ("neutral", "told", "demand", "claim", "verdict")
    ),
    *(
        (NEED_DIGITS, START | {"first_message": "exact", "first_count": count})
        for count in BAD_COUNTS
    ),
    ("first_message needs resume_session", {"first_message": "exact", "first_count": "7"}),
    *(
        (
            "nudge_kind needs told or demand or claim",
            {"nudge": "1", "snapshots": "on", "nudge_told": "1", "nudge_kind": kind},
        )
        for kind in ("exact", "verdict")
    ),
)
MODEL = "claude-haiku-5-5"
USE = {"input_tokens": 9, "cached_tokens": 1, "output_tokens": 1}


def refusal(given: dict[str, Any]) -> str:
    try:
        SwarmAgent(Path("/tmp/mixswarm-sim/agent"), seats="a", **given)
    except ValueError as error:
        return str(error)
    return ""


def option_rows(result: Result) -> None:
    for text, given in REFUSED:
        said = refusal(given)
        result.require("options", "a_bad_first_count_is_refused", text in said, (given, said))
    for count in LEFT:
        for value in (count, str(count)):
            given: dict[str, Any] = START | {"first_message": "exact", "first_count": value}
            agent = SwarmAgent(Path("/tmp/mixswarm-sim/agent"), seats="a", **given)
            text = agent.first_text()
            result.require("options", "the_exact_text_is_right", text == exact_text(count), text)
            assert agent.saved
            for row in (agent.saved.first(), agent.saved.options()):
                found = row.get("first_count")
                good = type(found) is int and found == count
                result.require("options", "the_first_count_is_a_number", good, (value, row))
    for kind, wanted in FIRST_TEXTS.items():
        agent = SwarmAgent(Path("/tmp/mixswarm-sim/agent"), seats="a", **START, first_message=kind)
        text = agent.first_text()
        result.require("options", "each_kind_has_its_text", text == wanted, (kind, text))


def next_dollar_rows(result: Result) -> None:
    seat = {"model": MODEL, "ending": "done", "tokens": USE}
    verdict = {"error": None, "agent_patch_applied": True}
    for kind in ("", "neutral", "told", "demand", "claim", "exact", "verdict"):
        given = {"seats": [MODEL]} | ({"first_message": kind} if kind else {})
        record = {"options": given, "failed_seats": [], "seats": [seat]}
        row = {"options": given, "failed_seats": [], "chats": [seat], "evaluation": verdict}
        problem = nd_count.problem_of(row | {"reward": {"grader_failed": 0}}, "H")
        with tempfile.TemporaryDirectory(prefix="mixswarm-sim-") as raw:
            (Path(raw) / nd_recount.RECORD).write_text(json.dumps(record))
            (Path(raw) / nd_recount.EVALUATION).write_text(json.dumps(verdict))
            valid = nd_recount.Count({}, Path(raw).parent, print).is_valid(Path(raw).name)
        good = (problem is None, valid) == (not kind, not kind)
        result.require("next dollar", "a_saved_start_is_no_arm", good, (kind, problem, valid))


def exact_world(result: Result) -> None:
    option_rows(result)
    next_dollar_rows(result)
    rng = random.Random(f"mixswarm-exact/{result.seed}")
    play_saved(result, rng, "exact", rng.choice(PLAYED))
    play_saved(result, random.Random(f"mixswarm-verdict/{result.seed}"), "verdict")


CHOICE, FIRST, EXACT_TEXT = saved.first_count_choice, SavedReply.first, messages.exact_text
INIT = SwarmAgent.__init__


def count_not_needed(kind: str, value: str) -> int:
    return CHOICE(kind, value or "1") if kind == "exact" else CHOICE(kind, value)


def count_with_another_kind(kind: str, value: str) -> int:
    return CHOICE(kind, value) if kind == "exact" else 0


def verdict_with_a_count(kind: str, value: str) -> int:
    return CHOICE("exact" if kind == "verdict" and value else kind, value)


def texts_with(**change: str) -> dict[str, str]:
    assert "verdict" in change and "verdict" in messages.FIRST_ONLY
    return messages.FIRST_ONLY | change


def count_taken(*taken: str) -> Any:
    return lambda kind, value: int(value) if value in taken else CHOICE(kind, value)


def any_digits(kind: str, value: str) -> int:
    digits = kind == "exact" and value.strip().isdigit() and 1 <= int(value) <= 999
    return int(value) if digits else CHOICE(kind, value)


def one_bug_is(count: int) -> str:
    text = EXACT_TEXT(count)
    return text.replace("1 bugs are", "1 bug is") if count % 10 == 1 else text


class AsGiven(SavedReply):
    def first(self) -> dict:
        return {"first_message": self.kind, "first_count": vars(self)["given"]}


def count_kept_as_given(self: SwarmAgent, *args: Any, first_count: Any = "", **given: Any) -> None:
    INIT(self, *args, first_count=first_count, **given)
    if self.saved and first_count:
        made = AsGiven(self.saved.session, self.saved.message, self.saved.kind, self.saved.count)
        vars(made)["given"] = first_count
        self.saved = made


def first_without_count(self: SavedReply) -> dict:
    return {"first_message": self.kind}


def first_with_text(self: SavedReply) -> dict:
    return {key: str(value) for key, value in FIRST(self).items()}


def first_with_each_count(self: SavedReply) -> dict:
    return {"first_message": self.kind, "first_count": self.count}


CLAIM_TEXT, VERDICT_TEXT = messages.NUDGES["claim"], messages.FIRST_ONLY["verdict"]
TEXT, REFUSAL = "a_saved_start_sends_its_first_message", "a_bad_first_count_is_refused"
MARK, NO_ARM = "the_first_call_names_its_message", "a_saved_start_is_no_arm"
EXACT_PLANTS: dict[str, tuple[tuple[Any, str, Any], str]] = {
    "the exact text has no number": (
        (messages, "exact_text", lambda count: messages.NUDGES["claim"]),
        TEXT,
    ),
    "the exact text has another number": (
        (messages, "exact_text", lambda count: EXACT_TEXT(count - 1 or 2)),
        TEXT,
    ),
    "the exact text of 1 is a plural": (
        (messages, "exact_text", lambda count: EXACT_TEXT(count).replace("1 bug is", "1 bugs are")),
        TEXT,
    ),
    "the exact text of 11 and 21 is a singular": (
        (messages, "exact_text", one_bug_is),
        "the_exact_text_is_right",
    ),
    "the record has the first count as it was given": (
        (SwarmAgent, "__init__", count_kept_as_given),
        MARK,
    ),
    "the options have the first count as it was given": (
        (SwarmAgent, "__init__", count_kept_as_given),
        "the_first_count_is_a_number",
    ),
    "a digit of another script is taken": (
        (saved, "COUNT", re.compile(r"[1-9]\d{0,2}")),
        REFUSAL,
    ),
    "exact is taken without a count": ((saved, "first_count_choice", count_not_needed), REFUSAL),
    "a count is taken with another kind": (
        (saved, "first_count_choice", count_with_another_kind),
        REFUSAL,
    ),
    "a count of 0 is taken": ((saved, "first_count_choice", count_taken("0")), REFUSAL),
    "a count of 1000 is taken": ((saved, "first_count_choice", count_taken("1000")), REFUSAL),
    "a count in another form is taken": ((saved, "first_count_choice", any_digits), REFUSAL),
    "the record has no first count": ((SavedReply, "first", first_without_count), MARK),
    "the first count of the record is a text": ((SavedReply, "first", first_with_text), MARK),
    "the record has a first count for each kind": (
        (SavedReply, "first", first_with_each_count),
        MARK,
    ),
    "exact is a kind of the later messages": (
        (options, "NUDGE_KINDS", (*options.NUDGE_KINDS, "exact")),
        REFUSAL,
    ),
    "the verdict has the reason of the claim": (
        (messages, "FIRST_ONLY", texts_with(verdict=CLAIM_TEXT)),
        TEXT,
    ),
    "the verdict has no verdict": (
        (messages, "FIRST_ONLY", texts_with(verdict=messages.NUDGES["neutral"])),
        TEXT,
    ),
    "the verdict and the claim change places": (
        (messages, "FIRST_ONLY", texts_with(verdict=CLAIM_TEXT, claim=VERDICT_TEXT)),
        "each_kind_has_its_text",
    ),
    "the verdict is taken with a count": (
        (saved, "first_count_choice", verdict_with_a_count),
        REFUSAL,
    ),
    "the verdict is a kind of the later messages": (
        (options, "NUDGE_KINDS", (*options.NUDGE_KINDS, "verdict")),
        REFUSAL,
    ),
    "a saved start counts as an arm": ((nd_measure, "SAVED_START", "no such option"), NO_ARM),
    "a saved start counts as an arm in the recount": ((nd_recount, "NO_ARM", ("test_",)), NO_ARM),
}

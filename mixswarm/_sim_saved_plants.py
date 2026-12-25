import json
from typing import Any

from midgame.chat import Reply, session_file
from midgame.play import first_message
from mixswarm import patches, saved
from mixswarm.harbor_agent import RECORD_FILE, SwarmAgent
from mixswarm.saved import SavedReply, SavedReplyError
from mixswarm.seat import TOKENS, Seat

ASK, MAKE_CHAT, MAKE_SEAT = SwarmAgent.ask, SwarmAgent.make_chat, SwarmAgent.make_seat
SAVE, USED, FIRST_TEXT, CHECK = (
    SwarmAgent.save,
    SwarmAgent.used,
    SwarmAgent.first_text,
    SavedReply.check,
)

START_ROW, SETUP = Seat.start_row, SwarmAgent.setup


def task_text_again(self: SwarmAgent, instruction: str, slot: int, turn: int) -> Seat:
    seat = MAKE_SEAT(self, instruction, slot, turn)
    if self.saved:
        text = seat.record.history[0]
        seat.record.history[0] = f"{first_message(instruction)}\n\n{text}"
    return seat


def another_kind(self: SwarmAgent) -> str:
    assert self.saved
    before, kinds = self.saved, {"told": "claim", "claim": "told", "neutral": "demand"}
    self.saved = SavedReply(before.session, before.message, kinds.get(before.kind, "neutral"))
    try:
        return FIRST_TEXT(self)
    finally:
        self.saved = before


async def ends_at_once(self: SwarmAgent, seat: Seat, environment: Any) -> Reply:
    if self.saved and not seat.record.calls:
        return Reply("TASK COMPLETE", "m0", 0, 0, 0)
    return await ASK(self, seat, environment)


def new_chat(self: SwarmAgent, seat: int, model: str, session: str) -> Any:
    before, self.saved = self.saved, None
    try:
        return MAKE_CHAT(self, seat, model, session)
    finally:
        self.saved = before


def save_with_the_chat(self: SwarmAgent, name: str, data: bytes) -> None:
    if self.saved and name == RECORD_FILE:
        note = session_file(self.saved.session).read_text()
        data = json.dumps(json.loads(data) | {"note": note}).encode()
    SAVE(self, name, data)


def totals_of_the_chat(self: Seat) -> dict:
    row = START_ROW(self)
    if row.get("first_call_tokens"):
        row["first_call_tokens"] = {name: self.record.tokens(name) for name in TOKENS}
    return row


def one_attempt(self: Seat) -> dict:
    row = START_ROW(self)
    return row | ({"first_call_attempts": 1} if row else {})


def planned_attempts(self: Seat) -> dict:
    row = START_ROW(self)
    again = sum(resume["call"] == 1 for resume in self.chat.resumes)
    return row | ({"first_call_attempts": min(len(self.asked_at), 1) + again} if row else {})


async def chat_before_patch(self: SwarmAgent, environment: Any) -> None:
    if not self.saved:
        await SETUP(self, environment)
        return
    patch, self.start_patch = self.start_patch, None
    await SETUP(self, environment)
    self.start_patch, waiting = patch, [patch] if patch else []

    def make_chat(seat: int, model: str, session: str) -> Any:
        made = type(self).make_chat(self, seat, model, session)
        first_open = made.open

        async def opens() -> None:
            await first_open()
            if waiting:
                await patches.apply(environment, self.checkout, waiting.pop())

        made.open = opens
        return made

    vars(self)["make_chat"] = make_chat


def any_model(self: SavedReply, model: str) -> None:
    try:
        CHECK(self, model)
    except SavedReplyError as error:
        if "another model" not in str(error):
            raise


SAVED_PLANTS: dict[str, tuple[tuple[Any, str, Any], str]] = {
    "the task text is sent again after a saved start": (
        (SwarmAgent, "make_seat", task_text_again),
        "the_task_text_is_not_sent_again",
    ),
    "a saved start sends the text of another kind": (
        (SwarmAgent, "first_text", another_kind),
        "a_saved_start_sends_its_first_message",
    ),
    "the first message of a saved start is not sent": (
        (SwarmAgent, "ask", ends_at_once),
        "the_first_message_is_sent",
    ),
    "a saved start opens a new chat": (
        (SwarmAgent, "make_chat", new_chat),
        "a_saved_reply_gives_a_branch",
    ),
    "the record holds the saved chat": (
        (SwarmAgent, "save", save_with_the_chat),
        "no_text_of_the_saved_chat_is_kept",
    ),
    "the commands of the saved chat are counted": (
        (SwarmAgent, "used", lambda self, seat: USED(self, seat) + (2 if self.saved else 0)),
        "each_result_has_its_count",
    ),
    "a saved chat is not looked at before the start": (
        (SavedReply, "check", lambda self, model: None),
        "a_bad_saved_reply_means_no_ask",
    ),
    "the first call has the tokens of the chat": (
        (Seat, "start_row", totals_of_the_chat),
        "the_first_call_has_its_tokens",
    ),
    "a stalled first call counts as 1 attempt": (
        (Seat, "start_row", one_attempt),
        "the_first_call_has_its_attempts",
    ),
    "a saved reply of another model is taken": (
        (SavedReply, "check", any_model),
        "a_bad_saved_reply_means_no_ask",
    ),
    "a planned resume counts as an attempt": (
        (Seat, "start_row", planned_attempts),
        "the_first_call_has_its_attempts",
    ),
    "a saved chat opens before the start patch": (
        (SwarmAgent, "setup", chat_before_patch),
        "the_start_patch_is_applied_once_and_first",
    ),
    "a saved chat of each size is read": (
        (saved, "SESSION_BYTES_MAX", 1 << 40),
        "a_bad_saved_reply_means_no_ask",
    ),
}

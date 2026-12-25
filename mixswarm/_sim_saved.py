import json
import os
import random
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from midgame import chat as midgame_chat
from mixswarm._sim_complete import NUDGE, NUDGES, TOKENS

SECRET = "account-detail-of-the-saved-chat"
SAVED_FAULTS = ("no file", "no reply", "a user row", "another model", "a torn row")
TOO_BIG, BYTES_LIMIT = "too big", 64 << 20
KIND_COVERS = tuple(f"saved start, {kind}" for kind in (*NUDGES, "exact", "verdict"))
LATER_COVERS = ("saved start, then complete", "saved start, then a stall")
SAVED_COVERS = (
    *KIND_COVERS,
    *LATER_COVERS,
    *(f"saved start, {name}" for name in (*SAVED_FAULTS, TOO_BIG)),
)
KEYS = ("resume_session", "resume_message", "first_message", "first_count")
LEFT = {
    1: "It is not complete: at least 1 bug is left in the library.",
    2: "It is not complete: at least 2 bugs are left in the library.",
    7: "It is not complete: at least 7 bugs are left in the library.",
    10: "It is not complete: at least 10 bugs are left in the library.",
    11: "It is not complete: at least 11 bugs are left in the library.",
    21: "It is not complete: at least 21 bugs are left in the library.",
    100: "It is not complete: at least 100 bugs are left in the library.",
    101: "It is not complete: at least 101 bugs are left in the library.",
    999: "It is not complete: at least 999 bugs are left in the library.",
}
FIRST_TEXTS = NUDGES | {
    "verdict": (
        "You said that the task is complete. It is not complete. You can go on with the task with"
        " the commands that you have left. If you are sure that nothing more can be done, say TASK"
        " COMPLETE again."
    ),
}


def exact_text(count: int) -> str:
    said, rest = NUDGE.split(". ", 1)
    return f"{said}. {LEFT[count]} {rest}"


@dataclass
class Saved:
    session: str
    message: str
    kind: str
    model: str
    fault: str = ""
    count: int = 0

    def options(self) -> dict[str, str | int]:
        found = dict(zip(KEYS[:3], (self.session, self.message, self.kind), strict=True))
        return {**found, **({KEYS[3]: self.count} if self.count else {})}

    def given(self) -> dict[str, str | int]:
        as_text = random.Random(f"form/{self.session}").random() < 0.5
        return {name: str(value) if as_text else value for name, value in self.options().items()}

    def write(self, rng: random.Random) -> None:
        if self.fault == "no file":
            return
        body = {"model": self.model, "role": "assistant", "content": SECRET}
        reply = {"type": "assistant", "uuid": self.message, "message": body}
        rows: list[dict] = [{"type": "account", "text": SECRET, "last": self.message}]
        rows += [{**reply, "uuid": str(uuid.UUID(int=rng.getrandbits(128)))} for _ in range(3)]
        reply |= {"type": "user"} if self.fault == "a user row" else {}
        if self.fault == "another model":
            reply["message"] = {**body, "model": f"{self.model}-other"}
        rows += [] if self.fault == "no reply" else [reply]
        lines = [json.dumps(row) for row in rows]
        if self.fault == "a torn row":
            lines[-1] = lines[-1][:-9]
        file = midgame_chat.session_file(self.session)
        file.parent.mkdir(parents=True)
        file.write_text("\n".join(lines) + "\n")
        if self.fault == TOO_BIG:
            os.truncate(file, BYTES_LIMIT + 1)

    def check_first(self, world: Any, seat: str, text: str) -> None:
        text_of = exact_text(self.count) if self.count else FIRST_TEXTS[self.kind]
        wanted = text_of + (f"\n[command 0 of {world.steps_max}]" if world.told else "")
        world.require(seat, "a_saved_start_sends_its_first_message", text == wanted, text)
        world.require(seat, "the_task_text_is_not_sent_again", "Do the work." not in text, text)


def same(found: object, wanted: object) -> bool:
    return json.dumps(found) == json.dumps(wanted)


def check_bad_saved(world: Any, error: Exception | None) -> None:
    world.result.faults[f"saved start, {world.saved.fault}"] += 1
    good = type(error).__name__ == "SavedReplyError" and not world.chats and not world.execs
    good = good and SECRET not in str(error)
    world.require("setup", "a_bad_saved_reply_means_no_ask", good, error)


def check_saved(world: Any, logs: Path, record: dict, error: Exception | None) -> None:
    saved, options = world.saved, record["options"]
    wanted = saved.options() if saved else {}
    found = {key: options[key] for key in KEYS if key in options}
    world.require("record", "the_saved_options_are_recorded", same(found, wanted), options)
    for row in record["seats"]:
        name, talk = row["seat"], world.chats[row["seat"]]
        point = {"session": saved.session, "message": saved.message} if saved else None
        good = row.get("resumed_from") == point and ("resumed_from" in row) == bool(saved)
        world.require(name, "the_seat_names_its_saved_reply", good, row.get("resumed_from"))
        calls = json.loads((logs / f"swarm-seat-{name}.json").read_text())["calls"]
        marks = [
            [place, {key: call[key] for key in KEYS[2:] if key in call}]
            for place, call in enumerate(calls)
            if any(key in call for key in KEYS[2:])
        ]
        first = {key: value for key, value in wanted.items() if key in KEYS[2:]}
        good = same(marks, [[0, first]] if saved and calls else [])
        world.require(name, "the_first_call_names_its_message", good, marks)
        if not saved:
            extra = [key for key in row if key.startswith("first_call_")]
            world.require(name, "no_first_call_row_without_a_saved_start", not extra, extra)
            continue
        world.require(
            name,
            "the_first_message_is_sent",
            bool(talk.asked) or bool(row["error"]) or row["ending"] == "cancelled",
        )
        spent = (100 + len(talk.asked[0]), 50, 20) if calls else None
        found = row["first_call_tokens"]
        good = (tuple(found.values()) if found else None) == spent
        good = good and (not found or tuple(found) == TOKENS)
        world.require(name, "the_first_call_has_its_tokens", good, (found, spent))
        tries, said = talk.tries[1], row["first_call_attempts"]
        world.require(name, "the_first_call_has_its_attempts", said == tries, (said, tries))
        faults = world.result.faults
        faults[f"saved start, {saved.kind}"] += bool(calls)
        faults[LATER_COVERS[0]] += bool(row.get("completes"))
        faults[LATER_COVERS[1]] += any(resume["call"] == 1 for resume in row["resumes"])
    texts = [path.read_bytes() for path in logs.iterdir() if path.is_file()]
    good = not any(SECRET.encode() in text for text in texts) and SECRET not in str(error)
    world.require("record", "no_text_of_the_saved_chat_is_kept", good)


def new_saved(rng: random.Random, model: str) -> Saved:
    names = [str(uuid.UUID(int=rng.getrandbits(128), version=4)) for _ in range(2)]
    fault = rng.choice(SAVED_FAULTS) if rng.random() < 0.25 else ""
    if fault and random.Random(f"too big/{names[0]}").random() < 0.2:
        fault = TOO_BIG
    return Saved(names[0], names[1], rng.choice(tuple(NUDGES)), model, fault)

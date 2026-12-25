import asyncio
import json
import random
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from midgame import chat as midgame_chat
from midgame._sim_fakes import MODEL, OTHER_MODEL, Result, VirtualLoop
from midgame.chat import ChatError
from midgame.play import REMINDER
from midgame.stops import Signs
from mixswarm import chat
from mixswarm._sim_fakes import World

ERROR = "empty reply 3 times in a row"
NO_TEXT = "model call returned no text"
USAGE = {"input_tokens": 700, "cache_read_input_tokens": 300, "output_tokens": 653}
SPENT = (1000, 300, 653)
STREAMS = {
    "text": "",
    "empty": "",
    "refusal": NO_TEXT,
    "service": NO_TEXT,
    "no_message": NO_TEXT,
    "status": NO_TEXT,
    "other_model": f"{OTHER_MODEL} answered, not {MODEL}",
    "failed": "model call failed: overloaded",
    "ended": "the model process ended before its reply",
}


def check_empties(world: World, logs: Path, record: dict) -> None:
    said = tuple(record["options"].get("test_empty_calls", ()))
    world.require("record", "the_test_calls_are_recorded", said == world.blanks, said)
    for row in record["seats"]:
        name, talk = row["seat"], world.chats[row["seat"]]
        found, wanted = row["empty_replies"], talk.empties
        world.require(name, "each_empty_reply_is_recorded", found == wanted, (found, wanted))
        story = json.loads((logs / f"swarm-seat-{name}.json").read_text())
        steps = {step["index"]: step for step in story["steps"]}
        last = {talk.replies} if talk.fell_silent() else set()
        for call in set(wanted) - last:
            step = steps.get(call, {})
            good = step.get("reply") == step.get("command") == ""
            good = good and step["observation"] == REMINDER and step["code"] is None
            world.require(name, "an_empty_reply_is_a_step", good, (call, step))
        if row["ending"] == "cancelled":
            continue
        ended = row["ending"] == "failed" and ERROR in str(row["error"])
        ended = ended and name in record["failed_seats"]
        good = ended == talk.fell_silent()
        world.require(name, "3_empty_replies_fail_the_chat", good, (row["error"], wanted))


def check_extras(world: World, record: dict) -> None:
    told = record["options"]["extra_blocks"] == ("told" if world.extra_told else "silent")
    world.require("record", "the_note_option_is_recorded", told, record["options"])
    for row in record["seats"]:
        sent = world.chats[row["seat"]].extras
        wanted = {"replies": len(sent), "blocks": sum(sent) - len(sent)}
        good = row["extra_blocks"] == wanted
        world.require(
            row["seat"], "each_extra_block_is_recorded", good, (row["extra_blocks"], sent)
        )


def events(kind: str) -> list[dict]:
    message: dict[str, Any] = {"model": MODEL, "id": "msg", "stop_reason": "end_turn"}
    message["content"] = [{"type": "text" if kind == "text" else "thinking"}]
    answer = {"type": "assistant", "uuid": str(uuid.UUID(int=len(kind))), "message": message}
    result = {"type": "result", "subtype": "success", "is_error": False, "usage": USAGE}
    result["result"] = "Next." if kind == "text" else ""
    if kind == "refusal":
        message["stop_reason"] = "refusal"
    if kind == "service":
        answer["error"] = "rate_limit"
    if kind == "other_model":
        message["model"] = OTHER_MODEL
    if kind == "failed":
        result |= {"is_error": True, "result": "overloaded"}
    if kind == "status":
        result["api_error_status"] = 529
    if kind == "ended":
        return [answer]
    return [result] if kind == "no_message" else [answer, result]


class Stream:
    def __init__(self, rng: random.Random, plan: list[str]) -> None:
        self.rng, self.plan, self.asked = rng, plan, 0
        self.lines: list[bytes] = []

    def write(self, data: bytes) -> None:
        assert json.loads(data)["type"] == "user" and not self.lines
        self.lines = [json.dumps(event).encode() for event in events(self.plan[self.asked])]
        self.asked += 1

    async def drain(self) -> None:
        await asyncio.sleep(0)

    async def readline(self) -> bytes:
        await asyncio.sleep(self.rng.uniform(0, 40))
        return self.lines.pop(0) if self.lines else b""


async def talk(result: Result, steady: chat.SteadyChat, stream: Stream) -> None:
    inner = steady.inner
    process: Any = SimpleNamespace(stdin=stream, stdout=stream)
    inner.process = process
    for kind in stream.plan:
        problem, reply = "", None
        try:
            reply = await steady.ask("Go on.")
        except ChatError as error:
            problem = str(error)
        good = problem == STREAMS[kind]
        result.require("reply", "only_an_empty_reply_goes_on", good, (kind, problem))
        if reply is None:
            break
        spent = (reply.input_tokens, reply.cached_tokens, reply.output_tokens)
        result.require("reply", "an_empty_reply_has_its_tokens", spent == SPENT, (kind, spent))
        good = reply.text == ("Next." if kind == "text" else "") and bool(reply.message)
        result.require("reply", "an_empty_reply_has_no_text", good, (kind, reply.text))
        good = steady.ending() is None and reply.signs != Signs()
        result.require("reply", "an_empty_reply_is_no_failure", good, (kind, steady.ending()))
    same = steady.inner is inner and inner.process is process and not steady.resumes
    result.require("reply", "an_empty_reply_keeps_its_process", same, steady.resumes)
    known = set() if stream.plan == ["no_message"] else {MODEL}
    if stream.plan[-1] == "other_model":
        known = {OTHER_MODEL} | (known if len(stream.plan) > 1 else set())
    good = steady.models_seen == sorted(known)
    result.require("reply", "another_model_is_seen", good, (stream.plan, steady.models_seen))


def midgame_text() -> str:
    try:
        midgame_chat.read_reply({"type": "result", "subtype": "success", "result": ""}, "m1")
    except ChatError as error:
        return str(error)
    return ""


def reply_world(result: Result) -> None:
    rng, loop = random.Random(f"mixswarm-reply/{result.seed}"), VirtualLoop()
    text = midgame_text()
    same = text == chat.NO_TEXT
    result.require("reply", "the_error_text_is_the_one_of_midgame", same, text)
    plan = [rng.choice(("text", "empty")) for _ in range(rng.randint(0, 6))]
    plan.append(rng.choice([kind for kind in STREAMS if kind != "status"]))
    if random.Random(f"mixswarm-status/{result.seed}").random() < 0.1:
        plan[-1] = "status"
    session = str(uuid.UUID(int=rng.getrandbits(128), version=4))
    steady = chat.SteadyChat(MODEL, "Be good.", session=session, reply_seconds=300)
    try:
        loop.run_until_complete(talk(result, steady, Stream(rng, plan)))
    finally:
        loop.close()
    result.events.append(plan)
    result.scenarios += 1

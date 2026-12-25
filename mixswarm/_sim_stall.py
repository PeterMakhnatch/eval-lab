import asyncio
import json
import random
import tempfile
import uuid
from pathlib import Path
from typing import Any

from midgame import _sim_fakes as midgame_fakes
from midgame import chat as midgame_chat
from midgame._sim_fakes import Container, FakeClaude, Result, Trial, VirtualLoop, patched
from midgame.chat import REPLY_TIMEOUT_SEC, ChatError, Reply
from midgame.play import Call, Record
from mixswarm import chat
from mixswarm._sim_chat import FakeChat
from mixswarm._sim_fakes import ATTEMPTS_LIMIT, RESUMES_LIMIT, World

PROCESS_CALLS = 12


class FakeInner:
    def __init__(self, talk: FakeChat, session: str, branch: Any, talks: Any = None) -> None:
        self.talk, self.session, self.branch, self.talks = talk, session, branch, talks
        self.world: World = talk.world
        self.quota_used: float | None = None
        self.closed = False
        self.silence = True
        self.calls: set[int] = set()
        self.models: set[str] = set()
        talk.inners.append(self)
        place = len(talk.inners) - 1
        saved = self.world.saved
        point = (saved.session, saved.message) if saved else None
        if not place:
            found = (branch.session, branch.message) if branch else None
            self.require("a_saved_reply_gives_a_branch", found == point, (found, point))
        if place:
            talk.check_quota()
            before, last = talk.inners[place - 1], f"m{talk.replies}"
            wanted = (talk.replied_in, last) if talk.replies else point
            found = (branch.session, branch.message) if branch else None
            self.require("the_resume_point_is_the_last_reply", found == wanted, (found, wanted))
            self.require("a_resume_has_a_new_session", session != before.session)
            self.require("the_resumes_hold_the_limit", place <= RESUMES_LIMIT, place)

    def require(self, invariant: str, good: bool, detail: object = "") -> None:
        self.world.require(self.talk.seat, invariant, good, detail)

    def models_seen(self) -> set[str]:
        return self.models

    def silent(self) -> bool:
        return self.silence

    def ending(self) -> dict | None:
        return None

    async def open(self) -> None:
        self.talks[asyncio.current_task()] = self.talk
        earlier = [
            inner.session for inner in self.talk.inners if inner is not self and not inner.closed
        ]
        self.require("the_stalled_process_is_closed_first", not earlier, earlier)
        if len(self.talk.inners) == 1:
            await self.talk.open()
            return
        self.talk.closed = False
        stop = self.world.running.get(self.talk.seat)
        self.require("no_command_runs_during_a_resume", stop is None or stop.is_set())
        self.require("a_resume_keeps_the_seat", self.talk.seat not in self.world.ended)
        await asyncio.sleep(0.5)

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self.talk.close()

    async def stop(self) -> None:
        await self.close()

    async def ask(self, text: str) -> Reply:
        talk, now = self.talk, asyncio.get_running_loop().time()
        call = talk.replies + 1
        talk.tries[call] += 1
        again = talk.tries[call] > 1
        if again:
            cut = talk.tries[call] <= 1 + self.world.cuts.count(call)
            limit = chat.CUT_SECONDS if cut else self.world.reply_seconds
            same = talk.asked.pop() == text and talk.tries[call] <= ATTEMPTS_LIMIT
            same = same and self is talk.inners[-1] and call not in self.calls
            self.require("a_new_chat_gets_the_same_text", same, talk.tries[call])
            waited = now - talk.last_at[call]
            if talk.tries[call] == ATTEMPTS_LIMIT:
                self.world.inject("chat_stalls_twice")
            self.require("no_resume_without_a_stall", waited >= limit, (waited, limit))
        self.calls.add(call)
        talk.last_at[call] = now
        talk.begin(text)
        try:
            async with asyncio.timeout(REPLY_TIMEOUT_SEC):
                await self.stall(call, again)
                reply = await talk.answer(text)
        except TimeoutError as error:
            raise ChatError(f"no reply in {REPLY_TIMEOUT_SEC} s") from error
        except ChatError:
            self.silence = False
            raise
        self.quota_used = talk.quota_used
        self.models.add(talk.model)
        talk.replied_in = self.session
        return reply

    async def stall(self, call: int, again: bool) -> None:
        talk, world = self.talk, self.world
        silent = world.faults.get(talk.seat) == "chat_silent" and call >= talk.fault_at
        random_stall = talk.stall_rng.random() < world.stall_rate * (
            world.again_rate if again else 1
        )
        if silent or random_stall:
            world.inject("chat_silent" if again else "chat_stalls")
            await asyncio.sleep(10 * REPLY_TIMEOUT_SEC)
        if world.reply_seconds < 40 and not again:
            world.result.faults["chat_is_slow"] += 1


def check_stalls(world: World, logs: Path, record: dict) -> None:
    options = record["options"]
    good = options["reply_seconds"] == world.reply_seconds
    good = good and tuple(options.get("test_cut_calls", ())) == world.cuts
    world.require("record", "the_stall_options_are_recorded", good, options)
    for row in record["seats"]:
        name, talk = row["seat"], world.chats[row["seat"]]
        calls = [resume["call"] for resume in row["resumes"]]
        again = [call for call, tries in talk.tries.items() for _ in range(tries - 1)]
        extra = calls[len(again) :]
        good = calls[: len(again)] == again and (
            not extra or row["ending"] in ("failed", "cancelled")
        )
        world.require(name, "each_resume_is_recorded", good, (calls, again))
        most = max((calls.count(call) for call in calls), default=0)
        good = most < ATTEMPTS_LIMIT and len(calls) <= RESUMES_LIMIT
        world.require(name, "two_resumes_for_a_call_at_most", good, calls)
        wanted = [talk.model] if talk.replies else []
        good = row["models_seen"] == wanted
        world.require(name, "the_answering_models_are_recorded", good, row["models_seen"])
        keys = all(set(resume) == {"call", "waited_seconds"} for resume in row["resumes"])
        world.require(name, "a_resume_has_its_wait", keys, row["resumes"])
        if talk.lost() and row["ending"] != "cancelled":
            told = "no reply in" in str(row["error"]) and name in record["failed_seats"]
            other = bool(row["error"]) and "no reply in" not in str(row["error"])
            world.require(name, "the_last_stall_fails_the_chat", told or other, row["error"])
        if row["error"] and "no reply in" in row["error"]:
            world.require(name, "only_a_lost_call_fails_the_chat", talk.lost(), row["error"])
        story = json.loads((logs / f"swarm-seat-{name}.json").read_text())["history"]
        users = story[::2]
        good = users[: len(talk.asked)] == talk.asked and len(users) <= len(talk.asked) + 1
        world.require(name, "a_user_message_is_there_once", good, len(users))
    known = [talk.quota_used for talk in world.chats.values() if talk.quota_used is not None]
    good = record["quota_used"] == max(known, default=None)
    world.require("run", "the_quota_is_known_after_a_resume", good, (record["quota_used"], known))


class Processes:
    def __init__(self, result: Result, rng: random.Random, loop: VirtualLoop) -> None:
        self.result, self.record = result, Record("process", ["text 0"], 0)
        container = Container("0123456789ab", [])
        self.trial = Trial("p__0000001", rng, result, loop, {}, container, 40, 0.5)
        self.trial.record = self.record
        self.trial.plan = [f"echo {part}" for part in range(PROCESS_CALLS)]
        self.trial.fault = rng.choice(("silent", "silent", "silent", "ended", "call_failed", ""))
        self.trial.fault_at = rng.randint(1, PROCESS_CALLS - 1)
        self.made: list[FakeClaude] = []
        self.silences = 0
        self.again_rng = random.Random(f"mixswarm-again/{result.seed}")
        self.repeated = False

    async def spawn(self, program: str, *args: str, **options: Any) -> FakeClaude:
        assert program == "claude"
        alive = [process for process in self.made if process.returncode is None]
        self.result.require("process", "a_stalled_process_has_ended", not alive, len(alive))
        if "--resume" in args:
            session = args[args.index("--resume") + 1]
            saved = midgame_chat.session_file(session).exists()
            self.result.require("process", "a_resumed_chat_is_saved", saved, session)
            if not saved:
                raise ChatError("the saved chat is absent")
        if self.trial.injected == "silent" and not self.repeated and self.again_rng.random() < 0.5:
            self.repeated, self.trial.injected = True, ""
            self.trial.fault_at = self.trial.asked
        self.made.append(FakeClaude(self.trial, args, options))
        return self.made[-1]


async def talk_to_processes(world: Processes, steady: chat.SteadyChat) -> str:
    require, fault = world.result.require, world.trial.fault
    await steady.open()
    said, problem = [], ""
    for part in range(PROCESS_CALLS):
        try:
            reply = await steady.ask(f"text {part}")
        except ChatError as error:
            problem = str(error)
            break
        world.repeated = False
        tokens = (reply.input_tokens, reply.cached_tokens, reply.output_tokens)
        world.record.calls.append(Call(reply.message, *tokens))
        if world.trial.injected == "silent" and world.silences < 3:
            world.silences += 1
            world.trial.injected = ""
            world.trial.fault_at = world.trial.asked + world.trial.rng.randint(1, 4)
        said += [f"text {part}", reply.text]
        memory = [row["text"] for row in world.made[-1].history]
        require("process", "the_model_remembers_each_message_once", memory == said, len(memory))
        require("process", "the_quota_flows", steady.quota_used == 0.35, steady.quota_used)
    await steady.close()
    ends = [process.returncode is not None for process in world.made]
    require("process", "each_process_has_ended", all(ends), ends)
    healthy = fault in ("", "silent")
    require("process", "only_a_silent_process_is_resumed", healthy == (not problem), problem)
    wanted = world.result.faults["silent"]
    good = len(steady.resumes) == wanted == len(world.made) - 1
    require("process", "only_a_silent_process_is_resumed", good, steady.resumes)
    return problem


def process_world(result: Result) -> None:
    rng, loop = random.Random(f"mixswarm-process/{result.seed}"), VirtualLoop()
    with tempfile.TemporaryDirectory(prefix="mixswarm-sim-") as raw:
        home = Path(raw)
        (home / "empty").mkdir()
        world = Processes(result, rng, loop)
        changes = (
            (asyncio, "create_subprocess_exec", world.spawn),
            (uuid, "uuid4", lambda: uuid.UUID(int=rng.getrandbits(128), version=4)),
            (Path, "home", lambda: home),
            (midgame_chat, "EMPTY_DIR", home / "empty"),
        )
        try:
            with patched(*changes):
                steady = chat.SteadyChat(
                    midgame_fakes.MODEL,
                    "Be good.",
                    session=str(uuid.uuid4()),
                    reply_seconds=rng.choice((60, 300)),
                )
                problem = loop.run_until_complete(talk_to_processes(world, steady))
        finally:
            loop.close()
    result.events.append([problem, len(world.made)])
    result.scenarios += 1

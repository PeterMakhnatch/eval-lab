import asyncio
import contextlib
import hashlib
import json
import os
import random
import re
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from harbor.models.agent.context import AgentContext

from midgame import harbor_agent as midgame_agent
from midgame._sim_fakes import Result, VirtualLoop, patched
from midgame.chat import ChatError
from midgame.harbor_agent import MidgameAgent
from midgame.play import first_message
from mixswarm import box, chat, harbor_agent, units
from mixswarm._sim_blocks import check_blocks, check_system
from mixswarm._sim_chat import FakeChat
from mixswarm._sim_complete import check_completes
from mixswarm._sim_empty import check_empties
from mixswarm._sim_fakes import (
    BOX_FAULTS,
    CHAT_FAULTS,
    CHECKOUT,
    CLAIMS_LIMIT,
    PATCH_FAULTS,
    QUEUE_FAULTS,
    SHELL_FAULTS,
    TRANSFER_FAULTS,
    FakeEnvironment,
    World,
    fake_units,
)
from mixswarm._sim_stall import FakeInner, check_stalls
from mixswarm._sim_tags import TEAM_ALONE, check_earlier, check_tags, check_team
from mixswarm.harbor_agent import SwarmAgent
from mixswarm.messages import TEAM_FILE

MODELS = ("claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6")
TASK = "Do the work."
START = 1_800_000_000.0
ENDINGS = ("done", "quit", "cap", "failed", "quota", "cancelled")
SEAT_FAULTS = ("chat_dies", "chat_silent", "chat_does_not_open", "command_hangs")
COVERS = {True: "budget and relay, queue on", False: "budget and relay, queue off"}
STALL_COVERS = {
    True: "stalls, budget and relay, queue on",
    False: "stalls, budget and relay, queue off",
}
BUDGET_NAMES = {True: "told", False: "hidden"}
KINDS = ("told", "demand", "claim")
STEP_KEYS = {"at", "command", "seconds", "code", "output_chars", "call"}


def new_world(result: Result, root: Path, seats: int, steps_max: int, plan: dict) -> World:
    world = World(result, random.Random(result.seed + 1), root, steps_max, plan)
    world.checkout.mkdir(parents=True)
    (world.checkout / "run.py").write_text("print(1)\n")
    (root / "trial__abc" / "agent").mkdir(parents=True)
    assert 1 <= seats <= harbor_agent.SEATS_MAX
    return world


def pick_faults(rng: random.Random, seats: int, queue: bool) -> dict[str, str]:
    plan: dict[str, str] = {}
    if rng.random() < 0.35:
        return plan
    kinds = [name for name in (*CHAT_FAULTS, *SHELL_FAULTS) if name != "cancelled"]
    kinds += QUEUE_FAULTS if queue else ()
    for _ in range(rng.randint(1, 2)):
        plan[f"a{rng.randrange(seats)}"] = rng.choice(kinds)
    if rng.random() < 0.3:
        plan["box"] = rng.choice(BOX_FAULTS)
    if rng.random() < 0.15:
        plan["run"] = "cancelled"
    return plan


@contextlib.contextmanager
def fake_chats(world: World, seeds: list[int]) -> Iterator[None]:
    make_chat = SwarmAgent.make_chat
    chosen: list[int] = []
    talks: dict[Any, FakeChat] = {}

    def make(model: str, system: str, *, session: str, branch: Any) -> FakeChat:
        assert system and session and branch is None
        return talk(model, 0)

    def make_inner(model: str, system: str, *, session: str, branch: Any) -> FakeInner:
        assert system and session
        made = talk(model, chosen.pop()) if chosen else talks[asyncio.current_task()]
        slot = next(slot for slot, names in world.slots.items() if made.seat in names)
        good = model == world.models[slot]
        world.require(made.seat, "each_chat_has_the_model_of_its_slot", good, (slot, model))
        check_system(world, made.seat, system)
        return FakeInner(made, session, branch, talks)

    def talk(model: str, slot: int) -> FakeChat:
        name = world.next_name(slot)
        turn = len(world.slots[slot])
        seed = seeds[slot] if turn == 1 else random.Random(f"{seeds[slot]}/{turn}").getrandbits(48)
        return FakeChat(world, name, model, seed)

    def make_for(self: SwarmAgent, seat: int, model: str, session: str) -> Any:
        chosen.append(seat)
        made = make_chat(self, seat, model, session)
        made.inner.talks = talks
        return made

    async def docker(*args: str) -> str:
        return "0123456789ab" + "0" * 52

    with patched(
        (chat, "SwarmChat", make_inner),
        (SwarmAgent, "make_chat", make_for),
        (harbor_agent, "time", SimpleNamespace(time=lambda: START)),
        (midgame_agent, "ClaudeChat", make),
        (midgame_agent, "docker", docker),
    ):
        yield


def drive(world: World, agent: Any, seeds: list[int], limit: float | None) -> Exception | None:
    environment: Any = FakeEnvironment(world)
    world.context = context = AgentContext()

    async def trial() -> None:
        await agent.setup(environment)
        world.began, world.wall = loop.time(), START
        async with asyncio.timeout(limit):
            await agent.run(TASK, environment, context)

    loop = VirtualLoop()
    try:
        with fake_chats(world, seeds), patched(*fake_units(environment)):
            loop.run_until_complete(trial())
    except Exception as error:
        return error
    finally:
        loop.close()
    return None


def swarm_world(result: Result) -> None:
    play_swarm(result, random.Random(f"mixswarm/{result.seed}"), "hidden", 1)


def relay_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-relay/{result.seed}")
    play_swarm(result, rng, rng.choice(("told", "told", "hidden")), rng.choice((1, 2, 2, 3, 8)))


def stall_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-stall/{result.seed}")
    stalls = {
        "stall_rate": rng.choice((0.05, 0.2, 0.2, 1.0)),
        "reply_seconds": rng.choice((10, 30, 60, 300, 300)),
        "cuts": rng.choice(((), (), (), (1,), (2, 3))),
    }
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 3)), stalls)


def empty_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-empty/{result.seed}")
    empties = {
        "empty_rate": rng.choice((0.0, 0.1, 0.3, 0.3, 0.8)),
        "blanks": rng.choice(((), (), (1,), (2, 5), (1, 2, 3))),
        "stall_rate": rng.choice((0.0, 0.0, 0.2)),
        "again_rate": 0.5,
        "cuts": rng.choice(((), (), (1, 1), (2, 3, 3))),
    }
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 3)), empties)


def extra_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-extra/{result.seed}")
    extras = {
        "extra_rate": rng.choice((0.1, 0.5, 0.9)),
        "extra_told": rng.random() < 0.6,
        "empty_rate": rng.choice((0.0, 0.1)),
        "stall_rate": rng.choice((0.0, 0.05)),
    }
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 3)), extras)


def block_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-block/{result.seed}")
    choices = {
        "blocks": rng.choice((2, 3, 3, 5, 8)),
        "extra_rate": rng.choice((0.2, 0.6, 0.9)),
        "extra_told": rng.random() < 0.6,
        "empty_rate": rng.choice((0.0, 0.1)),
        "stall_rate": rng.choice((0.0, 0.0, 0.1)),
        "again_rate": 0.3,
        "cuts": rng.choice(((), (), (1,), (2, 3, 3))),
    }
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 3)), choices)


def nudge_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-nudge/{result.seed}")
    choices = {
        "nudge": rng.choice((0, 1, 1, 2, 5)),
        "snapshots": True,
        "blocks": rng.choice((1, 1, 3)),
        "extra_rate": rng.choice((0.0, 0.4)),
        "empty_rate": rng.choice((0.0, 0.1)),
        "stall_rate": rng.choice((0.0, 0.0, 0.1)),
        "again_rate": 0.3,
        "cuts": rng.choice(((), (), (1,), (2, 3, 3))),
    }
    world = play_swarm(
        result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 3)), choices
    )
    if not world.git.saved:
        return
    name = rng.choice(sorted(world.git.saved))
    again = {"start_patch": world.git.saved[name], "snapshots": rng.random() < 0.7}
    after = play_swarm(result, rng, "hidden", 1, again)
    if not (after.injected["start_patch_fails"] or after.injected["upload_stalls"]):
        good = after.first_state in (None, world.git.states[name])
        result.require("setup", "a_patch_gives_the_same_files", good, after.first_state)


def tag_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-tags/{result.seed}")
    choices = {
        "strip_tags": rng.random() < 0.75,
        "tag_rate": rng.choice((0.0, 0.3, 0.8)),
        "teammates": rng.choice(("", "told", "told")),
        "queue_rate": 0.3,
        "blocks": rng.choice((1, 1, 3, 5)),
        "extra_rate": rng.choice((0.0, 0.5)),
        "empty_rate": rng.choice((0.0, 0.1)),
        "stall_rate": rng.choice((0.0, 0.1)),
        "again_rate": 0.3,
        "cuts": rng.choice(((), (), (1,), (2, 3, 3))),
    }
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 3)), choices)


def options_of(world: World, budget: str, slow: bool) -> dict[str, str]:
    options = {"seats": ",".join(world.models), "steps_max": str(world.steps_max)}
    options |= {"budget": budget, "relay": str(world.relay)}
    options |= {"reply_seconds": str(world.reply_seconds)} if slow else {}
    options |= {"extra_blocks": "told"} if world.extra_told else {}
    options |= {"blocks": str(world.blocks)} if world.blocks > 1 else {}
    options |= {"nudge": str(world.nudge)} if world.nudge else {}
    options |= {"snapshots": "on"} if world.snapshots else {}
    options |= {"strip_tags": "on"} if world.strip_tags else {}
    options |= {"teammates": world.teammates} if world.teammates else {}
    options |= {"nudge_told": str(world.nudge_told)} if world.nudge_told else {}
    options |= {"nudge_kind": world.nudge_kind} if world.nudge_kind != "told" else {}
    options |= {"earlier": "told"} if world.earlier else {}
    return options


def check_kind_choice(result: Result, rng: random.Random) -> None:
    kind = rng.choice(KINDS[1:])
    options = rng.choice(({}, {"nudge": "2", "snapshots": "on"}))
    try:
        SwarmAgent(Path("/tmp/mixswarm-sim/agent"), seats="a", nudge_kind=kind, **options)
    except ValueError as error:
        good = "needs nudge_told above 0" in str(error)
    else:
        good = False
    result.require("options", "a_kind_needs_nudge_told", good, (kind, options))


def left_world(result: Result) -> None:
    play_left(result, "left", KINDS[:1], (1, 2, 3, 5))


def kind_world(result: Result) -> None:
    check_kind_choice(result, random.Random(f"mixswarm-kind-choice/{result.seed}"))
    play_left(result, "kind", KINDS[1:], (1, 5, 5, 2))


def play_left(result: Result, name: str, kinds: tuple[str, ...], nudges: tuple[int, ...]) -> None:
    rng = random.Random(f"mixswarm-{name}/{result.seed}")
    chance = random.Random(f"mixswarm-{name}-extra/{result.seed}")

    def choices() -> dict[str, Any]:
        nudge = rng.choice(nudges)
        nudge_told = rng.randint(0, nudge)
        return {
            "nudge": nudge,
            "nudge_told": nudge_told,
            "nudge_kind": chance.choice(kinds) if nudge_told and len(kinds) > 1 else KINDS[0],
            "snapshots": True,
            "extra_told": chance.random() < 0.5,
            "extra_rate": chance.choice((0.0, 0.0, 0.4)),
            "strip_tags": rng.random() < 0.5,
            "tag_rate": rng.choice((0.0, 0.4)),
            "teammates": rng.choice(("", "told")),
            "queue_rate": 0.4,
            "blocks": rng.choice((1, 1, 3)),
            "empty_rate": rng.choice((0.0, 0.1)),
            "stall_rate": rng.choice((0.0, 0.0, 0.1)),
            "again_rate": 0.3,
            "cuts": rng.choice(((), (), (2, 3, 3))),
        }

    budget, relay = rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 5))
    world = play_swarm(result, rng, budget, relay, choices())
    if not world.git.saved:
        return
    patch = world.git.saved[rng.choice(sorted(world.git.saved))]
    again = {**choices(), "start_patch": patch, "earlier": rng.random() < 0.75}
    if rng.random() < 0.3:
        again |= {"nudge": 0, "nudge_told": 0, "nudge_kind": KINDS[0], "snapshots": False}
    play_swarm(result, rng, rng.choice(("told", "hidden")), rng.choice((1, 1, 2, 5)), again)


def play_swarm(
    result: Result, rng: random.Random, budget: str, relay: int, stalls: dict | None = None
) -> World:
    seats, steps_max = rng.choice((1, 2, 2, 3, 3, 3, 4, 8)), rng.randint(3, 20)
    queue = seats > 1 and rng.random() < (stalls or {}).get("queue_rate", 0.8)
    if stalls:
        steps_max += rng.choice((0, 0, 20))
    models = [rng.choice(MODELS) for _ in range(seats)]
    seeds = [rng.getrandbits(48) for _ in range(seats)]
    plan = pick_faults(rng, seats, queue)
    if relay > 1:
        plan = {later(rng, name, relay): fault for name, fault in plan.items()}
    limit = rng.uniform(20, 300 * relay) if plan.get("run") else None
    with tempfile.TemporaryDirectory(prefix="mixswarm-sim-") as raw:
        world = new_world(result, Path(raw), seats, steps_max, plan)
        world.relay, world.told, world.models = relay, budget == "told", models
        for name, value in (stalls or {}).items():
            setattr(world, name, value)
        logs = world.root / "trial__abc" / "agent"
        if world.due("box", "record_is_a_folder"):
            world.inject("record_is_a_folder")
            (logs / harbor_agent.RECORD_FILE).mkdir()
        options = options_of(world, budget, bool(stalls))
        if world.start_patch:
            (world.root / "given.patch").write_bytes(world.start_patch)
            options["start_patch"] = str(world.root / "given.patch")
        if world.snapshots and "box" not in plan and rng.random() < 0.4:
            plan["box"] = rng.choice(PATCH_FAULTS)
        chance = random.Random(f"transfer/{world.start_patch!r}/{result.seed}")
        if (world.snapshots or world.start_patch) and chance.random() < 0.1:
            plan["box"] = chance.choice(TRANSFER_FAULTS)
        planned = {chat.CUT_NAME: world.cuts, chat.EMPTY_NAME: world.blanks}
        values = {name: ",".join(map(str, calls)) for name, calls in planned.items()}
        with patched((os, "environ", values)):
            agent = SwarmAgent(logs, **options, queue="on" if queue else "off")
        error = drive(world, agent, seeds, limit)
        if world.injected["start_patch_fails"] or world.injected["upload_stalls"]:
            good = isinstance(error, box.BoxError) and not world.chats
            world.require("setup", "a_bad_start_patch_means_no_ask", good, error)
            result.scenarios += 1
            return world
        if isinstance(error, TimeoutError):
            world.inject("cancelled")
        record = check_record(world, logs, models, queue, error)
        check_error(world, record, error)
        check_seats(world, record)
        check_slots(world, record, models)
        check_stalls(world, logs, record)
        check_empties(world, logs, record)
        check_blocks(world, logs, record)
        check_completes(world, logs, record)
        check_tags(world, logs, record)
        check_team(world, record)
        check_earlier(world)
        if queue:
            check_queue(world, logs, record)
        check_checkout(world, logs, record)
        result.scenarios += 1
        text = json.dumps([record["seats"], record["queue"]], sort_keys=True)
        result.events.append(hashlib.sha256(text.replace(raw, "folder").encode()).hexdigest())
        result.faults["contested claims"] += world.contests
        if budget == "told" and any(len(names) > 1 for names in world.slots.values()):
            result.faults[COVERS[queue]] += 1
            if any(len(talk.inners) > 1 for talk in world.chats.values()):
                result.faults[STALL_COVERS[queue]] += 1
    return world


def later(rng: random.Random, name: str, relay: int) -> str:
    turn = rng.randint(1, min(relay, 3))
    return f"{name}r{turn}" if turn > 1 and name not in ("box", "run") else name


def check_record(
    world: World, logs: Path, models: list[str], queue: bool, error: Exception | None
) -> dict:
    record = json.loads((logs / harbor_agent.RECORD_FILE).read_text())
    firsts = [row["model"] for row in record["seats"] if row["turn"] == 1]
    whole = firsts == models and record["checkout"] is not None
    whole = whole and {row["seat"] for row in record["seats"]} == set(world.chats)
    world.require("record", "the_record_is_complete", whole, record["checkout"])
    world.require("record", "the_queue_is_reported", (record["queue"] is not None) == queue)
    for row in record["seats"]:
        name, chat = row["seat"], world.chats[row["seat"]]
        ran = len(world.texts.get(name, []))
        good = row["ending"] in ENDINGS and row["ended_at"] >= row["started_at"] > 0
        world.require(name, "each_seat_has_an_ending", good, row["ending"])
        steps, tokens = row["steps"], row["tokens"]
        kept = len(steps) in (ran, ran + (row["ending"] in ("cancelled", "failed")))
        world.require(name, "a_row_for_each_command", kept, (len(steps), ran))
        keys = STEP_KEYS | ({"tags_removed"} if world.strip_tags else set())
        whole = all(set(step) == keys and step["at"] and step["command"] for step in steps)
        ends = [step["output_chars"] is not None for step in steps]
        world.require(name, "each_row_is_complete", whole and all(ends[:-1]), steps[-1:])
        good = row["calls"] == chat.replies and row["asks"] == len(chat.asked)
        world.require(name, "each_call_is_counted", good, row["calls"])
        world.require(name, "tokens_are_summed", tokens["output_tokens"] == 20 * chat.replies)
        world.require(name, "the_chat_is_closed", chat.closed or error is not None)
        story = json.loads((logs / f"swarm-seat-{name}.json").read_text())
        good = len(story["calls"]) == chat.replies and "session" not in story
        world.require(name, "the_story_has_no_session_name", good)
    return record


def check_error(world: World, record: dict, error: Exception | None) -> None:
    endings = [row["ending"] for row in record["seats"]]
    failed = [row["seat"] for row in record["seats"] if row["error"]]
    world.require("run", "failed_seats_are_named", record["failed_seats"] == failed, failed)
    if world.injected["cancelled"]:
        return
    told = (world.context.metadata or {}).get("failed_seats")
    world.require("run", "harbor_gets_each_failed_chat", told == failed, (told, failed))
    wanted = "quota" in endings or len(failed) == len(world.slots)
    detail = (endings, str(error))
    world.require("run", "the_run_is_an_error_when_stated", (error is not None) == wanted, detail)
    if "quota" in endings:
        text = isinstance(error, ChatError) and "of the weekly quota" in str(error)
        world.require("run", "the_quota_stop_is_named", text, error)
    for row in record["seats"]:
        planted = world.faults.get(row["seat"], "")
        talk = world.chats[row["seat"]]
        lost = talk.lost() or talk.fell_silent()
        lost = lost or "planted: chat_does_not_close" in str(row["error"])
        if world.injected["quota"] or world.lost or planted in SEAT_FAULTS or lost:
            continue
        good = row["ending"] in ("done", "quit", "cap")
        world.require(row["seat"], "a_failed_seat_ends_no_other", good, row["error"])


def check_seats(world: World, record: dict) -> None:
    queue, others = record["options"]["queue"], len(world.slots) - 1
    team = TEAM_FILE.read_text().rstrip("\n").format(others=others, units="units") if queue else ""
    if world.teammates == "told" and others and not queue:
        team = TEAM_ALONE.format(others=others)
    for name, talk in world.chats.items():
        if not talk.asked:
            continue
        head, text = first_message(TASK) + team, talk.asked[0]
        parts = re.findall(r"^## (.+)$", text.removeprefix(head), re.MULTILINE)
        wanted = ["Earlier work"] * ("r" in name or world.earlier) + ["Budget"] * world.told
        good = text.startswith(head) and (parts == wanted if wanted else text == head)
        world.require(name, "the_first_message_is_right", good, text[len(head) :])
        before = text.removeprefix(head).partition("\n\n## ")[0]
        world.require(name, "no_text_comes_before_a_section", not before, before)
        if world.told:
            good = parts[-1:] == ["Budget"] and f"at most {world.steps_max} commands" in text
            world.require(name, "the_first_message_has_the_budget", good, parts)
        if not wanted:
            world.require(name, "no_new_text_without_the_options", text == head, parts)
    if not queue:
        world.require("queue", "no_queue_when_off", not world.installed)


def check_slots(world: World, record: dict, models: list[str]) -> None:
    options = record["options"]
    good = options["relay"] == world.relay and options["budget"] == BUDGET_NAMES[world.told]
    world.require("record", "the_options_are_recorded", good, options)
    for slot, names in world.slots.items():
        rows = [row for row in record["seats"] if row["slot"] == slot]
        good = [row["seat"] for row in rows] == names
        good = good and [row["turn"] for row in rows] == [*range(1, len(rows) + 1)]
        good = good and all(row["model"] == models[slot] for row in rows)
        world.require(f"slot {slot}", "a_row_for_each_chat_of_a_slot", good, names)
        early = [
            row
            for row in rows[:-1]
            if row["error"] or any("swarm-complete-" not in text for text in row["problems"])
        ]
        world.require(f"slot {slot}", "a_failed_chat_ends_its_slot", not early, early)
        ends = [row["ending"] for row in rows[:-1]]
        good = all(ending in ("done", "quit", "cap") for ending in ends)
        world.require(f"slot {slot}", "only_an_ended_chat_has_a_next_one", good, ends)
        full = len(rows) == world.relay or bool(rows[-1]["error"]) or world.injected["cancelled"]
        world.require(f"slot {slot}", "a_short_slot_is_named", bool(full), len(rows))


def check_queue(world: World, logs: Path, record: dict) -> None:
    lines = (logs / harbor_agent.QUEUE_FILE).read_text().splitlines()
    events, found = [json.loads(line) for line in lines], record["queue"]
    if world.lost or world.damaged:
        good = found["problem"] or found["damaged"] or not found["whole"]
        told = bool(good) or (world.damaged and not world.lost and found["events"] == len(lines))
        world.require("queue", "damage_is_reported", told, found)
        world.require("queue", "damage_is_not_whole", not world.lost or not found["whole"], found)
        return
    numbers = [event["n"] for event in events]
    whole = found["whole"] and numbers == [*range(1, len(events) + 1)]
    world.require("queue", "the_event_log_is_whole", whole, found)
    owners: dict[str, str] = {}
    for event in events:
        name, agent = event["unit"], event["agent"]
        if event["op"] == "claim":
            world.require("queue", "one_owner_in_the_log", name not in owners, event)
            owners[name] = agent
            count = [*owners.values()].count(agent)
            world.require("queue", "the_limit_holds_in_the_log", count <= CLAIMS_LIMIT, event)
        if event["op"] in ("done", "release"):
            owners.pop(name, None)
    world.require("queue", "ended_seats_hold_no_claim", not owners, owners)
    ends = {event["text"] for event in events if event["op"] == "end"}
    world.require("queue", "each_seat_has_ended", ends == set(world.chats), ends)
    back = sum(len(row["claims_given_back"]) for row in record["seats"])
    said = sum(event["op"] == "release" and event["agent"] == units.HARNESS for event in events)
    world.require("queue", "claims_given_back_are_counted", back <= said, (back, said))


def check_checkout(world: World, logs: Path, record: dict) -> None:
    found = record["checkout"]
    if world.lost or world.injected["archive_fails"]:
        world.require("checkout", "a_lost_copy_is_named", bool(found["problem"]), found)
        return
    world.require("checkout", "the_path_is_found", found["path"] == CHECKOUT, found)
    if world.injected["archive_too_big"]:
        good = found["saved"] == "listing" and (logs / "swarm-checkout.txt").exists()
        world.require("checkout", "a_big_checkout_gives_a_list", good, found)
        return
    with tarfile.open(logs / "swarm-checkout.tar.gz") as archive:
        names = {name.removeprefix("app/") for name in archive.getnames()} - {"app"}
    wanted = {path.name for path in world.checkout.iterdir()}
    world.require("checkout", "the_copy_has_each_file", names == wanted, (names, wanted))
    changed = bool(world.injected["archive_changes"]) == bool(found["problem"])
    world.require("checkout", "a_change_is_named", changed, found)


def parity_world(result: Result) -> None:
    rng = random.Random(f"mixswarm-parity/{result.seed}")
    model, steps_max, seeds = rng.choice(MODELS), rng.randint(2, 12), [rng.getrandbits(48)]
    fault = rng.choice(("", "", "chat_dies", "quota", "command_hangs", "container_lost"))
    seen = []
    for kind in ("midgame", "swarm"):
        with tempfile.TemporaryDirectory(prefix="mixswarm-sim-") as raw:
            world = new_world(result, Path(raw), 1, steps_max, {"a0": fault})
            world.stops_at_once, world.models = kind == "swarm", [model]
            logs = world.root / "trial__abc" / "agent"
            agent: Any = (
                SwarmAgent(logs, seats=model, steps_max=str(steps_max), queue="off")
                if kind == "swarm"
                else MidgameAgent(logs, model_name=model, steps_max=steps_max)
            )
            error = drive(world, agent, seeds, None)
            name = "swarm-seat-a0.json" if kind == "swarm" else midgame_agent.RECORD_FILE
            history = json.loads((logs / name).read_text())["history"]
            asked = world.chats["a0"].asked
            seen.append([world.texts.get("a0", []), asked, history, str(error)])
    midgame, swarm = seen
    good = midgame[0] == swarm[0]
    if fault == "quota":
        good = good and all(a[: len(b)] == b for a, b in zip(midgame[1:3], swarm[1:3], strict=True))
    else:
        good = good and midgame == swarm
    result.require("parity", "one_seat_plays_like_midgame", good, (midgame[3], swarm[3]))
    result.scenarios += 1

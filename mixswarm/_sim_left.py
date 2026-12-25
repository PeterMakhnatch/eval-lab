import random
from pathlib import Path
from typing import Any

from midgame._sim_fakes import Result
from mixswarm._sim_world import play_swarm
from mixswarm.harbor_agent import SwarmAgent

KINDS = ("told", "demand", "claim")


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

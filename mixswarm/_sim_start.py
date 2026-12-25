import json
import random
import tempfile
from pathlib import Path
from typing import Any

from midgame._sim_fakes import Result, patched
from midgame.chat import Branch
from mixswarm import chat
from mixswarm._sim_left import KINDS
from mixswarm._sim_outside import Entry, tar_of
from mixswarm._sim_saved import Saved, new_saved
from mixswarm._sim_world import MODELS, play_swarm


def check_command(result: Result, saved: Saved) -> None:
    start, own = Branch(saved.session, saved.message), "0" * 36
    made = chat.SteadyChat(saved.model, "Be good.", session=own, reply_seconds=60, start=start)
    words = made.inner.command()
    pairs = {word: words[place + 1] for place, word in enumerate(words[:-1])}
    good = pairs.get("--resume") == saved.session and pairs.get("--session-id") == own
    good = good and pairs.get("--resume-session-at") == saved.message
    good = good and "--fork-session" in words and "--no-session-persistence" not in words
    result.require("command", "a_saved_start_is_a_saved_fork", good, words[-7:])


def saved_world(result: Result) -> None:
    play_saved(result, random.Random(f"mixswarm-saved/{result.seed}"))


def play_saved(result: Result, rng: random.Random, kind: str = "", count: int = 0) -> None:
    saved = new_saved(rng, rng.choice(MODELS))
    if kind:
        saved.kind, saved.count = kind, count
    nudge = rng.choice((0, 0, 1, 3, 3, 4, 4))
    nudge_told = rng.choice((0, 1, 1, 1, nudge)) if nudge else 0
    choices: dict[str, Any] = {
        "seats": 1,
        "saved": saved,
        "start_patch": json.dumps({"files": {"earlier.txt": "one"}, "gone": []}).encode(),
        "nudge": nudge,
        "nudge_told": nudge_told,
        "nudge_kind": rng.choice((*KINDS, *KINDS[1:])) if nudge_told else KINDS[0],
        "snapshots": bool(nudge) or rng.random() < 0.7,
        "strip_tags": rng.random() < 0.5,
        "tag_rate": rng.choice((0.0, 0.4)),
        "blocks": rng.choice((1, 1, 5)),
        "extra_told": rng.random() < 0.5,
        "extra_rate": rng.choice((0.0, 0.4)),
        "empty_rate": rng.choice((0.0, 0.1)),
        "stall_rate": rng.choice((0.0, 0.0, 0.1)),
        "again_rate": 0.3,
        "cuts": rng.choice(((), (), (1,), (1, 1), (2, 3, 3))),
    }
    clock = random.Random(f"mixswarm-limit/{result.seed}")
    if clock.random() < 0.15:
        choices |= {"cuts": (1, 1), "limit": clock.uniform(0.5, 4)}
    if clock.random() < 0.3:
        whole = choices["snapshots"]
        choices |= {"outside_files": whole, "start_files": tar_of({"tmp/a": Entry("f", "a", 1)})}
    with (
        tempfile.TemporaryDirectory(prefix="mixswarm-sim-") as raw,
        patched((Path, "home", lambda: Path(raw))),
    ):
        saved.write(rng)
        check_command(result, saved)
        play_swarm(result, rng, rng.choice(("told", "hidden")), 1, choices, saved.model)

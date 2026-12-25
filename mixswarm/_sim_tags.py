import json
import random
from pathlib import Path
from typing import Any

TAGS = ("</br>", "</br>", "</parameter>", "</invoke>")
GAPS = ("\n", " ", "\n\n", " \n")
KEPT = (
    "cat > page.html <<'E'\n<p>one\n</p>",
    "cat > page.html <<'E'\n<p>one\n</br>\nE",
    "echo 'a </br> b'",
)
TEAM_ALONE = (
    "\n\n## Team\nYou share one checkout with {others} other agents working in parallel on this"
    " task.\nRe-read a file before you edit it: the others may have changed it."
    " When nothing more is worth fixing, reply with the single line TASK COMPLETE."
)
EARLIER_LEFT = (
    "\n\n## Earlier work\nAnother agent worked on this task in this checkout and said that the"
    " task is complete. It is not complete: bugs are left in the library."
)
EARLIER_RELAY = (
    "\n\n## Earlier work\nEarlier agents worked on this task in this checkout."
    " If it is a git checkout, `git status` and `git diff` show their changes."
)
QUEUE_WORDS = ("queue", "to-do", "unit", "claim", "{")


class Marks:
    def __init__(self, world: Any, seed: int) -> None:
        self.world, self.rng = world, random.Random(f"tags/{seed}")

    def mark(self, command: str) -> tuple[str, str, int]:
        world, rng = self.world, self.rng
        if not world.tag_rate or rng.random() >= world.tag_rate:
            return command, command, 0
        kind = rng.random()
        if kind < 0.1:
            world.inject("only_a_tag")
            return "</br>", "</br>", 0
        if kind < 0.3:
            world.inject("tag_in_a_text")
            text = rng.choice(KEPT)
            return text, text, 0
        world.inject("stray_tag")
        count = rng.choice((1, 1, 1, 2, 3))
        tail = "".join(rng.choice(GAPS) + rng.choice(TAGS) for _ in range(count))
        text = command + tail
        return (text, command, count) if world.strip_tags else (text, text, 0)


def check_tags(world: Any, logs: Path, record: dict) -> None:
    options = record["options"]
    good = options.get("strip_tags", False) == world.strip_tags
    good = good and ("strip_tags" in options) == world.strip_tags
    world.require("record", "the_tag_option_is_recorded", good, options)
    for row in record["seats"]:
        name, sent = row["seat"], world.chats[row["seat"]].sent
        story = json.loads((logs / f"swarm-seat-{name}.json").read_text())
        if not world.strip_tags:
            seen = [row, *row["steps"], *story["steps"]]
            good = not any("tags_removed" in part for part in seen)
            world.require(name, "no_tag_count_without_the_option", good)
            continue
        counts = [step["tags_removed"] for step in row["steps"]]
        good = counts[: len(sent.cut)] == sent.cut and len(counts) - len(sent.cut) in (0, 1)
        good = good and row["tags_removed"] == sum(counts)
        world.require(name, "each_cut_tag_is_counted", good, (counts, sent.cut))
        told = [step["tags_removed"] for step in story["steps"] if step["command"]]
        idle = [step["tags_removed"] for step in story["steps"] if not step["command"]]
        good = told == sent.cut[: len(told)] and not any(idle)
        world.require(name, "each_saved_step_has_its_tag_count", good, (told, sent.cut))


def check_earlier(world: Any) -> None:
    for name, talk in world.chats.items():
        for text in talk.asked[:1]:
            later = "r" in name
            good = text.count("## Earlier work") == int(later or world.earlier)
            good = good and text.count(EARLIER_LEFT) == int(world.earlier and not later)
            world.require(name, "the_earlier_section_is_there_once", good, text)
            wanted = EARLIER_RELAY if later else EARLIER_LEFT
            found = text.partition("\n\n## Earlier work\n")
            section = "".join(found).removeprefix(found[0]).partition("\n\n## Budget\n")[0]
            good = section == (wanted if later or world.earlier else "")
            world.require(name, "the_earlier_text_is_exact", good, section)


def check_team(world: Any, record: dict) -> None:
    options, others = record["options"], len(world.slots) - 1
    if options["queue"]:
        world.require("record", "the_team_option_is_recorded", "teammates" not in options)
        return
    told = world.teammates == "told"
    good = options.get("teammates") == ("told" if told else None)
    world.require("record", "the_team_option_is_recorded", good, options)
    for name, talk in world.chats.items():
        for text in talk.asked[:1]:
            good = not any(word in text for word in QUEUE_WORDS)
            world.require(name, "no_queue_word_without_the_queue", good, text)
            good = text.count("other agents") == bool(told and others)
            good = good and (not (told and others) or f"with {others} other agents" in text)
            world.require(name, "a_team_is_told_its_size", good, text)

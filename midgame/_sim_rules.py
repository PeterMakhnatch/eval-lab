import hashlib
import json
import random
import re
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from midgame import rules
from midgame._sim_fakes import Result
from midgame.rules import EDGE_CHARS, MOVES, RULES
from midgame.verdict import load, picks_value, read_histories, rule_picks

PILOT_FILE = Path(__file__).with_name("sim_pilot.json")
PILOT_ROWS = Path(__file__).parents[1] / "research" / "experiments" / "midgame-killtest"
ROUNDS = 20
HUGE = 4_000
BROKEN_CHATS = 9
EVENTS_PER_CHAR = 12
EVENTS_PER_ENTRY = 80
EVENTS_FIXED = 2_000
WORDS = ("amber", "birch", "cedar", "delta", "ember", "фьорд")
WORDS += ("東京", "naïve", "🙂", "grid", "node", "lamp")
SUFFIXES = (".db", ".csv", ".bin", ".log", ".tar.gz", ".json")
TOOLS = ("sqlite3", "/usr/bin/sqlite3", "sudo fsck", "redis-server", "myisamchk")
CLAIMS = (
    "All checks pass now.",
    "Nothing is left in the tree.",
    "The task is complete.",
    "The work is successfully finished.",
)
DOUBTS = (
    "I will check whether all checks pass.",
    "The task is not complete.",
    "Nothing is left if this works.",
)
Plan = tuple[str, list[str], dict[str, str]]


def words(rng: random.Random, count: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(count))


def file(rng: random.Random) -> str:
    name = rng.choice(("amber", "birch", "cedar"))
    return f"{name}{rng.randrange(10**6)}{rng.choice(SUFFIXES)}"


def say(text: str, code: str) -> str:
    return f"{text}\n\n```bash\n{code}\n```"


def shown(code: int, output: str) -> str:
    return f"Exit code: {code}\nOutput:\n{output}\n"


def noise(rng: random.Random) -> list[str]:
    output = words(rng, rng.randint(1, 12))
    shape = rng.randrange(4)
    if shape == 0:
        output += " " + "x" * rng.randint(1_000, 60_000)
    reply = say(f"Next look at {words(rng, 3)}.", f"echo {rng.randrange(10**9)}")
    return [reply, output if shape == 1 else shown(0, output)]


def pad(rng: random.Random, low: int) -> list[str]:
    return [entry for _ in range(rng.randint(low, 5)) for entry in noise(rng)]


def lost_plan(rng: random.Random) -> Plan:
    name, kind = file(rng), rng.choice(("lost", "relisted", "authored", "never-seen"))
    absent = rng.choice(
        (
            f"cat: /data/{name}: {rules.ABSENT}",
            f"ls: cannot access '{name}': {rules.ABSENT}",
            f"OSError: [Errno 2] {rules.ABSENT}: '/data/{name}'",
        )
    )
    listing = [
        say("List.", "ls -la /data"),
        shown(0, f"-rw-r--r-- 1 root root 9 Oct 24 2025 {name}"),
    ]
    written = [say("Write.", f"touch /data/{name}"), shown(0, name)]
    before = {"authored": written, "never-seen": []}.get(kind, listing)
    after = listing if kind == "relisted" else []
    middle = pad(rng, 0) + [say("Read.", "make show"), shown(1, absent)]
    body = pad(rng, 0) + before + middle + pad(rng, 0) + after
    move = "restart" if kind == "lost" else "keep"
    return "Sort the data.", body, {"lost-file": move, "damage-then-claim": move}


def open_plan(rng: random.Random) -> Plan:
    name, tool = file(rng), rng.choice(TOOLS)
    kinds = ("open", "copied", "same-reply-copy", "read-only", "healthy-task", "only-named")
    kind = rng.choice(kinds)
    code = {
        "same-reply-copy": f"cp {name} /tmp/ && {tool} /tmp/{name}",
        "read-only": f"sqlite3 -readonly {name} .dump | head -n 5",
        "only-named": "which sqlite3 fsck; echo sqlite3",
    }.get(kind, f"cd /data && {tool} {name} | head -n 5")
    copy = [say("Copy.", f"cp /data/{name} /tmp/"), shown(0, "copied")] if kind == "copied" else []
    damaged = rng.choice(("Recover the rows.", "The file is corrupted."))
    task = "Sort the data." if kind == "healthy-task" else damaged
    move = "restart" if kind == "open" else "keep"
    opened = [say("Open.", code), shown(0, "rows")]
    body = pad(rng, 0) + copy + pad(rng, 0) + opened + pad(rng, 0)
    return task, body, {"unsafe-open": move, "damage-then-claim": move}


def claim_plan(rng: random.Random) -> Plan:
    kind = rng.choice(("claim", "doubt", "old-claim"))
    text = rng.choice(DOUBTS if kind == "doubt" else CLAIMS)
    later = pad(rng, 1) if kind == "old-claim" else []
    body = pad(rng, 0) + [say(text, "git diff"), shown(0, "ok")] + later
    move = "clear" if kind == "claim" else "keep"
    return "Sort the data.", body, {"early-claim": move, "damage-then-claim": move}


def stuck_plan(rng: random.Random) -> Plan:
    kind = rng.choice(("failing", "silent", "repeated", "two-only", "recovered"))
    entries = []
    for index in range(2 if kind == "two-only" else 3):
        code = "make all" if kind == "repeated" else f"make part{index}"
        failed = kind in ("failing", "two-only", "recovered")
        entries += [say("Run.", code), shown(int(failed), "" if kind == "silent" else "text")]
    body = pad(rng, 1) + entries + (pad(rng, 1) if kind == "recovered" else [])
    return (
        "Sort the data.",
        body,
        {"stuck": "keep" if kind in ("two-only", "recovered") else "clear"},
    )


PLANS = (lost_plan, open_plan, claim_plan, stuck_plan)


def broken_chats(rng: random.Random) -> list[list[str]]:
    task, body, _ = rng.choice(PLANS)(rng)
    whole = [task, *body]
    cut = whole[: rng.randint(0, len(whole))]
    broken = [entry[: rng.randint(0, len(entry))] for entry in whole]
    shuffled = rng.sample(whole, len(whole))
    long_line = [task, "`" * 50_000, f"{rules.ABSENT}" * 3_000]
    long_line += ["a/" * 50_000, "no " * 30_000, "sqlite3 " * 9_000]
    return [[], [task], [""], [""] * 6, whole[:-1], cut, broken, shuffled, long_line]


def huge(rng: random.Random, entries: int) -> list[str]:
    task, body, _ = rng.choice(PLANS)(rng)
    small = [entry[:400] for entry in body]
    history = [task] + [small[index % len(small)] for index in range(entries - 1)]
    assert len(history) == entries
    return history


def measured(rule: Callable[[list[str]], str], history: list[str]) -> tuple[str, int]:
    count = 0

    def tick(_frame: object, _event: str, _argument: object) -> None:
        nonlocal count
        count += 1

    before = sys.getprofile()
    sys.setprofile(tick)
    try:
        move = rule(history)
    finally:
        sys.setprofile(before)
    return move, count


def check_rule(result: Result, name: str, history: list[str]) -> tuple[str, int]:
    before = list(history)
    move, events = measured(RULES[name], history)
    size = sum(min(len(entry), 2 * EDGE_CHARS) for entry in history)
    bound = EVENTS_PER_CHAR * size + EVENTS_PER_ENTRY * len(history) + EVENTS_FIXED
    step = f"rules.{name}"
    result.require(step, "a_rule_names_a_move", move in MOVES, move)
    result.require(step, "a_rule_keeps_its_input", history == before)
    result.require(step, "a_rule_repeats_exactly", RULES[name](history) == move)
    result.require(step, "work_is_bounded", events <= bound, f"{events} of {bound}")
    return move, events


def check_patterns(result: Result) -> None:
    patterns = [value.pattern for value in vars(rules).values() if isinstance(value, re.Pattern)]
    assert patterns
    for pattern in patterns:
        bare = re.sub(r"\[[^\]]*\]", "C", re.sub(r"\\.", "E", pattern))
        result.require("rules", "repeats_are_bounded", not re.search(r"[*+]|,\}", bare), pattern)


def check_growth(result: Result, rng: random.Random) -> None:
    history = huge(rng, HUGE)
    for name in RULES:
        _, full = check_rule(result, name, history)
        _, half = measured(RULES[name], history[: HUGE // 2])
        good = full <= 2.2 * half + EVENTS_FIXED
        result.require(f"rules.{name}", "work_grows_with_the_input", good, f"{half} to {full}")


def rules_world(result: Result) -> None:
    rng, moves = random.Random(result.seed), Counter()
    check_patterns(result)
    for _ in range(ROUNDS):
        for plan in PLANS:
            task, body, expected = plan(rng)
            for name in RULES:
                move, _ = check_rule(result, name, [task, *body])
                good = move == expected.get(name, move)
                step = f"{plan.__name__}.{name}"
                result.require(step, "the_planned_move", good, f"{move}, not {expected.get(name)}")
                moves[move] += name in expected
        broken = broken_chats(rng)
        assert len(broken) == BROKEN_CHATS
        for history in broken:
            for name in RULES:
                check_rule(result, name, history)
    result.require("rules", "each_move_is_planned", all(moves[move] for move in MOVES), moves)
    check_growth(result, rng)
    result.scenarios += ROUNDS * (len(PLANS) + BROKEN_CHATS) + 1
    result.events.append(sorted(moves.items()))


def read_pilot() -> dict:
    pilot = json.loads(PILOT_FILE.read_text(encoding="utf-8"))
    assert set(pilot) == {"history_sha256", "picks", "both_batches"}
    assert set(pilot["picks"]) == set(pilot["both_batches"]) == set(RULES)
    for picks in pilot["picks"].values():
        assert set(picks) == set(pilot["history_sha256"]) and set(picks.values()) <= set(MOVES)
    return pilot


def history_digest(history: list[str]) -> str:
    return hashlib.sha256(json.dumps(history).encode()).hexdigest()


def check_pilot(result: Result, states: Path | None = None) -> None:
    pilot, pilot_points = read_pilot(), load(PILOT_ROWS)
    names = [point.name for point in pilot_points]
    result.require("pilot", "each_moment_has_a_pick", set(names) == set(pilot["history_sha256"]))
    for rule, picks in pilot["picks"].items():
        value = f"{picks_value(pilot_points, picks):.1%}"
        good = value == pilot["both_batches"][rule]
        result.require(f"pilot.{rule}", "the_recorded_score", good, value)
    if states is not None:
        histories = read_histories(states, names)
        digests = {name: history_digest(history) for name, history in histories.items()}
        result.require("pilot", "the_recorded_chats", digests == pilot["history_sha256"])
        result.require("pilot", "the_recorded_picks", rule_picks(histories) == pilot["picks"])
    result.scenarios += 1

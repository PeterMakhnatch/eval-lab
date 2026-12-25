import argparse
import hashlib
import io
import json
import os
import random
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from midgame._sim_fakes import Result, patched
from midgame.shell import SWEEP, wrap
from mixswarm import box, chat, units
from mixswarm._sim_complete import NUDGE_COVERS
from mixswarm._sim_empty import reply_world
from mixswarm._sim_exact import EXACT_PLANTS, exact_world
from mixswarm._sim_fakes import FAULTS
from mixswarm._sim_left import kind_world, left_world
from mixswarm._sim_left_plants import LEFT_PLANTS
from mixswarm._sim_nd_lane import lane_world
from mixswarm._sim_nd_plants import LANE_PLANTS, TABLE_PLANTS
from mixswarm._sim_nd_run import RUN_COVERS, run_world
from mixswarm._sim_nd_run_plants import RUN_PLANTS
from mixswarm._sim_nd_service import LANE_FAULTS
from mixswarm._sim_nd_stops import STOP_COVERS, stops_world
from mixswarm._sim_nd_table import TABLE_COVERS, table_world
from mixswarm._sim_outside_plants import OUTSIDE_PLANTS
from mixswarm._sim_outside_world import check_bounds, outside_world
from mixswarm._sim_plants import PLANTS as FIRST_PLANTS
from mixswarm._sim_saved import SAVED_COVERS
from mixswarm._sim_saved_plants import SAVED_PLANTS
from mixswarm._sim_stall import process_world
from mixswarm._sim_start import saved_world
from mixswarm._sim_tag_plants import TAG_PLANTS
from mixswarm._sim_world import (
    COVERS,
    STALL_COVERS,
    block_world,
    empty_world,
    extra_world,
    nudge_world,
    parity_world,
    relay_world,
    stall_world,
    swarm_world,
    tag_world,
)
from mixswarm.harbor_agent import SwarmAgent

REGRESSIONS = Path(__file__).with_name("sim_regressions.json")
FIXED_SEEDS = tuple(range(1, 201))
SEED_MAX = 2**64 - 1
REGRESSIONS_MAX = 512
PLUGIN_WORLDS = (
    swarm_world,
    relay_world,
    stall_world,
    process_world,
    parity_world,
    empty_world,
    reply_world,
    extra_world,
    block_world,
    nudge_world,
    tag_world,
    left_world,
    kind_world,
    saved_world,
    outside_world,
    exact_world,
)
WORLDS = (*PLUGIN_WORLDS, lane_world, run_world, table_world, stops_world)
HUNT_SEEDS_MAX = 100_000
PLANT_SEEDS_MAX = 200
PLUGIN_PLANTS = (
    FIRST_PLANTS | TAG_PLANTS | LEFT_PLANTS | SAVED_PLANTS | OUTSIDE_PLANTS | EXACT_PLANTS
)
PLANTS = PLUGIN_PLANTS | LANE_PLANTS | RUN_PLANTS | TABLE_PLANTS
PLANT_WORLDS = {
    **dict.fromkeys(PLUGIN_PLANTS, PLUGIN_WORLDS),
    **dict.fromkeys(LANE_PLANTS, (lane_world,)),
    **dict.fromkeys(RUN_PLANTS, (run_world,)),
    **dict.fromkeys(TABLE_PLANTS, (table_world, stops_world)),
}
ND_COVERS = (*LANE_FAULTS, *RUN_COVERS, *TABLE_COVERS, *STOP_COVERS)
ALL_COVERS = (*COVERS.values(), *STALL_COVERS.values())
COVER = "both_options_run_together"


def read_regressions() -> dict:
    saved = json.loads(REGRESSIONS.read_text(encoding="utf-8"))
    assert set(saved) == {"seeds"} and len(saved["seeds"]) <= REGRESSIONS_MAX
    for row in saved["seeds"]:
        assert set(row) == {"seed", "invariant", "found_with"}
        assert type(row["seed"]) is int and 0 <= row["seed"] <= SEED_MAX
        assert row["invariant"] and row["found_with"]
    return saved


def add_regression(row: dict) -> None:
    saved = read_regressions()
    if row not in saved["seeds"]:
        saved["seeds"].append(row)
    assert len(saved["seeds"]) <= REGRESSIONS_MAX
    REGRESSIONS.write_text(json.dumps(saved, indent=1) + "\n", encoding="utf-8")


def run_seed(seed: int, worlds: tuple[Any, ...] = WORLDS) -> Result:
    assert 0 <= seed <= SEED_MAX
    result = Result(seed)
    for world in worlds:
        try:
            world(result)
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require(world.__name__, "the_world_ends", False, text)
    return result


def digest(result: Result) -> str:
    text = json.dumps([result.events, result.scenarios, result.checks], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def refused(action: Callable[[], object], text: str) -> bool:
    try:
        action()
    except ValueError as error:
        return text in str(error)
    return False


def saved_cases(result: Result) -> None:
    logs, one = Path("/tmp/mixswarm-sim/agent"), "0" * 8 + "-0000-4000-8000-" + "0" * 12
    with tempfile.NamedTemporaryFile() as patch:
        whole = {"seats": "a", "resume_session": one, "resume_message": one}
        whole |= {"first_message": "told", "start_patch": patch.name}
        cases = [
            ("resume_session and resume_message need each other", {"resume_message": ""}),
            ("resume_session and resume_message need each other", {"resume_session": ""}),
            ("first_message needs resume_session", {"resume_session": "", "resume_message": ""}),
            ("needs first_message=neutral or told or demand or claim", {"first_message": ""}),
            ("needs first_message=neutral or told or demand or claim", {"first_message": "x"}),
            ("resume_session needs a uuid", {"resume_session": "0" * 36}),
            ("resume_message needs a uuid", {"resume_message": "../one"}),
            ("resume_session needs start_patch", {"start_patch": ""}),
            ("resume_session needs 1 seat", {"seats": "a,b", "queue": "off"}),
            ("resume_session needs queue=off", {"queue": "on"}),
            ("resume_session needs relay=1", {"relay": "2"}),
            ("resume_session needs earlier=hidden", {"earlier": "told"}),
        ]
        for text, change in cases:
            good = refused(lambda given=whole | change: SwarmAgent(logs, **given), text)
            result.require("options", "a_bad_option_is_refused", good, (text, change))
        result.require(
            "options", "a_good_saved_start_is_taken", bool(SwarmAgent(logs, **whole).saved)
        )


def option_cases(result: Result) -> None:
    logs = Path("/tmp/mixswarm-sim/agent")

    def bad(text: str, **options: Any) -> None:
        good = refused(lambda: SwarmAgent(logs, **options), text)
        result.require("options", "a_bad_option_is_refused", good, options)

    bad("1 to 8 model names")
    bad("1 to 8 model names", seats="a,,b")
    bad("1 to 8 model names", seats=",".join("abcdefghi"))
    bad("queue needs on or off", seats="a", queue="maybe")
    bad("steps_max needs", seats="a", steps_max="0")
    bad("steps_max needs", seats="a", steps_max="201")
    bad("budget needs told or hidden", seats="a", budget="maybe")
    bad("extra_blocks needs told or silent", seats="a", extra_blocks="maybe")
    bad("nudge needs", seats="a", nudge="6", snapshots="on")
    bad("nudge above 0 needs on", seats="a", nudge="1")
    bad("snapshots needs on or off", seats="a", snapshots="maybe")
    bad("start_patch needs a file", seats="a", start_patch="/nonexistent/one.patch")
    bad("outside_files needs on or off", seats="a", outside_files="maybe")
    bad("outside_files=on needs snapshots=on", seats="a", outside_files="on")
    bad("start_files needs start_patch", seats="a", start_files="/nonexistent/one.tar.gz")
    given = {"start_patch": __file__, "start_files": "/nonexistent/one.tar.gz"}
    bad("start_files needs a file, 'one.tar.gz' is none", seats="a", **given)
    bad("nudge_told needs a number", seats="a", nudge_told="6")
    bad("is not below it", seats="a", nudge_told="1")
    bad("is not below it", seats="a", nudge="2", snapshots="on", nudge_told="3")
    bad("nudge_kind needs told or demand or claim", seats="a", nudge_kind="neutral")
    bad(
        "nudge_kind needs told or demand or claim",
        seats="a",
        nudge="1",
        snapshots="on",
        nudge_told="1",
        nudge_kind="other",
    )
    bad("nudge_kind=claim needs nudge_told above 0", seats="a", nudge_kind="claim")
    bad("earlier needs told or hidden", seats="a", earlier="maybe")
    bad("earlier=told needs start_patch", seats="a", earlier="told")
    bad("strip_tags needs on or off", seats="a", strip_tags="maybe")
    bad("teammates needs told or hidden", seats="a,b", teammates="maybe")
    bad("teammates needs told or hidden", seats="a,b", queue="off", teammates="maybe")
    bad("needs told when the queue is on", seats="a,b", queue="on", teammates="hidden")
    bad("needs told when the queue is on", seats="a,b", teammates="hidden")
    bad("blocks needs", seats="a", blocks="0")
    bad("blocks needs", seats="a", blocks="9")
    bad("reply_seconds needs", seats="a", reply_seconds="9")
    bad("reply_seconds needs", seats="a", reply_seconds="301")
    for text in ("0", "1,", "a", "2,2,2", ",".join(map(str, range(1, 22)))):
        for name in (chat.CUT_NAME, chat.EMPTY_NAME):
            with patched((os, "environ", {name: text})):
                bad(name, seats="a")
    bad("relay needs", seats="a", relay="0")
    bad("relay needs", seats="a", relay="9")
    wanted: list[tuple[str, str | bool, bool]] = [("a", "", False), ("a,b", "", True)]
    wanted += [("a,b", "off", False), ("a", "on", True), ("a,b", False, False), ("a", True, True)]
    for seats, queue, answer in wanted:
        agent = SwarmAgent(logs, seats=seats, queue=queue)
        result.require("options", "the_queue_choice_is_read", agent.queue == answer, (seats, queue))


def wrap_cases(result: Result) -> None:
    plain, team = (box.seat_wrap("echo hello", "1 7", seats) for seats in (1, 2))
    result.require("wrap", "one_seat_has_the_midgame_text", plain == wrap("echo hello", "1 7"))
    result.require("wrap", "a_team_skips_other_seats", team.count(box.SKIP_OTHERS) == 1)
    same = team.replace(box.SKIP_OTHERS, "") == plain
    result.require("wrap", "nothing_else_differs", same)
    result.require("wrap", "the_sweep_is_there", SWEEP.strip() in plain)


def queue_cases(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="mixswarm-sim-") as folder:

        def say(agent: str, *words: str, given: str = "", code: int = 0) -> str:
            out, err = io.StringIO(), io.StringIO()
            found = units.main([*words], agent, folder, io.StringIO(given), out, err)
            result.require(
                "queue", "the_exit_code_is_right", found == code, (words, err.getvalue())
            )
            return out.getvalue() + err.getvalue()

        def need(text: str, part: str) -> None:
            result.require("queue", "the_answer_is_right", part in text, (part, text))

        say("harness", "start")
        need(say("a0", "add", "Parser drops the last token"), "added u1 Parser drops")
        need(say("a1", "add", " parser  DROPS the last token"), "exists u1 (open)")
        need(
            say("a1", "add", "-f", "-", given="one\n\ntwo\nONE\n"),
            "added 2 (u2-u3), existing 1 (u2)",
        )
        need(say("a0", "claim"), "claimed u1")
        need(say("a1", "claim", "1", code=1), "u1 is claimed by a0")
        need(say("a0", "claim", "U3"), "claimed u3 two")
        need(say("a0", "claim", "u2", code=1), "you hold 2 claims (u1 u3)")
        need(say("a1", "done", "u1", "x", code=1), "u1 is claimed by a0, not you")
        need(say("a0", "done", "u1", "repaired"), "done u1")
        need(say("a1", "ls", "--new"), "= u1 [a0] done: repaired")
        need(say("a1", "ls", "--new"), "nothing new")
        need(say("a0", "release", "u3", "later"), "released u3")
        need(say("a1", "ls"), "open 2  claimed 0  done 1  yours: none")
        need(say("a1", "ls", "--all"), "u1  [done by a0] Parser drops the last token -> repaired")
        need(say("a1", "end", "a0", "x", code=2), "unknown command")
        need(say("harness", "end", "a0", "failed"), "[]")
        need(say("a0", "claim", code=1), "a0 has ended")
        need(say("", "ls", code=2), "AGENT_ID")
        need(say("a1", "add", "x" * 200), "x" * 160)
        need(say("a1", "add", code=2), "add")
        with patched((units, "LOG_BYTES_MAX", 1)):
            need(say("a1", "add", "no room", code=2), "the queue is full")
            say("a1", "ls")
            say("harness", "end", "a1", "done")
        result.scenarios += 1


def full_bounds(result: Result) -> None:
    check_bounds(result, 2_000, 64 << 20, 96 << 20)


def run_cases() -> Result:
    result = Result(0)
    for case in (option_cases, full_bounds, saved_cases, wrap_cases, queue_cases):
        try:
            case(result)
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require(case.__name__, "the_world_ends", False, text)
    return result


def caught(name: str, seed: int) -> bool:
    change, invariant = PLANTS[name]
    with patched(change):
        result = run_seed(seed, PLANT_WORLDS[name])
    return any(violation.invariant == invariant for violation in result.violations)


def check_plants(saved: dict) -> Result:
    result = Result(0)
    for name, (_, invariant) in PLANTS.items():
        rows = [row for row in saved["seeds"] if row["found_with"] == name]
        good = all(row["invariant"] == invariant and caught(name, row["seed"]) for row in rows)
        result.require("plants", "a_planted_fault_is_caught", bool(rows) and good, name)
        if rows and good:
            seeds = ", ".join(str(row["seed"]) for row in rows)
            print(f"Planted fault caught: {name}. Seed {seeds}, invariant {invariant}.")
    for name in ALL_COVERS:
        rows = [row for row in saved["seeds"] if row["found_with"] == name]
        good = bool(rows) and all(run_seed(row["seed"], PLUGIN_WORLDS).faults[name] for row in rows)
        result.require("plants", COVER, good, name)
    return result


def plants() -> int:
    missed, known = 0, {row["found_with"] for row in read_regressions()["seeds"]}
    for name, (_, invariant) in PLANTS.items():
        seed = next((seed for seed in range(1, PLANT_SEEDS_MAX + 1) if caught(name, seed)), None)
        missed += seed is None
        print(f"{name}: {'NOT CAUGHT' if seed is None else f'caught with seed {seed}'}")
        if seed is not None and name not in known:
            add_regression({"seed": seed, "invariant": invariant, "found_with": name})
    for name in ALL_COVERS:
        seed = next(
            (seed for seed in range(201, 999) if run_seed(seed, PLUGIN_WORLDS).faults[name]), None
        )
        missed += seed is None
        print(f"{name}: seed {seed}")
        if seed is not None and name not in known:
            add_regression({"seed": seed, "invariant": COVER, "found_with": name})
    return int(bool(missed))


def report(results: list[Result]) -> int:
    violations = [violation for result in results for violation in result.violations]
    for violation in violations:
        print(f"Failure: {violation.format()}", file=sys.stderr)
    return len(violations)


def check() -> int:
    started, saved, digests, faults = time.monotonic(), read_regressions(), {}, Counter()
    seeds = list(dict.fromkeys((*(row["seed"] for row in saved["seeds"]), *FIXED_SEEDS)))
    results = []
    for seed in [*seeds, *seeds[:5]]:
        result = run_seed(seed)
        same = digests.setdefault(seed, digest(result)) == digest(result)
        result.require("runner", "a_seed_repeats_exactly", same)
        faults.update(result.faults)
        results.append(result)
    missing = sorted(
        {
            *FAULTS,
            *ALL_COVERS,
            *ND_COVERS,
            *NUDGE_COVERS.values(),
            *SAVED_COVERS,
            "contested claims",
            "nudges",
        }
        - set(+faults)
    )
    results[-1].require("runner", "each_fault_is_injected", not missing, missing)
    results += [run_cases(), check_plants(saved)]
    contests = faults.pop("contested claims", 0)
    kinds = [faults.pop(name, 0) for name in NUDGE_COVERS.values()]
    starts = [faults.pop(name, 0) for name in SAVED_COVERS]
    relays = sum(faults.pop(name, 0) for name in ALL_COVERS)
    count = report(results)
    print(
        f"Seeds run: {len(seeds)} (+5 replays). Scenarios: {sum(r.scenarios for r in results)}."
        f" Faults injected: {faults.total()}. Contested claims: {contests}. Runs with both options: {relays}."
        f" Told nudges with 1 and 5, demand and claim with 1, 3, 4 and 5: {kinds}."
        f" Saved starts of each kind, then complete, then a stall, and of each fault: {starts}."
        f" Invariants checked: {sum(r.checks for r in results)}. Unexpected violations: {count}."
        f" Time: {time.monotonic() - started:.2f} s."
    )
    return int(bool(count))


def hunt(seconds: int, start: int) -> int:
    started, chooser, explored = time.monotonic(), random.Random(start), 0
    while explored < HUNT_SEEDS_MAX and time.monotonic() - started < seconds:
        explored += 1
        result = run_seed(chooser.getrandbits(64))
        if result.violations:
            first = result.violations[0]
            add_regression(
                {"seed": result.seed, "invariant": first.invariant, "found_with": "hunt"}
            )
            print(f"Failure: {first.format()}. The seed is recorded.", file=sys.stderr)
            return 1
    print(f"Seeds explored: {explored}. No violation. Start seed: {start}.")
    return 0


def replay(seed: int) -> int:
    result = run_seed(seed)
    count = report([result])
    print(f"Seed: {seed}. Checks: {result.checks}. Violations: {count}. Digest: {digest(result)}.")
    return int(bool(count))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.sim")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("check", help="replay the fixed and the recorded seeds (the default)")
    commands.add_parser("plants", help="find and record a seed for each planted fault")
    search = commands.add_parser("hunt", help="search new seeds and record a failing one")
    search.add_argument("--seconds", type=int, required=True)
    search.add_argument("--start", type=int, default=1)
    again = commands.add_parser("replay", help="run 1 seed")
    again.add_argument("seed", type=int)
    options = parser.parse_args(argv)
    if options.command == "hunt":
        return hunt(options.seconds, options.start)
    if options.command == "replay":
        return replay(options.seed)
    return plants() if options.command == "plants" else check()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

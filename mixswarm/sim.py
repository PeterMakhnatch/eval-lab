import argparse
import asyncio
import hashlib
import io
import json
import random
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from midgame._sim_fakes import Result, patched
from midgame.chat import QUOTA_STOP
from midgame.shell import SWEEP, wrap
from mixswarm import box, messages, units
from mixswarm._sim_fakes import FAULTS
from mixswarm._sim_world import COVERS, parity_world, relay_world, swarm_world
from mixswarm.harbor_agent import QuotaStop, Seat, SwarmAgent

REGRESSIONS = Path(__file__).with_name("sim_regressions.json")
FIXED_SEEDS = tuple(range(1, 201))
SEED_MAX = 2**64 - 1
REGRESSIONS_MAX = 256
HUNT_SEEDS_MAX = 100_000
PLANT_SEEDS_MAX = 200
COVER = "both_options_run_together"


def own_quota_only(self: SwarmAgent, seat: Seat) -> None:
    used = seat.chat.quota_used
    if used is not None and used >= QUOTA_STOP:
        raise QuotaStop(f"stopped at {used:.0%} of the weekly quota")


async def keep_claims(self: SwarmAgent, seat: Seat, environment: Any) -> None:
    return None


def sweep_everything(command: str, baseline: str, seats: int) -> str:
    return wrap(command, baseline)


def one_turn_more(self: SwarmAgent) -> range:
    return range(1, self.relay + 2)


async def all_turns_at_once(
    self: SwarmAgent, first: Seat, instruction: str, environment: Any
) -> None:
    seats = [first, *(self.make_seat(instruction, first.slot, turn) for turn in self.turns()[1:])]
    self.seats += seats[1:]
    await asyncio.gather(*(self.run_seat(seat, environment) for seat in seats))


async def no_sweep(environment: Any, agent: str) -> None:
    return None


def one_too_many(text: str, used: int, most: int) -> str:
    return f"{text}\n[command {used + 1} of {most}]"


def always_counted(self: SwarmAgent, seat: Seat, text: str) -> str:
    return messages.with_count(text, len(seat.record.calls), self.steps_max) if seat.steps else text


PLANTS: dict[str, tuple[tuple[Any, str, Any], str]] = {
    "the queue takes no lock": (
        (units, "lock", lambda handle: None),
        "one_winner_for_each_claim",
    ),
    "the claim limit is 3": ((units, "CLAIMS_MAX", 3), "the_claim_limit_holds"),
    "claims do not go back": ((SwarmAgent, "give_back", keep_claims), "ended_seats_hold_no_claim"),
    "a seat looks only at its own quota": (
        (SwarmAgent, "guard", own_quota_only),
        "no_call_after_the_stop",
    ),
    "a seat stops the processes of all seats": (
        (box, "seat_wrap", sweep_everything),
        "no_seat_stops_a_command_of_another",
    ),
    "a slot runs 1 chat too many": (
        (SwarmAgent, "turns", one_turn_more),
        "a_slot_runs_at_most_relay_chats",
    ),
    "the chats of a slot run at the same time": (
        (SwarmAgent, "run_slot", all_turns_at_once),
        "one_chat_of_a_slot_at_a_time",
    ),
    "a chat is not swept before the next one": (
        (box, "stop_seat", no_sweep),
        "a_turn_starts_after_the_handover",
    ),
    "a chat keeps its claims for the next one": (
        (SwarmAgent, "give_back", keep_claims),
        "a_turn_starts_after_the_handover",
    ),
    "the command count is 1 too high": (
        (messages, "with_count", one_too_many),
        "each_result_has_its_count",
    ),
    "the budget section is absent": (
        (messages, "BUDGET", ""),
        "the_first_message_has_the_budget",
    ),
    "the count is there without the option": (
        (SwarmAgent, "counted", always_counted),
        "no_new_text_without_the_options",
    ),
}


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


def run_seed(seed: int) -> Result:
    assert 0 <= seed <= SEED_MAX
    result = Result(seed)
    for world in (swarm_world, relay_world, parity_world):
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


def run_cases() -> Result:
    result = Result(0)
    for case in (option_cases, wrap_cases, queue_cases):
        try:
            case(result)
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require(case.__name__, "the_world_ends", False, text)
    return result


def caught(name: str, seed: int) -> bool:
    change, invariant = PLANTS[name]
    with patched(change):
        result = run_seed(seed)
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
    for name in COVERS.values():
        rows = [row for row in saved["seeds"] if row["found_with"] == name]
        good = bool(rows) and all(run_seed(row["seed"]).faults[name] for row in rows)
        result.require("plants", COVER, good, name)
    return result


def plants() -> int:
    missed = 0
    for name, (_, invariant) in PLANTS.items():
        seed = next((seed for seed in range(1, PLANT_SEEDS_MAX + 1) if caught(name, seed)), None)
        missed += seed is None
        print(f"{name}: {'NOT CAUGHT' if seed is None else f'caught with seed {seed}'}")
        if seed is not None:
            add_regression({"seed": seed, "invariant": invariant, "found_with": name})
    for name in COVERS.values():
        seed = next((seed for seed in range(201, 999) if run_seed(seed).faults[name]), None)
        missed += seed is None
        print(f"{name}: seed {seed}")
        if seed is not None:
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
    missing = sorted({*FAULTS, *COVERS.values(), "contested claims"} - set(+faults))
    results[-1].require("runner", "each_fault_is_injected", not missing, missing)
    results += [run_cases(), check_plants(saved)]
    contests = faults.pop("contested claims", 0)
    relays = sum(faults.pop(name, 0) for name in COVERS.values())
    count = report(results)
    print(
        f"Seeds run: {len(seeds)} (+5 replays). Scenarios: {sum(r.scenarios for r in results)}."
        f" Faults injected: {faults.total()}. Contested claims: {contests}. Runs with both options: {relays}."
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

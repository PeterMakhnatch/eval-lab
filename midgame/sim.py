import argparse
import hashlib
import json
import random
import sys
import time
from collections import Counter
from pathlib import Path

from midgame._sim_agent import agent_world
from midgame._sim_busy import busy_cases, busy_world
from midgame._sim_cases import report_cases
from midgame._sim_design import design_cases, design_world
from midgame._sim_disk import disk_cases, disk_world
from midgame._sim_driver import driver_case, driver_world
from midgame._sim_early import FALSE_FIND_MAX, measure_early
from midgame._sim_early_world import early_world
from midgame._sim_fakes import FAULTS, Result
from midgame._sim_first import first_cases, first_world
from midgame._sim_freeze import freeze_world
from midgame._sim_keep import keep_world, measure_draws
from midgame._sim_limits import limit_cases
from midgame._sim_pilot import PILOT_FAULTS, pilot_world
from midgame._sim_pilot_cases import pilot_cases
from midgame._sim_pilot_pool import POOL_FAULTS, pool_cases, pool_world
from midgame._sim_quota import quota_cases, quota_world
from midgame._sim_rules import check_pilot, rules_world
from midgame._sim_runner import long_runner_check, runner_cases
from midgame._sim_screen import SCREEN_FAULTS, SEEDS, long_check, screen_world
from midgame._sim_screen_agent import agent_cases, agents_world
from midgame._sim_screen_bugs import measure_screen
from midgame._sim_screen_count import count_cases, counts_world
from midgame._sim_screen_dry import dry_world
from midgame._sim_screen_files import files_world
from midgame._sim_screen_hours import hours_cases, hours_world
from midgame._sim_screen_ids import id_world
from midgame._sim_screen_images import image_world
from midgame._sim_screen_ledger import ledger_world
from midgame._sim_screen_sign import sign_world
from midgame._sim_settings import settings_cases
from midgame._sim_sizes import sizes_cases
from midgame._sim_spread import SPREAD_FAULTS, measure_spread, spread_world
from midgame._sim_spread_cases import spread_cases
from midgame._sim_stats import measure
from midgame._sim_stops import stops_cases, stops_world
from midgame._sim_supervise import JUDGE_FAULTS, supervise_world
from midgame._sim_table import table_cases, table_world
from midgame._sim_tags import tags_cases, tags_world
from midgame._sim_verdict import verdict_world
from midgame._sim_watch import watch_cases, watch_world

REGRESSIONS = Path(__file__).with_name("sim_regressions.json")
FIXED_SEEDS = (*range(1, 13), 1223, 20261223)
STATS_SEED = 1
CASE_SEED = 1
SEED_MAX = 2**64 - 1
REGRESSIONS_MAX = 256
HUNT_SEEDS_MAX = 100_000
FALSE_ALARM_MAX = 0.05
COVERAGE_WANTED = 0.90
WORLDS = (
    agent_world,
    supervise_world,
    freeze_world,
    keep_world,
    verdict_world,
    screen_world,
    ledger_world,
    files_world,
    image_world,
    id_world,
    sign_world,
    dry_world,
    early_world,
    quota_world,
    busy_world,
    table_world,
    counts_world,
    agents_world,
    hours_world,
    design_world,
    first_world,
    disk_world,
    tags_world,
    watch_world,
    stops_world,
    spread_world,
    pilot_world,
    pool_world,
)
SLOW_WORLDS = (rules_world, driver_world)
SLOW_SEEDS = 3


def read_regressions() -> dict:
    saved = json.loads(REGRESSIONS.read_text(encoding="utf-8"))
    assert set(saved) == {"seeds", "statistics", "draws", "early", "screen", "spread"}
    assert len(saved["seeds"]) <= REGRESSIONS_MAX
    for row in saved["seeds"]:
        assert set(row) == {"seed", "invariant", "found_with"}
        assert type(row["seed"]) is int and 0 <= row["seed"] <= SEED_MAX
        assert row["invariant"] and row["found_with"]
    return saved


def run_seed(seed: int, slow: bool = True) -> Result:
    assert 0 <= seed <= SEED_MAX
    result = Result(seed)
    for world in (*WORLDS, *SLOW_WORLDS) if slow else WORLDS:
        try:
            world(result)
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require(world.__name__, "the_world_ends", False, text)
    return result


def digest(result: Result) -> str:
    text = json.dumps([result.events, result.scenarios, result.checks], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def run_statistics(recorded: dict) -> Result:
    result = Result(STATS_SEED)
    table = measure(STATS_SEED, result)
    good = table == recorded
    result.require("statistics", "measured_rates_are_the_recorded_rates", good, json.dumps(table))
    for shape, row in table.items():
        alarm, cover = row["false_alarms"] / row["worlds"], row["covered"] / row["worlds"]
        print(
            f"Shape {shape} (tasks x points x runs): false alarms {alarm:.1%} (limit {FALSE_ALARM_MAX:.0%});"
            f" 90% interval covers the planted gain in {cover:.1%} of {row['worlds']} worlds;"
            f" with equal odds the gain over the best fixed move of batch A is"
            f" {row['null_over_fixed_from_a']:+.3f}, of batch B {row['null_over_best_fixed']:+.3f}."
        )
        margin = 3 * (COVERAGE_WANTED * (1 - COVERAGE_WANTED) / row["worlds"]) ** 0.5
        if cover < COVERAGE_WANTED - margin:
            print(f"Finding: the 90% interval is too narrow for shape {shape}.")
        if alarm > FALSE_ALARM_MAX:
            print(f"Finding: the gain condition fires too often for shape {shape}.")
    return result


def run_draws(recorded: dict) -> Result:
    result = Result(STATS_SEED)
    try:
        table = measure_draws(STATS_SEED, result)
    except Exception as error:
        result.require("draws", "the_world_ends", False, f"{type(error).__name__}: {error}")
        return result
    text = json.dumps(table)
    result.require("draws", "measured_rates_are_the_recorded_rates", table == recorded, text)
    print(f"One kept snapshot: {table['commits_12_steps']} commits for a run of 12 steps.")
    return result


def run_screen(recorded: dict) -> Result:
    result = Result(CASE_SEED)
    try:
        table = measure_screen(CASE_SEED, result)
    except Exception as error:
        result.require("screen", "the_world_ends", False, f"{type(error).__name__}: {error}")
        return result
    good, text = table == recorded, json.dumps(table)
    result.require("screen", "a_list_without_a_map_is_as_before", good, text)
    return result


def run_early(recorded: dict) -> Result:
    result = Result(STATS_SEED)
    try:
        table = measure_early(STATS_SEED, result)
    except Exception as error:
        result.require("early", "the_world_ends", False, f"{type(error).__name__}: {error}")
        return result
    text = json.dumps(table)
    result.require("early", "measured_rates_are_the_recorded_rates", table == recorded, text)
    print(
        f"Early signs: p at or below the level in {table['null']['low_p']:.1%} with no effect,"
        f" {table['confound']['low_p']:.1%} with a confound, {table['length']['low_p']:.1%} when only"
        f" the length counts, {table['stops']['low_p']:.1%} when passing runs stop early"
        f" (limit {FALSE_FIND_MAX:.0%}); a strong planted command is found in"
        f" {table['strong']['exact']:.1%}, too early in {table['strong']['earlier']:.1%}"
        f" (before the bound check: {table['strong']['low_p_earlier']:.1%})."
    )
    return result


def run_spread(recorded: dict) -> Result:
    result = Result(STATS_SEED)
    try:
        table = measure_spread(STATS_SEED, result)
    except Exception as error:
        result.require("spread", "the_world_ends", False, f"{type(error).__name__}: {error}")
        return result
    good, text = table == recorded, json.dumps(table)
    result.require("spread", "measured_rates_are_the_recorded_rates", good, text)
    rates = [f"{name} points: {row['stops'] / row['tests']:.1%}" for name, row in table.items()]
    print(f"Spread pilot, base rates and true spread, rate of 'do not buy': {'; '.join(rates)}.")
    return result


def run_case() -> Result:
    result = Result(CASE_SEED)
    for case in (
        report_cases,
        driver_case,
        runner_cases,
        limit_cases,
        sizes_cases,
        quota_cases,
        busy_cases,
        table_cases,
        count_cases,
        agent_cases,
        hours_cases,
        design_cases,
        first_cases,
        disk_cases,
        watch_cases,
        tags_cases,
        settings_cases,
        stops_cases,
        spread_cases,
        pilot_cases,
        pool_cases,
    ):
        try:
            case(result)
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require(case.__name__, "the_world_ends", False, text)
    return result


def run_pilot(states: Path | None) -> Result:
    result = Result(0)
    try:
        check_pilot(result, states)
    except (OSError, ValueError, KeyError) as error:
        result.require("pilot", "the_pilot_loads", False, f"{type(error).__name__}: {error}")
    return result


def pilot(states: Path) -> int:
    result = run_pilot(states)
    for violation in result.violations:
        print(f"Failure: {violation.format()}", file=sys.stderr)
    print(f"Pilot: invariants checked: {result.checks}. Violations: {len(result.violations)}.")
    return int(bool(result.violations))


def check() -> int:
    started, saved, digests, faults = time.monotonic(), read_regressions(), {}, Counter()
    seeds = list(dict.fromkeys((*(row["seed"] for row in saved["seeds"]), *FIXED_SEEDS)))
    slow = {seed for seed in seeds if seed in FIXED_SEEDS[:SLOW_SEEDS]}
    results = []
    for seed in [*seeds, seeds[0]]:
        result = run_seed(seed, seed in slow)
        if seed in digests:
            same = digests[seed] == digest(result)
            result.require("runner", "a_seed_repeats_exactly", same)
        digests[seed] = digest(result)
        faults.update(result.faults)
        results.append(result)
    missing = sorted(
        {*FAULTS, *JUDGE_FAULTS, *SCREEN_FAULTS, *SPREAD_FAULTS, *PILOT_FAULTS, *POOL_FAULTS}
        - set(+faults)
    )
    results[-1].require("runner", "each_fault_is_injected", not missing, missing)
    results.append(run_pilot(None))
    results.append(run_case())
    results.append(run_draws(saved["draws"]))
    results.append(run_screen(saved["screen"]))
    results.append(run_early(saved["early"]))
    results.append(run_spread(saved["spread"]))
    results.append(run_statistics(saved["statistics"]))
    violations = [violation for result in results for violation in result.violations]
    for violation in violations:
        print(f"Failure: {violation.format()}", file=sys.stderr)
    print(
        f"Seeds run: {len(seeds)} (+1 replay). Scenarios: {sum(r.scenarios for r in results)}."
        f" Faults injected: {faults.total()}. Invariants checked: {sum(r.checks for r in results)}."
        f" Unexpected violations: {len(violations)}. Time: {time.monotonic() - started:.2f} s."
    )
    return int(bool(violations))


def hunt(seconds: int, start: int) -> int:
    started, chooser, explored = time.monotonic(), random.Random(start), 0
    while explored < HUNT_SEEDS_MAX:
        explored += 1
        result = run_seed(chooser.getrandbits(64))
        if result.violations:
            saved, first = read_regressions(), result.violations[0]
            row = {"seed": result.seed, "invariant": first.invariant, "found_with": "hunt"}
            saved["seeds"].append(row)
            REGRESSIONS.write_text(json.dumps(saved, indent=1) + "\n", encoding="utf-8")
            print(f"Failure: {first.format()}. The seed is recorded.", file=sys.stderr)
            return 1
        if time.monotonic() - started >= seconds:
            break
    print(f"Seeds explored: {explored}. No violation. Start seed: {start}.")
    return 0


def replay(seed: int) -> int:
    result = run_seed(seed)
    for violation in result.violations:
        print(f"Failure: {violation.format()}", file=sys.stderr)
    print(
        f"Seed: {seed}. Scenarios: {result.scenarios}. Invariants checked: {result.checks}."
        f" Violations: {len(result.violations)}. Digest: {digest(result)}."
    )
    return int(bool(result.violations))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.sim")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("check", help="replay the fixed and the recorded seeds (the default)")
    search = commands.add_parser("hunt", help="search new seeds and record a failing one")
    search.add_argument("--seconds", type=int, required=True)
    search.add_argument("--start-seed", type=int, default=0)
    commands.add_parser("replay", help="replay 1 seed").add_argument("seed", type=int)
    again = commands.add_parser("pilot", help="run the rules again on the 12 pilot states")
    again.add_argument("states", type=Path)
    screen = commands.add_parser("screen", help=f"the long screen check, {len(SEEDS)} seeds")
    screen.add_argument("--rounds", type=int, default=60, help="rounds for each seed")
    chain = commands.add_parser("runner", help="the long runner check: a kill at each place")
    chain.add_argument("--rounds", type=int, default=300, help="random tests")
    args = parser.parse_args(argv)
    if args.command in ("screen", "runner"):
        if not 1 <= args.rounds <= 1000:
            parser.error("use --rounds from 1 to 1000")
        return (long_check if args.command == "screen" else long_runner_check)(args.rounds)
    if args.command == "pilot":
        return pilot(args.states)
    if args.command == "hunt":
        if not (1 <= args.seconds <= 86_400 and 0 <= args.start_seed <= SEED_MAX):
            parser.error("use --seconds from 1 to 86400 and an unsigned 64-bit seed")
        return hunt(args.seconds, args.start_seed)
    if args.command == "replay":
        if not 0 <= args.seed <= SEED_MAX:
            parser.error("use an unsigned 64-bit seed")
        return replay(args.seed)
    return check()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

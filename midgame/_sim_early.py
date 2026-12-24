import itertools
import math
import random
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import partial
from typing import Any

from midgame import early
from midgame import early_stats as stats
from midgame._sim_early_world import (
    DRAWS,
    MARK,
    PLAIN,
    SMALL_MAX,
    STRATA,
    check_world,
    naive_splits,
    plan_runs,
)
from midgame._sim_fakes import Result, patched
from midgame.early import Row
from midgame.early_stats import Null, Run, Strength, Table

STAT_DRAWS = 199
STAT_RUNS = 48
STAT_COMMANDS = 4
BUG_WORLDS = 100
DECISION_RUNS = 48
DECISION_COMMANDS = 3
DECISION_DRAWS = 400
P_ERROR_MAX = 0.10
TIE_STRATA = ((101, 41, 62, 25), (103, 40, 56, 22), (107, 43, 45, 18))
SEEDS_TRIED = 20
SEED_CASE_SHARE = 4440 / 77_520
KNOWN_PLACEMENTS, KNOWN_TAIL, KNOWN_EXTREMES = 495, 30, 99
TRUE_P = "the_p_values_are_true"
FALSE_FIND_MAX = 0.10
FOUND_MIN = 0.85
WORLDS = {"null": 600, "confound": 300, "length": 300, "stops": 300, "weak": 200, "strong": 200}


def find_in(runs: list[Run], seed: str) -> list[int | None]:
    table, most = stats.build_table(runs, STAT_COMMANDS), min(stats.PLACEMENTS_MAX, SMALL_MAX)
    with patched((stats, "PLACEMENTS_MAX", most)):
        choices = stats.choices_of(table, stats.null_of(table, STAT_DRAWS, random.Random(seed)))
    low = [c.index for c in choices if c.p_search and c.p_search <= stats.LEVEL]
    nested = [c.index for c in choices if c.p_to_index and c.p_to_index <= stats.LEVEL]
    return [stats.first_find(choices), min(low, default=None), min(nested, default=None)]


def shares(seed: int, kind: str, worlds: int) -> dict[str, float]:
    counts = dict.fromkeys(
        ("found", "low_p", "low_p_to_index", "earlier", "low_p_earlier", "exact"), 0
    )
    for world in range(worlds):
        name = f"midgame-early/{seed}/{kind}/{world}"
        runs, planted = plan_runs(random.Random(name), kind, STAT_RUNS, STAT_COMMANDS)
        whole, low, nested = find_in(runs, f"{name}/draws")
        counts["found"] += whole is not None
        counts["low_p"] += low is not None
        counts["low_p_to_index"] += nested is not None
        counts["earlier"] += whole is not None and whole < planted
        counts["low_p_earlier"] += low is not None and low < planted
        counts["exact"] += whole == planted
    return {name: round(count / worlds, 4) for name, count in counts.items()}


def ignores_strata(run: Run, commands_max: int) -> tuple[str, int]:
    return "all", min(len(run.commands), commands_max)


def ignores_reach(run: Run, commands_max: int) -> tuple[str, int]:
    return stats.stratum_of(run), 0


def p_to_the_index(strength: Strength, index: int, null: Null) -> tuple[float, float, float | None]:
    return P_VALUES(strength, index, replace(null, maxima=null.maxima[:index]))


def drops_the_data(reached: int, null: Null) -> float:
    return max(1, reached) / null.count


def hides_the_choice(row: Row) -> str:
    return LEFT_OUT_LINE(row).split(" All runs")[0]


def reads_ahead(run: Run, index: int) -> dict[str, frozenset[str]]:
    each = [stats.signs_of(command) for command in run.commands[: index + 1]]
    return {stats.HERE: each[-1], stats.SO_FAR: frozenset().union(*each)}


def uses_the_left_out(table: Table, index: int) -> int:
    split = stats.strongest(stats.scale_of(table, index, 0), table.rewards).split
    reach = table.reach[index - 1]
    sides = [reach] if split is None else [split.mask, reach & ~split.mask]
    passed = [(side & table.rewards).bit_count() for side in sides]
    pairs = zip(passed, sides, strict=True)
    return sum(max(count, side.bit_count() - count) for count, side in pairs)


def takes_near_for_equal(one: Strength, other: Strength) -> bool:
    return math.sqrt(one.value) > math.sqrt(other.value) + 1e-6


def tests_1_split(table: Table, placements: Iterable[int]) -> list[list[Strength]]:
    return MAXIMA_OF(replace(table, splits=tuple(few[:1] for few in table.splits)), placements)


MAXIMA_OF, P_VALUES, LEFT_OUT_LINE = stats.maxima_of, stats.p_values, early.left_out_line


def check_calibration(result: Result) -> dict[str, float]:
    marked, table = (0, 1, 2, 3, 6, 10), {}
    others = [n for n in range(12) if n not in marked]
    drawn_p = (1 + KNOWN_EXTREMES) / (1 + early.DRAWS_DEFAULT)
    for name, most, wanted in (
        ("exact", stats.PLACEMENTS_MAX, KNOWN_TAIL / KNOWN_PLACEMENTS),
        ("drawn", 0, drawn_p),
    ):
        finds, extremes = 0, []
        for size in range(5):
            passing = {*marked[:size], *others[: 4 - size]}
            runs = [
                Run(f"r{n:02}", "task", "original", False, n in passing, (word,))
                for n, word in enumerate("ls" if n in marked else "pwd" for n in range(12))
            ]
            with patched((stats, "PLACEMENTS_MAX", most)):
                report = early.analyse("task", runs, 1, early.DRAWS_DEFAULT, 1)
            finds += (report.first_index is not None) * math.comb(6, size) * math.comb(6, 4 - size)
            extremes += [report.rows[0].p_search] if size in (0, 4) else []
            named = "is not a find" in "\n".join(early.show(report))
            good = named == (name == "drawn" and size in (0, 4))
            result.require("early.known", "a_p_over_its_bound_is_named", good, size)
        good = all(math.isclose(p or 0.0, wanted) for p in extremes)
        result.require("early.known", "the_known_p_is_printed", good, (name, extremes))
        result.require("early.known", "the_495_placements_give_no_find", finds == 0, (name, finds))
        table[name] = round(finds / KNOWN_PLACEMENTS, 4)
    return table


def tie_runs() -> list[Run]:
    runs = []
    for size, passes, marks, both in TIE_STRATA:
        for number in range(size):
            passed = number < passes
            marked = number < both or passes <= number < passes + marks - both
            words = (MARK if marked else "zip", "make test")[: 1 if passed else 2]
            name = f"run{size}-{number:03}"
            runs.append(Run(name, "task", f"image{size}", False, passed, words))
    for number in range(6):
        word = MARK if number < 3 else "zip"
        runs.append(Run(f"small{number}", "task", "small", False, number >= 3, (word,)))
    return runs


def check_ties(result: Result) -> None:
    runs = tie_runs()
    table = stats.build_table(runs, 2)
    tops = sorted(stats.maxima_of(table, stats.every_placement(table))[-1], reverse=True)[:2]
    gap = math.sqrt(tops[0].value) - math.sqrt(tops[1].value)
    good = stats.placements_of(table) == 20 and 0 < gap < 1e-6
    result.require("early.ties", "2_placements_are_near_but_not_equal", good, (gap, tops))
    report = early.analyse("task", runs, 2, DRAWS, 1)
    row = report.rows[0]
    good = row.p_search == row.p_to_index == 1 / 20 and report.first_index == 1
    result.require("early.ties", "a_weaker_placement_is_not_a_tie", good, row)
    one, other = Strength(1 / 3, 10**20, 3 * 10**20), Strength(1 / 3, 10**20 + 1, 3 * 10**20)
    good = one.value == other.up / other.down and stats.above(other, one)
    good = good and not stats.above(one, other) and not stats.above(one, Strength(1 / 3, 1, 3))
    result.require("early.ties", "equal_floats_are_compared_as_whole_numbers", good)


def seed_finds(seeds: Iterable[int]) -> list[int]:
    marked, finds = {0, 1, 2, 5, 7, 11, 12, 14, 18, 19}, []
    others = [n for n in range(20) if n not in marked]
    for seed in seeds:
        found = 0
        for size in (1, 6):
            passing = {*sorted(marked)[:size], *others[: 7 - size]}
            words = ["ls" if n in marked else "pwd" for n in range(20)]
            runs = [
                Run(f"r{n:02}", "task", "original", False, n in passing, (word,))
                for n, word in enumerate(words)
            ]
            report = early.analyse("task", runs, 1, early.DRAWS_DEFAULT, seed)
            found += report.first_index is not None
        finds.append(found)
    return finds


def check_seeds(result: Result) -> float:
    finds = seed_finds(range(SEEDS_TRIED))
    share = SEED_CASE_SHARE * sum(finds) / (2 * SEEDS_TRIED)
    result.require("early.seeds", "the_level_holds_on_average", share <= stats.LEVEL / 2, finds)
    result.require("early.seeds", "1_fixed_seed_can_pass_the_level", finds[1] == 2, finds)
    return round(share, 4)


def stopped_finds(seed: int) -> float:
    finds, placements = 0, list(itertools.combinations(range(40, 48), 2))
    commands = [("make test", MARK)[: 1 + (n >= 40)] for n in range(44)]
    commands += [("make test", "make test")] * 4
    for failed in placements:
        runs = [
            Run(f"run{n:03}", "task", "original", False, n not in failed, words)
            for n, words in enumerate(commands)
        ]
        finds += early.analyse("task", runs, 2, STAT_DRAWS, seed).first_index is not None
    return round(finds / len(placements), 4)


def decision_runs() -> list[Run]:
    rng = random.Random("midgame-early/decision")
    runs = []
    for number in range(DECISION_RUNS):
        marked, passed = number % 2 == 0, number % 24 < 12
        passed = passed != (rng.random() < 0.5) if number % 3 else marked
        later = tuple(rng.choice(PLAIN) for _ in range(DECISION_COMMANDS - 1))
        commands = (MARK if marked else "ls", *later)
        runs.append(Run(f"run{number:03}", "task", "original", False, passed, commands))
    return runs


def naive_p_values(runs: list[Run], rng: random.Random) -> list[tuple[float, float]]:
    indexes = range(1, DECISION_COMMANDS + 1)
    best = [max(abs(z) for z in naive_splits(runs, index).values()) for index in indexes]
    counts = [[0, 0] for _ in indexes]
    for _ in range(DECISION_DRAWS):
        rewards = [run.passed for run in runs]
        rng.shuffle(rewards)
        mixed = [replace(run, passed=passed) for run, passed in zip(runs, rewards, strict=True)]
        tops = [max(abs(z) for z in naive_splits(mixed, index).values()) for index in indexes]
        for place, top in enumerate(best):
            counts[place][0] += max(tops[: place + 1]) >= top - 1e-6
            counts[place][1] += max(tops) >= top - 1e-6
    return [(a / DECISION_DRAWS, b / DECISION_DRAWS) for a, b in counts]


def check_decision(result: Result, wanted: list[tuple[float, float]]) -> None:
    gap = wanted[0][1] - wanted[0][0]
    result.require("early.decision", "the_2_p_values_are_far_apart", gap > 0.15, wanted)
    report = early.analyse("task", decision_runs(), DECISION_COMMANDS, STAT_DRAWS * 10, 1)
    for row, pair in zip(report.rows, wanted, strict=True):
        found = (row.p_to_index, row.p_search)
        good = all(abs((a or 0.0) - b) <= P_ERROR_MAX for a, b in zip(found, pair, strict=True))
        result.require("early.decision", TRUE_P, good, (row.index, found, pair))
    first = min((n for n, pair in enumerate(wanted, 1) if pair[1] <= stats.LEVEL), default=None)
    result.require("early.decision", "the_whole_search_counts", report.first_index == first, first)


def check_reports(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("early.report", invariant, good, detail)

    plan = ((0, True, 19, 20), (0, False, 48, 80), (1, True, 8, 80), (1, False, 0, 20))
    runs = []
    for place, marked, passed, size in plan:
        for number in range(size):
            name = f"run{place}{marked}{number:03}"
            command = (MARK if marked else "zip",)
            image, record = STRATA[place]
            runs.append(Run(name, "task", image, record, number < passed, command))
    report = early.analyse("task", runs, 1, STAT_DRAWS, 1)
    row, text = report.rows[0], "\n".join(early.show(report))
    good = report.first_index == 1 and row.goes_with == "pass" and row.pooled == "opposite"
    require("the_direction_is_that_of_the_strata", good, row)
    require("opposite_pooled_rates_are_named", "point the other way" in text, text)
    require("the_chosen_index_is_disclosed", "together chose this command index" in text, text)
    even = [
        Run(f"run{n:03}", "task", "original", False, n % 2 == 0, (MARK if n % 4 < 2 else "ls",))
        for n in range(16)
    ]
    plain = [replace(run, commands=("ls",)) for run in even]
    apart = [replace(run, record=run.commands[0] == MARK) for run in even]
    groups = (even, plain, apart)
    states = [early.analyse("task", group, 1, DRAWS, 1).rows[0].state for group in groups]
    wanted = ["splits tested, zero association", "no split to test"]
    wanted.append("no comparison inside the strata")
    require("each_state_has_its_name", states == wanted, states)
    large = [replace(run, name=f"{run.name}-{n}") for run in even for n in range(3)]
    texts = [early.analyse("task", group, 1, DRAWS, 1).sentence for group in (even, large)]
    good = "Limit: with only 16 graded runs" in texts[0] and "Limit" not in texts[1]
    require("a_small_sample_has_a_limit_line", good, texts)


def check_bugs(seed: int, result: Result, pairs: list[tuple[float, float]]) -> dict[str, float]:
    def world(scratch: Result) -> None:
        with patched((stats, "PLACEMENTS_MAX", SMALL_MAX)):
            check_world(scratch, random.Random(f"midgame-early-bug/{seed}"), "null")

    known = "the_495_placements_give_no_find"
    bugs: tuple[tuple[Any, str, Callable, Callable[[Result], object], str], ...] = (
        (stats, "cell_of", ignores_strata, world, "a_shuffle_keeps_the_passes_of_each_stratum"),
        (stats, "cell_of", ignores_reach, world, "a_shuffle_keeps_the_passes_of_each_reach_class"),
        (stats, "signs_at", reads_ahead, world, "a_later_command_changes_nothing"),
        (early, "left_out_right", uses_the_left_out, world, "the_left_out_run_is_never_used"),
        (stats, "p_values", p_to_the_index, partial(check_decision, wanted=pairs), TRUE_P),
        (early, "left_out_line", hides_the_choice, check_reports, "the_chosen_index_is_disclosed"),
        (stats, "p_value", drops_the_data, check_calibration, "the_known_p_is_printed"),
        (stats, "upper_bound", lambda reached, draws: reached / draws, check_calibration, known),
        (stats, "above", takes_near_for_equal, check_ties, "a_weaker_placement_is_not_a_tie"),
        (stats, "has_comparison", lambda *_: True, check_reports, "each_state_has_its_name"),
    )
    for module, name, bug, check, invariant in bugs:
        scratch = Result(seed)
        with patched((module, name, bug)):
            check(scratch)
        caught = {violation.invariant for violation in scratch.violations}
        result.require("early.bugs", "a_planted_bug_is_caught", invariant in caught, invariant)
    table = {}
    for name, bug, kind in (
        ("maxima_of", tests_1_split, "null"),
        ("stratum_of", lambda run: "all", "confound"),
        ("cell_of", ignores_reach, "stops"),
    ):
        with patched((stats, name, bug), (stats, "PLACEMENTS_MAX", 0)):
            share = shares(seed, kind, BUG_WORLDS)["low_p"]
        result.require("early.bugs", "a_planted_bug_is_caught", share > FALSE_FIND_MAX, share)
        table[f"{name}_{kind}"] = share
    with patched((stats, "cell_of", ignores_reach)):
        share = stopped_finds(seed)
    result.require("early.bugs", "a_planted_bug_is_caught", share > FALSE_FIND_MAX, share)
    table["cell_of_48_runs"] = share
    return table


def measure_early(seed: int, result: Result) -> dict[str, dict[str, float]]:
    table = {}
    for kind, worlds in WORLDS.items():
        table[kind] = shares(seed, kind, worlds)
        result.scenarios += worlds
        key, invariant = "low_p", "false_finds_are_rare"
        if kind in ("weak", "strong"):
            key, invariant = "low_p_earlier", "no_find_before_the_planted_command"
        share = table[kind][key]
        result.require(f"early.{kind}", invariant, share <= FALSE_FIND_MAX, share)
    share = table["strong"]["exact"]
    result.require("early.strong", "the_planted_command_is_found", share >= FOUND_MIN, share)
    share = stopped_finds(seed)
    result.require("early.stopped", "early_stops_make_no_find", share == 0, share)
    pairs = naive_p_values(decision_runs(), random.Random(f"midgame-early/{seed}/decision"))
    check_decision(result, pairs)
    check_reports(result)
    table["stopped_48_runs"] = {"found": share}
    table["known_495_placements"] = check_calibration(result)
    check_ties(result)
    table["seeds_20_runs"] = {"found": check_seeds(result)}
    table["bugs"] = check_bugs(seed, result, pairs)
    return table

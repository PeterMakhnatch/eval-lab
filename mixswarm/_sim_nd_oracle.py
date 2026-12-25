import functools
from collections.abc import Callable, Iterable
from fractions import Fraction
from typing import Any

from mixswarm._sim_nd_jobs import LIST_PRICES, MODEL_NAMES, OTHER_LETTER, Job, Moment
from mixswarm._sim_nd_truth import Arm, UnitTruth

ARMS = ("keep", "keep2", "keeptold", "toldfirst", "fresh", "freshtold", "swap")
SAME_CHAT = ("keep", "keep2", "keeptold", "toldfirst")
PAIRS = (
    ("fresh", "keep"),
    ("swap", "keep"),
    ("swap", "fresh"),
    ("fresh", "keep2"),
    ("swap", "keep2"),
    ("keeptold", "keep"),
    ("keeptold", "fresh"),
    ("freshtold", "fresh"),
    ("freshtold", "keeptold"),
)
FLIPS_MAX = 16
CENT = Fraction(1, 10_000)

Require = Callable[[str, bool, object], None]
Units = list[UnitTruth]


@functools.cache
def slow_sign_p(more: int, less: int) -> Fraction | None:
    flips = more + less
    assert flips <= FLIPS_MAX
    if not flips:
        return None
    far = abs(2 * more - flips)
    hits = sum(abs(2 * coins.bit_count() - flips) >= far for coins in range(2**flips))
    return Fraction(hits, 2**flips)


@functools.cache
def slow_wins_needed(flips: int) -> int | None:
    for wins in range(flips + 1):
        chance = slow_sign_p(wins, flips - wins)
        if 2 * wins > flips and chance is not None and chance < Fraction(1, 20):
            return wins
    return None


def near(shown: Any, exact: Fraction | None, parts: int = 1) -> bool:
    if exact is None or shown is None:
        return shown is None and exact is None
    return abs(Fraction(shown) - exact) <= CENT * (parts + 1) / 2 + Fraction(1, 10**8)


def same_p(shown: float | None, more: int, less: int) -> bool:
    exact = slow_sign_p(more, less)
    if shown is None or exact is None:
        return shown is None and exact is None
    return shown > 0 and abs(Fraction(shown) - exact) <= exact / 10**12


def start_bugs(unit: UnitTruth) -> frozenset[int]:
    assert unit.first is not None
    return unit.first.bugs


def first_usd(unit: UnitTruth) -> Fraction:
    assert unit.first is not None
    return unit.first.use.usd(unit.letter)


def gain(unit: UnitTruth, arm: str) -> int:
    return len(unit.arms[arm].bugs - start_bugs(unit))


def loss(unit: UnitTruth, arm: str) -> int:
    return len(start_bugs(unit) - unit.arms[arm].bugs)


def net(unit: UnitTruth, arm: str) -> int:
    return len(unit.arms[arm].bugs) - len(start_bugs(unit))


def total_usd(arms: Iterable[Arm]) -> Fraction:
    return sum((arm.usd for arm in arms), Fraction(0))


def cold_part(letter: str, start: Moment, end: Moment) -> tuple[Fraction, Fraction] | None:
    after = end.calls[start.call :]
    if not start.nudged or not after:
        return None
    contexts = [call.plain + call.cached for call in after]
    new_before = sum(call.plain + call.written for call in start.calls)
    plain, cached, _ = LIST_PRICES[letter]
    gap = Fraction(plain - cached) / 1_000_000
    return min(Fraction(sum(contexts), len(contexts)), Fraction(new_before)) * gap, (
        after[0].cached * gap
    )


def cold_usd(unit: UnitTruth, arm: str) -> Fraction | None:
    base = unit.jobs["base"]
    second = base.said[1] if len(base.said) > 1 else base.end
    part = cold_part(unit.letter, base.said[0], second)
    return None if part is None else unit.arms[arm].usd + part[0]


def check_cold(
    require: Require, warm: Fraction, part: tuple[Fraction, Fraction] | None, shown: Any
) -> None:
    good = near(shown, None if part is None else warm + part[0])
    require("the_cold_price_is_true", good, shown)
    if part is not None and shown is not None:
        good = Fraction(shown) + CENT >= warm + part[1]
        require("the_cold_price_is_never_too_low", good, (shown, float(warm + part[1])))


def check_unit(require: Require, unit: UnitTruth, row: dict) -> None:
    require("each_unit_has_its_true_state", row["state"] == unit.fate, (unit.kind, row["state"]))
    first = row["first_complete"]
    require("a_lost_first_complete_is_absent", (first is None) == (unit.first is None), first)
    require("each_arm_is_there_or_absent", set(row["branches"]) == set(unit.arms), unit.kind)
    if first is None or unit.first is None:
        return
    require("the_first_complete_is_true", first["repaired"] == sorted(unit.first.bugs), first)
    good = near(first["usd"], first_usd(unit)) and first["commands_run"] == unit.first.commands
    require("the_first_complete_has_its_price", good, first)
    for name, arm in unit.arms.items():
        shown = row["branches"].get(name)
        if shown is not None:
            check_arm(require, unit, name, arm, shown)


def check_arm(require: Require, unit: UnitTruth, name: str, arm: Arm, shown: dict) -> None:
    start = start_bugs(unit)
    good = shown["gained"] == sorted(arm.bugs - start) and shown["lost"] == sorted(start - arm.bugs)
    require("gained_and_lost_are_from_the_first_complete", good, (unit.name, name, shown))
    detail = (unit.name, name, float(arm.usd), shown["extra_usd"])
    require("usd_uses_the_list_prices", near(shown["extra_usd"], arm.usd), detail)
    good = shown["extra_commands"] == arm.commands and shown["model"] == MODEL_NAMES[arm.letter]
    good = good and abs(shown["extra_seconds"] - arm.seconds) <= 0.5
    require("commands_and_seconds_are_true", good, (unit.name, name))
    if name in SAME_CHAT:
        base = unit.jobs["base"]
        second = base.said[1] if len(base.said) > 1 else base.end
        check_cold(
            require, arm.usd, cold_part(unit.letter, base.said[0], second), shown["usd_cold"]
        )


def check_totals(require: Require, arms: dict, whole: Units, names: Iterable[str]) -> None:
    for name in names:
        having = [unit for unit in whole if name in unit.arms]
        gained, lost = (sum(count(unit, name) for unit in having) for count in (gain, loss))
        shown, price = arms[name], total_usd(unit.arms[name] for unit in having)
        good = (shown["units"], shown["gained"], shown["lost"]) == (len(having), gained, lost)
        good = good and near(shown["extra_usd"], price, len(having))
        good = good and shown["units_with_gain"] == sum(gain(unit, name) > 0 for unit in having)
        good = good and shown["units_with_loss"] == sum(loss(unit, name) > 0 for unit in having)
        require("an_arm_total_has_the_complete_units_only", good, (name, shown))
        each = price / (gained - lost) if gained > lost else None
        good = near(shown["usd_for_each_net_bug"], each, len(having) + 1)
        require("usd_for_each_net_bug_is_true", good, (name, shown))
        if name in SAME_CHAT:
            colds = [cold_usd(unit, name) for unit in having]
            known = [cold for cold in colds if cold is not None]
            total = sum(known, Fraction(0)) if len(known) == len(colds) else None
            good = near(shown["usd_cold"], total, 2 * len(having))
            require("the_cold_total_is_true", good, (name, shown))


def check_pairs(require: Require, pairs: list[dict], whole: Units) -> None:
    require("each_pair_is_there", [(pair["a"], pair["b"]) for pair in pairs] == [*PAIRS], pairs)
    for pair in pairs:
        left, right = pair["a"], pair["b"]
        both = [unit for unit in whole if left in unit.arms and right in unit.arms]
        more = sum(net(unit, left) > net(unit, right) for unit in both)
        less = sum(net(unit, left) < net(unit, right) for unit in both)
        good = (pair["units"], pair["a_more"], pair["b_more"]) == (len(both), more, less)
        require(
            "each_pair_counts_net_bugs", good and pair["equal"] == len(both) - more - less, pair
        )
        require("the_sign_test_is_exact", same_p(pair["sign_test_p"], more, less), pair)


def check_primary(require: Require, summary: dict, whole: Units) -> None:
    both = [unit for unit in whole if {"freshtold", "keeptold"} <= set(unit.arms)]
    gaps = {unit.name: net(unit, "freshtold") - net(unit, "keeptold") for unit in both}
    tasks = {unit.task: 0 for unit in both}
    for unit in both:
        tasks[unit.task] += gaps[unit.name]
    parts = ((summary["primary"], "units", gaps), (summary["primary"]["by_task"], "tasks", tasks))
    for shown, unit_word, values in parts:
        more = sum(gap > 0 for gap in values.values())
        less = sum(gap < 0 for gap in values.values())
        good = shown[unit_word] == len(values)
        if values:
            good = good and (shown["more"], shown["less"]) == (more, less)
            good = good and same_p(shown["p"], more, less)
        require("the_primary_pair_is_true", good, shown)
    for name, shown in summary["power"].items():
        left, right = name.split(" against ")
        having = [unit for unit in whole if left in unit.arms and right in unit.arms]
        count = sum(net(unit, left) != net(unit, right) for unit in having)
        good = shown == {"units_without_ties": count, "wins_needed": slow_wins_needed(count)}
        require("the_wins_needed_are_exact", good, (name, shown))


def others_of(unit: UnitTruth, units: Units, same: bool) -> list[tuple[str, Moment, Fraction]]:
    return [
        (other.name, other.partner, other.partner.use.usd(other.letter))
        for other in units
        if other.partner and other is not unit and other.task == unit.task
        if (other.letter == unit.letter) == same
    ]


def check_joins(require: Require, table: dict, units: Units) -> None:
    whole = [unit for unit in units if unit.fate == "complete"]
    for kind, arm in (("same_model", "fresh"), ("other_model", "swap")):
        for unit, row in zip(units, table["units"], strict=True):
            others = others_of(unit, units, kind == "same_model") if unit.first else []
            shown = [(join["with"], join["gained"]) for join in row["joins"][kind]]
            true = [(name, sorted(their.bugs - start_bugs(unit))) for name, their, _ in others]
            require("a_join_uses_the_right_other_units", shown == true, (unit.name, kind, shown))
        joined = [(unit, others_of(unit, units, kind == "same_model")) for unit in whole]
        joined = [(unit, others) for unit, others in joined if arm in unit.arms and others]
        means = [
            Fraction(sum(len(their.bugs - start_bugs(unit)) for _, their, _ in others), len(others))
            for unit, others in joined
        ]
        price = sum(
            (sum((usd for _, _, usd in them), Fraction(0)) / len(them) for _, them in joined),
            Fraction(0),
        )
        gains = [gain(unit, arm) for unit, _ in joined]
        nets = [net(unit, arm) for unit, _ in joined]
        shown = table["summary"]["join"][kind]
        more = sum(mine > mean for mine, mean in zip(nets, means, strict=True))
        less = sum(mine < mean for mine, mean in zip(nets, means, strict=True))
        good = (shown["units"], shown["arm_gained"]) == (len(joined), sum(gains))
        good = good and shown.get("arm_lost", sum(gains) - sum(nets)) == sum(gains) - sum(nets)
        good = good and near(shown["join_gained"], sum(means, Fraction(0)))
        good = good and near(shown["join_usd"], price, len(joined))
        good = good and (shown["more"], shown["less"]) == (more, less)
        good = good and same_p(shown["p"], more, less)
        require("the_join_total_is_true", good, (kind, shown))


def check_sequences(require: Require, shown: dict, whole: Units) -> None:
    cells = {unit.name: unit for unit in whole if unit.design in (2, 3)}
    pairs = [
        (unit, cells[f"O{name[1:]}"])
        for name, unit in cells.items()
        if unit.letter == "S" and f"O{name[1:]}" in cells
    ]
    good = shown["cells"] == len(pairs) and shown["bugs_possible"] == sum(s.total for s, _ in pairs)
    require("only_matched_cells_make_a_sequence", good, shown)
    rows = iter(shown["rows"])
    for place, letter in enumerate("SO"):
        for arm in (None, "keep", "fresh", "swap"):
            row, units = next(rows), [pair[place] for pair in pairs]
            bugs = sum(len(unit.arms[arm].bugs if arm else start_bugs(unit)) for unit in units)
            price = sum(map(first_usd, units), Fraction(0))
            price += total_usd(unit.arms[arm] for unit in units if arm)
            then = MODEL_NAMES[OTHER_LETTER[letter] if arm == "swap" else letter] if arm else None
            good = row["bugs"] == bugs and near(row["usd"], price, 2 * len(units))
            good = good and (row["first"], row["then"]) == (MODEL_NAMES[letter], then)
            require("each_sequence_is_true", good, row)


def check_depth(require: Require, unit: UnitTruth, rows: list[dict]) -> None:
    before, usd = start_bugs(unit), first_usd(unit)
    jobs: list[Job] = [unit.jobs["fresh"], *unit.depth]
    require("a_chain_has_its_true_steps", len(rows) == len(jobs) + 1, (unit.name, len(rows)))
    for place, (job, row) in enumerate(zip(jobs, rows[1:], strict=False), 2):
        bugs, usd = job.end.bugs, usd + job.end.use.usd(job.letter)
        good = row["repaired"] == sorted(bugs) and row["gained"] == sorted(bugs - before)
        good = good and row["lost"] == sorted(before - bugs) and near(row["usd_sum"], usd, place)
        good = good and row["said_complete"] == bool(job.said)
        require("each_chain_step_is_compared_with_the_one_before", good, (unit.name, row))
        before = bugs


def check_repeats(require: Require, table: dict, units: Units) -> None:
    gaps: dict[str, list[int]] = {"fresh": [], "freshtold": []}
    for unit, row in zip(units, table["units"], strict=True):
        shown = row.get("repeats", {})
        require("each_repeat_is_there", set(shown) == set(unit.repeats), (unit.name, shown))
        for arm, job in unit.repeats.items():
            again = len(job.end.bugs - start_bugs(unit))
            good = shown.get(arm, {}).get("gained") == [gain(unit, arm), again]
            require("a_repeat_stands_beside_its_first_run", good, (unit.name, shown))
            gaps[arm].append(abs(gain(unit, arm) - again))
    for arm, values in gaps.items():
        good = table["summary"]["repeats"][arm]["differences"] == values
        require("each_repeat_is_there", good, (arm, values))


def check_replies(require: Require, summary: dict, units: Units) -> None:
    chats = [job for unit in units for job in unit.jobs.values() if job.letter != "G"]
    for letter in "SO":
        counts = [job.resumes for job in chats if job.letter == letter]
        shown = summary["stopped_replies"]["by_model"][MODEL_NAMES[letter]]
        good = shown["replies"] == sum(counts) and shown["chats"] == len(counts)
        good = good and shown["chats_with"] == sum(count > 0 for count in counts)
        require("each_stopped_reply_is_counted", good, shown)


def check_table(require: Require, table: dict, units: Units) -> None:
    summary, whole = table["summary"], [unit for unit in units if unit.fate == "complete"]
    names = [row["unit"] for row in table["units"]]
    require("each_unit_has_a_row", names == [unit.name for unit in units], names)
    if names != [unit.name for unit in units]:
        return
    for unit, row in zip(units, table["units"], strict=True):
        check_unit(require, unit, row)
        if "depth" in row and "fresh" in unit.arms:
            check_depth(require, unit, row["depth"])
    groups = [(summary, whole)]
    for letter in "SO":
        group = summary["by_base_model"][MODEL_NAMES[letter]]
        groups.append((group, [unit for unit in whole if unit.letter == letter]))
    for group, members in groups:
        check_totals(require, group["arms"], members, ARMS)
        check_pairs(require, group["pairs"], members)
    cells = summary["two_by_two"]["cells"]
    told = dict(zip(("keep", "keeptold", "fresh", "freshtold"), cells.values(), strict=True))
    check_totals(require, told, [unit for unit in whole if unit.design == 3], told)
    for shown in summary["by_task"]:
        members = [unit for unit in whole if unit.task == shown["task"]]
        good = shown["units"] == len(members) > 0
        good = good and shown["first_complete_sum"] == sum(
            len(start_bugs(unit)) for unit in members
        )
        require("each_task_row_is_true", good, shown)
    check_primary(require, summary, whole)
    check_joins(require, table, units)
    check_sequences(require, summary["sequences"], whole)
    check_repeats(require, table, units)
    check_replies(require, summary, units)

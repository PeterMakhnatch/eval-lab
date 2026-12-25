from collections.abc import Callable
from fractions import Fraction

from mixswarm._sim_nd_jobs import MODEL_NAMES
from mixswarm._sim_nd_oracle import (
    ARMS,
    Require,
    Units,
    check_cold,
    cold_part,
    gain,
    loss,
    near,
    start_bugs,
    total_usd,
)
from mixswarm._sim_nd_truth import Push, UnitTruth, arm_of, true_false_rows

MESSAGES = (1, 2, 3, 4, 5)


def push_usd(unit: UnitTruth, push: Push) -> Fraction:
    return arm_of(push.start, push.end, unit.jobs["base"]).usd


def check_push_row(require: Require, unit: UnitTruth, push: Push, shown: dict) -> None:
    before, after, first = push.start.bugs, push.end.bugs, start_bugs(unit)
    detail = (unit.name, push.message, shown)
    sets = (after, after - before, before - after, after - first, first - after)
    keys = ("repaired", "gained", "lost", "gained_from_first", "lost_from_first")
    good = shown["message"] == push.message
    good = good and [shown[key] for key in keys] == [sorted(bugs) for bugs in sets]
    require("each_message_is_compared_with_the_state_before_it", good, detail)
    good = (shown["told_true"], shown["told_false"]) == (push.told_true, not push.in_sums)
    require("a_false_told_text_is_seen", good, detail)
    true = arm_of(push.start, push.end, unit.jobs["base"])
    good = near(shown["usd"], true.usd) and shown["commands"] == true.commands
    require("each_message_has_its_own_cost", good, detail)
    check_cold(require, true.usd, cold_part(unit.letter, push.start, push.end), shown["usd_cold"])


def check_push_rows(require: Require, unit: UnitTruth, row: dict) -> None:
    shown = row.get("push") or []
    good = len(shown) == len(unit.push) and ("push" in row) == (
        unit.design == 6 and unit.first is not None
    )
    require("each_message_has_a_row", good, (unit.name, len(shown), len(unit.push)))
    for push, part in zip(unit.push, shown, strict=False):
        check_push_row(require, unit, push, part)


def check_step(require: Require, step: dict, parts: list[tuple[UnitTruth, Push]]) -> None:
    ends = [(push.start.bugs, push.end.bugs) for _, push in parts]
    true = {
        "units": len(parts),
        "gained": sum(len(after - before) for before, after in ends),
        "lost": sum(len(before - after) for before, after in ends),
        "repaired_sum": sum(len(after) for _, after in ends),
        "commands": sum(push.end.commands - push.start.commands for _, push in parts),
        "zero_commands": sum(push.end.commands == push.start.commands for _, push in parts),
    }
    good = {key: step[key] for key in true} == true
    good = good and near(
        step["usd"], sum((push_usd(*part) for part in parts), Fraction(0)), len(parts)
    )
    require("a_step_total_has_no_false_told_text", good, (step, true))


def check_block(require: Require, shown: dict, whole: Units) -> None:
    parts = [(unit, push) for unit in whole for push in unit.push if push.in_sums]
    for message, step in zip(MESSAGES, shown["steps"], strict=True):
        require("each_message_has_a_step", step["message"] == message, step)
        check_step(require, step, [part for part in parts if part[1].message == message])
    first = sum(len(start_bugs(unit)) for unit in whole)
    end = first + sum(len(push.end.bugs) - len(push.start.bugs) for _, push in parts)
    usd = sum((push_usd(*part) for part in parts), Fraction(0))
    good = (shown["units"], shown["first_complete"], shown["end"]) == (len(whole), first, end)
    good = good and shown["bugs_possible"] == sum(unit.total for unit in whole)
    good = good and near(shown["extra_usd"], usd, len(parts) + 5)
    each = usd / (end - first) if end > first else None
    good = good and near(shown["usd_for_each_net_bug"], each, len(parts) + 6)
    require("the_chain_total_is_true", good, (shown, first, end, float(usd)))


def check_false(require: Require, summary: dict, units: Units) -> None:
    true = []
    for unit in units:
        for push in true_false_rows(unit):
            before, after = push.start.bugs, push.end.bugs
            true.append(
                (
                    unit.name,
                    unit.design,
                    push.message,
                    push.told_true,
                    len(before),
                    len(after),
                    len(before - after),
                    push.end.commands - push.start.commands,
                )
            )
    keys = ("unit", "design", "message", "told_true", "repaired_before", "repaired_after")
    keys += ("repairs_lost", "commands")
    shown = [tuple(row[key] for key in keys) for row in summary["false_told"]]
    require("each_false_told_text_has_a_row", shown == true, (shown, true))
    lost = {unit.name for unit in units if unit.fate == "lost"}
    count = sum(row[0] in lost for row in true)
    good = summary["false_told_in_lost_units"] == count
    require("a_false_told_text_in_a_lost_unit_is_counted", good, count)


def check_first_completes(require: Require, shown: dict, units: Units) -> None:
    ready = [(unit, unit.partner) for unit in units if unit.partner is not None]
    left = [unit for unit, first in ready if len(first.bugs) < unit.total]
    good = (shown["first_completes"], shown["with_bugs_left"]) == (len(ready), len(left))
    good = good and shown["in_lost_units"] == sum(unit.fate == "lost" for unit, _ in ready)
    for design in (2, 3, 5, 6):
        row = shown["by_design"][str(design)]
        good = good and row["first_completes"] == sum(unit.design == design for unit, _ in ready)
        good = good and row["with_bugs_left"] == sum(unit.design == design for unit in left)
    require("each_valid_first_complete_is_counted", good, shown)


def check_pending(require: Require, shown: dict, units: Units) -> None:
    for name in ARMS:
        having = [unit for unit in units if unit.fate == "running" and name in unit.arms]
        true = [len(having), *(sum(count(unit, name) for unit in having) for count in (gain, loss))]
        good = [shown[name][key] for key in ("units", "gained", "lost")] == true
        usd = total_usd(unit.arms[name] for unit in having)
        good = good and near(shown[name]["usd"], usd, len(having))
        require("an_arm_of_a_running_unit_is_pending", good, (name, shown[name], true))


def note_rare(note: Callable[[str], None], units: Units) -> None:
    for unit in units:
        lost, early = unit.fate == "lost", unit.partner is not None
        near_by = any(other.task == unit.task for other in units if other is not unit)
        if lost and early and near_by:
            note("table rule: a lost unit is a join partner")
        if lost and unit.spoiled and true_false_rows(unit):
            note("table rule: a false told text in a unit lost at a later step")
        if any(not push.in_sums for push in unit.push) and unit.fate == "complete":
            note("table rule: a later told text is false")
        if any(push.start.calls == push.end.calls for push in unit.push):
            note("table rule: a message without a call after it")
        if unit.fate == "running" and unit.arms:
            note("table rule: a pending arm")


def check_version_6(require: Require, table: dict, units: Units) -> None:
    summary, whole = table["summary"], [unit for unit in units if unit.fate == "complete"]
    for unit, row in zip(units, table["units"], strict=True):
        check_push_rows(require, unit, row)
    chains = [unit for unit in whole if unit.design == 6]
    check_block(require, summary["push"]["all"], chains)
    for letter in "SO":
        block = summary["push"]["by_base_model"][MODEL_NAMES[letter]]
        check_block(require, block, [unit for unit in chains if unit.letter == letter])
    counts = {str(design): sum(unit.design == design for unit in whole) for design in (5, 6)}
    shown = summary["arms"]["toldfirst"]["units_by_design"]
    require("toldfirst_is_counted_by_design", shown == counts, shown)
    check_false(require, summary, units)
    check_first_completes(require, summary["first_complete_check"], units)
    check_pending(require, summary["arms_pending"], units)

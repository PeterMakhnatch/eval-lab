from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from midgame._sim_fakes import patched
from mixswarm import nd_recount

Plant = tuple[tuple[Any, str, Any], str]
SONNET, OPUS = "claude-sonnet-5-6", "claude-opus-5-6"
COMPARE_ARM, RECOUNT = nd_recount.compare_arm, nd_recount.recount
GIVEN_UP_STEPS, GIVEN_UP = nd_recount.given_up_steps, nd_recount.given_up
ABSENT_PART = "the_recount_sees_an_absent_part"


def add_exact(self: nd_recount.Count, total: list, values: tuple, cost: float) -> None:
    for place, value in enumerate((*values, cost)):
        total[place] += value


def branch_may_be_absent(count: nd_recount.Count, row: dict, arm: str, mine: Any) -> None:
    if arm in row["branches"]:
        COMPARE_ARM(count, row, arm, mine)


def prices(**change: tuple[float, float, float]) -> dict:
    found = {SONNET: (2.00, 0.10, 10.00), OPUS: (4.00, 0.20, 20.00)}
    return found | {{"sonnet": SONNET, "opus": OPUS}[name]: row for name, row in change.items()}


def nothing(*values: Any) -> None:
    return None


def recount_with_the_states_of_the_table(
    table: dict, state: Path, runs: Path, say: Callable[[str], None]
) -> nd_recount.Count:
    shown = {row["unit"]: row["state"] for row in table["units"]}
    fate = (nd_recount, "raw_fate", lambda count, unit, state: shown.get(unit, "running"))
    with patched(fate):
        return RECOUNT(table, state, runs, say)


def every_step_given_up(count: nd_recount.Count, unit: str, state: dict) -> set[str]:
    return count.given_up.get(unit, set()) - set(state)


def given_up_by_the_last_line(tries: Iterable[tuple[str, str, int, bool]]) -> dict[str, list[str]]:
    last = {one[:2]: one for one in tries}
    return GIVEN_UP(last.values())


def given_up_without_a_bound(state: Path) -> dict[str, set[str]]:
    with patched((nd_recount, "LOG_LINES_MAX", 10**9)):
        return GIVEN_UP_STEPS(state)


RECOUNT_PLANTS: dict[str, Plant] = {
    "the recount does not see an absent unit": (
        (nd_recount, "compare_units", nothing),
        ABSENT_PART,
    ),
    "the recount takes the state of the table": (
        (nd_recount, "recount", recount_with_the_states_of_the_table),
        "the_recount_sees_a_false_state",
    ),
    "a lost depth step makes the unit lost": (
        (nd_recount, "main_steps_given_up", every_step_given_up),
        "the_recount_agrees",
    ),
    "a replay of try 1 hides a lost step in the recount": (
        (nd_recount, "given_up", given_up_by_the_last_line),
        "the_recount_agrees",
    ),
    "the recount reads a log of any length": (
        (nd_recount, "given_up_steps", given_up_without_a_bound),
        "a_too_long_log_stops_the_recount",
    ),
    "the recount does not compare a unit": ((nd_recount, "compare_unit", nothing), ABSENT_PART),
    "the recount sums exact prices": (
        (nd_recount.Count, "add", add_exact),
        "many_rows_do_not_drift",
    ),
    "the recount leaves out an arm of 0 units": (
        (nd_recount, "ARMS", ("fresh",)),
        "an_absent_total_of_0_units_is_seen",
    ),
    "the recount needs the evaluation only": (
        (nd_recount.Count, "is_pulled", lambda self, job: self.has(job, nd_recount.EVALUATION)),
        "the_world_ends",
    ),
    "the recount does not see an absent branch": (
        (nd_recount, "compare_arm", branch_may_be_absent),
        ABSENT_PART,
    ),
    "the recount has another price": (
        (nd_recount, "PRICE", prices(opus=(5.00, 0.50, 25.00))),
        "the_recount_agrees",
    ),
}

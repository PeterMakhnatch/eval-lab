import contextlib
import math
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from mixswarm import (
    nd_depth,
    nd_files,
    nd_lane,
    nd_net,
    nd_recount,
    nd_repeat,
    nd_rows,
    nd_run,
    nd_side,
    nd_summary,
    nd_table,
    nd_units,
)
from mixswarm.nd_lane import Lane, Unit
from mixswarm.nd_units import Plan

Plant = tuple[tuple[Any, str, Any], str]
SONNET, OPUS = "claude-sonnet-5-6", "claude-opus-5-6"
LANE_OF, WORDS_OF, AFTER_BASE = nd_lane.lane_of, nd_units.words_of, nd_units.after_base
SAVE_WHOLE, PATCH_OF_JOB, TAKE_SLOT = nd_files.save_whole, nd_depth.patch_of_job, nd_net.take_slot
BRANCH, BRANCHES_OF, SUMMARY_OF = nd_rows.branch, nd_rows.branches_of, nd_table.summary_of
ADD_JOINS, WINS_NEEDED, DEPTH_ROW = nd_table.add_joins, nd_summary.wins_needed, nd_side.depth_row
AGENT_OPTIONS = nd_run.agent_options


def save_in_place(path: Path, text: str) -> None:
    nd_files.write_text(path, text)


def save_no_exit_code(path: Path, text: str) -> None:
    if path.suffix != ".end":
        SAVE_WHOLE(path, text)


def one_try_more(options: Any) -> Lane:
    lane = LANE_OF(options)
    lane.tries_max += 1
    return lane


def stop_at_the_quota_only(self: Lane) -> bool:
    return self.quota >= nd_lane.QUOTA_STOP


def stop_at_the_file_only(self: Lane) -> bool:
    return (self.places.home / "STOP-ND").exists()


def from_the_second_patch(step: str, unit: Unit, state: dict, plan: Plan) -> list[str]:
    second = state | {"patch": state.get("patch2") or state.get("patch")}
    return WORDS_OF(step, unit, second if step == "swap" else state, plan)


def freshtold_is_not_told(step: str, unit: Unit, state: dict, plan: Plan) -> list[str]:
    return WORDS_OF("fresh" if step == "freshtold" else step, unit, state, plan)


def swap_keeps_the_model(step: str, unit: Unit, state: dict, plan: Plan) -> list[str]:
    return WORDS_OF("fresh" if step == "swap" else step, unit, state, plan)


def arms_without_a_complete(state: dict, row: dict, plan: Plan, mark: str) -> None:
    AFTER_BASE(state, row, plan, mark)
    if state.pop("note", None):
        state["patch"] = str(Path(row["trial"], "agent", "swarm-complete-a0-1.patch"))


def always_the_first_patch() -> Callable[[Path, str], str | None]:
    known: dict[Path, str | None] = {}
    return lambda jobs, job: known.setdefault(jobs, PATCH_OF_JOB(jobs, job))


@contextlib.contextmanager
def slot_is_kept(folder: Path) -> Iterator[tuple[str, str]]:
    yield TAKE_SLOT(folder)[1]


def forgotten_option(options: Any, plugin: Path) -> dict[str, str]:
    found = AGENT_OPTIONS(options, plugin)
    found.pop("nudge_told", None)
    return found


def from_the_second_complete(design: int, jobs: dict, moments: list, start: list) -> dict:
    second = jobs.get("grade2")
    return BRANCHES_OF(design, jobs, moments, nd_rows.bug_set(second) if second else start)


def cost_from_the_start(
    found: dict, graded: dict, start: list, moment: Any = None, end: Any = None
) -> dict:
    return BRANCH(found, graded, start, None, end)


def counted_as_complete(state: str) -> Callable[..., Any]:
    def summary_of(rows: list[dict], *more: Any) -> Any:
        changed = [
            row | {"state": "complete"} if row["state"] == state and row["branches"] else row
            for row in rows
        ]
        return SUMMARY_OF(changed, *more)

    return summary_of


def joins_exchanged(rows: list[dict]) -> None:
    ADD_JOINS(rows)
    for row in rows:
        joins = row["joins"]
        row["joins"] = {"same_model": joins["other_model"], "other_model": joins["same_model"]}


def one_side(more: int, less: int) -> float | None:
    total = more + less
    tail = sum(math.comb(total, count) for count in range(min(more, less) + 1))
    return round(tail / 2**total, 6) if total else None


def tail_without_the_count(more: int, less: int) -> float | None:
    total = more + less
    tail = sum(math.comb(total, count) for count in range(min(more, less)))
    return round(min(1.0, 2 * tail / 2**total), 6) if total else None


def one_win_less(units: int) -> int | None:
    wins = WINS_NEEDED(units)
    return wins - 1 if wins else None


def cold_with_all_input(seat: dict, first: dict, second: dict | None) -> float:
    plain, cached, _ = nd_rows.PRICES[seat["model"]]
    return first["tokens"]["input_tokens"] * (plain - cached) / 1e6


def chain_against_nothing(step: str, job: str, repaired: list, before: list, *more: Any) -> dict:
    return DEPTH_ROW(step, job, repaired, [], *more)


def gained_only(row: dict, arm: str) -> int:
    return len(row["branches"][arm]["gained"])


def nothing(*values: Any) -> None:
    return None


def prices(**change: tuple[float, float, float]) -> dict:
    found = {SONNET: (2.00, 0.10, 10.00), OPUS: (4.00, 0.20, 20.00)}
    return found | {{"sonnet": SONNET, "opus": OPUS}[name]: row for name, row in change.items()}


SWAP_IS_FRESH = tuple(
    (name, letter, "fresh" if arm == "swap" else arm) for name, letter, arm in nd_summary.SEQUENCES
)
NOT_BOUGHT_AGAIN = "a_counted_step_is_never_bought_again"
TRIES, STOPPED = "a_step_has_a_bounded_number_of_tries", "no_try_after_the_stop"
TREATMENT, SAVED_PATCH = "each_step_has_its_treatment", "each_arm_starts_from_the_saved_patch"
LANE_PLANTS: dict[str, Plant] = {
    "a state file is written in place": (
        (nd_files, "save_whole", save_in_place),
        "each_state_file_is_valid_at_each_moment",
    ),
    "a lane does not read an ended run again": (
        (Lane, "finished", lambda self, out, words: None),
        NOT_BOUGHT_AGAIN,
    ),
    "the exit code of a run is not saved": ((nd_files, "save_whole", save_no_exit_code), TRIES),
    "a lost step gets 1 try more": ((nd_lane, "lane_of", one_try_more), TRIES),
    "a run with a problem is counted": (
        (nd_lane, "is_lost", lambda row: row is None),
        "a_lost_run_is_never_counted",
    ),
    "the stop file is not looked at": ((Lane, "stop_asked", stop_at_the_quota_only), STOPPED),
    "the quota limit is not looked at": ((Lane, "stop_asked", stop_at_the_file_only), STOPPED),
    "the quota of a run is not read": ((nd_lane, "quota_of", lambda row: 0.0), STOPPED),
    "swap starts from the second patch": (
        (nd_units, "words_of", from_the_second_patch),
        SAVED_PATCH,
    ),
    "freshtold is not told": ((nd_units, "words_of", freshtold_is_not_told), TREATMENT),
    "swap keeps the model": ((nd_units, "words_of", swap_keeps_the_model), TREATMENT),
    "a repeat of fresh is told": (
        (nd_repeat, "STEPS", {"fresh_b": "freshtold", "freshtold_b": "freshtold"}),
        TREATMENT,
    ),
    "each chat of a chain starts from 1 patch": (
        (nd_depth, "patch_of_job", always_the_first_patch()),
        SAVED_PATCH,
    ),
    "a unit without a complete gets its arms": (
        (nd_units, "after_base", arms_without_a_complete),
        "a_unit_without_a_first_complete_has_no_arm",
    ),
    "a lost first patch has the other note": (
        (nd_units, "FIRST_LOST", nd_units.NO_COMPLETE),
        "a_unit_without_a_first_complete_has_a_note",
    ),
    "a live runner is not seen": (
        (nd_lane, "lock_output", nothing),
        "no_second_runner_beside_a_live_one",
    ),
}
RUN_PLANTS: dict[str, Plant] = {
    "a network slot is kept": ((nd_net, "slot", slot_is_kept), "the_network_slot_goes_back"),
    "a network in use is taken": (
        (nd_net, "is_taken", lambda pair, used: False),
        "a_run_has_its_own_2_networks",
    ),
    "a slot of a live run is taken": (
        (nd_net, "alive", lambda process: False),
        "a_live_slot_is_not_taken",
    ),
    "each slot has the subnets of slot 0": (
        (nd_net, "subnets_of", lambda slot: ("10.213.0.0/28", "10.213.0.16/28")),
        "a_slot_has_its_own_subnets",
    ),
    "harbor does not get nudge_told": (
        (nd_run, "agent_options", forgotten_option),
        "harbor_gets_each_option",
    ),
    "a grade run asks a model": (
        (nd_run, "GRADER", nd_run.AGENT),
        "only_a_grade_run_has_the_grader",
    ),
}
TRUE_STATE, TOTAL = "each_unit_has_its_true_state", "an_arm_total_has_the_complete_units_only"
PRICED, UNSOUND = "usd_uses_the_list_prices", "an_unsound_unit_is_a_hard_stop"
EXACT = "the_sign_test_is_exact"
TABLE_PLANTS: dict[str, Plant] = {
    "Sonnet has another price": (
        (nd_rows, "PRICES", prices(sonnet=(3.00, 0.30, 15.00))),
        PRICED,
    ),
    "cached input has the full price": (
        (nd_rows, "PRICES", prices(opus=(4.00, 4.00, 20.00))),
        PRICED,
    ),
    "keep costs the whole chat": ((nd_rows, "branch", cost_from_the_start), PRICED),
    "gained is from the second complete": (
        (nd_rows, "branches_of", from_the_second_complete),
        "gained_and_lost_are_from_the_first_complete",
    ),
    "a lost unit is in the totals": (
        (nd_table, "summary_of", counted_as_complete("lost")),
        TOTAL,
    ),
    "a running unit is in the totals": (
        (nd_table, "summary_of", counted_as_complete("running")),
        TOTAL,
    ),
    "a false told text is not seen": ((nd_rows, "false_told", nothing), TRUE_STATE),
    "a step lost in the log is not seen": ((nd_rows, "lost_from_log", lambda path: {}), TRUE_STATE),
    "a run that is no measurement is used": ((nd_rows, "check_measured", nothing), TRUE_STATE),
    "the join is with the other model": (
        (nd_table, "add_joins", joins_exchanged),
        "a_join_uses_the_right_other_units",
    ),
    "the sign test has 1 side": ((nd_summary, "sign_test", one_side), EXACT),
    "the sign test leaves the count out": (
        (nd_summary, "sign_test", tail_without_the_count),
        EXACT,
    ),
    "a pair counts gained bugs only": (
        (nd_summary, "net", gained_only),
        "each_pair_counts_net_bugs",
    ),
    "the primary pair is the wrong way round": (
        (nd_summary, "PRIMARY", ("keeptold", "freshtold")),
        "the_primary_pair_is_true",
    ),
    "1 win too few is enough": (
        (nd_summary, "wins_needed", one_win_less),
        "the_wins_needed_are_exact",
    ),
    "S then O is made from fresh": (
        (nd_summary, "SEQUENCES", SWAP_IS_FRESH),
        "each_sequence_is_true",
    ),
    "the cold price has all input": (
        (nd_rows, "cold_extra", cold_with_all_input),
        "the_cold_price_is_true",
    ),
    "a chain step is compared with nothing": (
        (nd_side, "depth_row", chain_against_nothing),
        "each_chain_step_is_compared_with_the_one_before",
    ),
    "the start patches are not compared": ((nd_rows, "check_patches", nothing), UNSOUND),
    "the options are not looked at": ((nd_rows, "check_options", nothing), UNSOUND),
    "the told options are not looked at": ((nd_rows, "check_told", nothing), UNSOUND),
    "the plugin is not looked at": ((nd_rows, "check_plugin", nothing), UNSOUND),
    "the recount has another price": (
        (nd_recount, "PRICE", prices(opus=(5.00, 0.50, 25.00))),
        "the_recount_agrees",
    ),
}

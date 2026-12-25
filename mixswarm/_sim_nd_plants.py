import contextlib
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

from midgame._sim_fakes import patched
from mixswarm import (
    nd_branches,
    nd_count,
    nd_depth,
    nd_files,
    nd_lane,
    nd_push,
    nd_records,
    nd_repeat,
    nd_rows,
    nd_run,
    nd_side,
    nd_summary,
    nd_table,
    nd_units,
)
from mixswarm._sim_nd_recount_plants import RECOUNT_PLANTS, given_up_by_the_last_line, prices
from mixswarm.nd_lane import Lane, Unit
from mixswarm.nd_units import Plan

Plant = tuple[tuple[Any, str, Any], str]
LANE_OF, WORDS_OF, AFTER_BASE = nd_lane.lane_of, nd_units.words_of, nd_units.after_base
SAVE_WHOLE, PATCH_OF_JOB = nd_files.save_whole, nd_depth.patch_of_job
BRANCH, BRANCHES_OF, SUMMARY_OF = nd_branches.branch, nd_rows.branches_of, nd_table.summary_of
ADD_JOINS, WINS_NEEDED, DEPTH_ROW = nd_table.add_joins, nd_summary.wins_needed, nd_side.depth_row
PLAN_OF_JOB, SAVED_ROW = nd_units.plan_of_job, nd_count.saved_row
COLD_EXTRA, PROBLEM_OF, START_LINE = nd_branches.cold_extra, nd_count.problem_of, Lane.start_line
ADD_VERSION_6, EARLY_FACTS = nd_table.add_version_6, nd_rows.early_facts
JOIN_SUMMARY, PUSH_ROWS, SIGN_TEST = nd_table.join_summary, nd_push.push_rows, nd_summary.sign_test
PENDING, FILL_UNIT = nd_summary.pending_summary, nd_rows.fill_unit
PUSH_STATES, LOST_PATCH = nd_push.push_states, nd_push.lost_patch
HARBOR_PROBLEM = nd_count.harbor_problem
CHECK_INPUT, TABLE_OF = nd_table.check_input, nd_table.table_of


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


def joins_exchanged(rows: list[dict], partners: dict) -> None:
    ADD_JOINS(rows, partners)
    for row in rows:
        joins = row["joins"]
        row["joins"] = {"same_model": joins["other_model"], "other_model": joins["same_model"]}


def one_side(more: int, less: int) -> float | None:
    total = more + less
    tail = sum(math.comb(total, count) for count in range(min(more, less) + 1))
    return tail / 2**total if total else None


def tail_without_the_count(more: int, less: int) -> float | None:
    total = more + less
    tail = sum(math.comb(total, count) for count in range(min(more, less)))
    return min(1.0, 2 * tail / 2**total) if total else None


def one_win_less(units: int) -> int | None:
    wins = WINS_NEEDED(units)
    return wins - 1 if wins else None


def cold_with_all_input(seat: dict, first: dict, second: dict | None) -> float:
    plain, cached, _ = nd_branches.PRICES[seat["model"]]
    return first["tokens"]["input_tokens"] * (plain - cached) / 1e6


def cold_with_plain_input_only(seat: dict, first: dict, second: dict | None) -> float | None:
    tokens = {**first["tokens"], "output_tokens": 0}
    return COLD_EXTRA(seat, {**first, "tokens": tokens}, second)


def cold_without_a_call(seat: dict, first: dict, second: dict | None) -> float | None:
    return COLD_EXTRA(seat, first, second) or (0.0 if first["nudged"] else None)


def options_of_the_base(lane: Lane, job: str, plugin: str, design: int) -> Plan:
    places = lane.places.units.glob("*.json")
    states = [nd_lane.read_state(place) for place in places]
    base = next(state["base"] for state in states if job in state.values())
    return PLAN_OF_JOB(lane, base, plugin, design)


def saved_row_or_nothing(jobs: Path, text: str) -> dict | None:
    try:
        return SAVED_ROW(jobs, text)
    except nd_count.CountError:
        return None


def no_hold(self: Lane, folder: str, unit: Unit) -> contextlib.AbstractContextManager[None]:
    return contextlib.nullcontext()


def one_draft(path: Path) -> Path:
    return path.with_suffix(".new")


def trusts(part: str) -> Callable[[dict | None, str], str | None]:
    def problem_of(row: dict | None, letter: str) -> str | None:
        problem = PROBLEM_OF(row, letter)
        return None if problem and part in problem else problem

    return problem_of


def message_only(result: dict) -> str | None:
    return (result.get("exception_info") or {}).get("exception_message") or None


def problem_without_the_reason(row: dict) -> str | None:
    return "it is not usable" if HARBOR_PROBLEM(row) else None


def quota_of_the_log(self: Lane, text: str) -> None:
    saved = nd_lane.last_quota(self.places.home / nd_lane.LOG)
    self.quota = max(self.quota, saved or 0.0)
    START_LINE(self, text)


def start_line_without_the_log(self: Lane, text: str) -> None:
    self.log(f"{text}, quota seen by the operator {self.quota:.2f}")


def first_2_patches(state: dict, row: dict, plan: Plan, mark: str) -> None:
    AFTER_BASE(state, row, plan, mark)
    for number in nd_units.LATER:
        state.pop(f"patch{number}", None)


def only_whole_partners(rows: list[dict], partners: dict) -> None:
    lost = {row["unit"] for row in rows if row["state"] == "lost"}
    ADD_JOINS(rows, {name: None if name in lost else first for name, first in partners.items()})


def false_rows_of_kept_units(
    summary: dict, rows: list[dict], falses: list[dict], partners: dict
) -> None:
    lost = {row["unit"] for row in rows if row["state"] == "lost"}
    ADD_VERSION_6(summary, rows, [part for part in falses if part["unit"] not in lost], partners)


def early_facts_of_whole_units(
    row: dict, state: dict, jobs: dict
) -> tuple[dict | None, list[dict]]:
    found = [job for job in jobs.values() if job is not None]
    whole = all(nd_records.measured("base", job) for job in found)
    first, falses = EARLY_FACTS(row, state, jobs)
    return first, falses if whole else []


def joins_by_gain(whole: list[dict], kind: str, arm: str, version: int) -> dict:
    changed = [
        {**row, "branches": {name: {**data, "lost": []} for name, data in row["branches"].items()}}
        for row in whole
    ]
    return JOIN_SUMMARY(changed, kind, arm, version)


def push_from_the_first(
    jobs: dict, moments: list, states: list[tuple[str, dict, dict | None]], bugs: int
) -> list[dict]:
    rows = PUSH_ROWS(jobs, moments, states, bugs)
    for row in rows:
        row["gained"], row["lost"] = row["gained_from_first"], row["lost_from_first"]
    return rows


def only_the_false_message(
    jobs: dict, moments: list, states: list[tuple[str, dict, dict | None]], bugs: int
) -> list[dict]:
    rows = PUSH_ROWS(jobs, moments, states, bugs)
    return [{**row, "told_false": not row["told_true"]} for row in rows]


def rounded_p(more: int, less: int) -> float | None:
    found = SIGN_TEST(more, less)
    return None if found is None else round(found, 6)


def each_job_is_needed(state: Path, runs: Path, version: int) -> None:
    CHECK_INPUT(state, runs, version)
    named = nd_rows.jobs_named(state, ("nd", "nd-push", "nd-depth", "nd-repeat"))
    absent = [job for job in named if not (runs / job).is_dir()]
    nd_table.must(not absent, "a named job is absent")


def table_of_checked_input(state: Path, runs: Path, version: int = 6) -> dict:
    CHECK_INPUT(state, runs, version)
    return TABLE_OF(state, runs, version)


def nothing_pending(rows: list[dict]) -> dict:
    return PENDING([row for row in rows if row["state"] == "complete"])


def chain_against_nothing(step: str, job: str, repaired: list, before: list, *more: Any) -> dict:
    return DEPTH_ROW(step, job, repaired, [], *more)


def gained_only(row: dict, arm: str) -> int:
    return len(row["branches"][arm]["gained"])


def ends_in_a_lost_patch(moments: list) -> bool:
    return 1 < len(moments) <= 5 and not moments[-1]["patch"] and not moments[-1]["nudged"]


def states_with_the_base_evaluation(jobs: dict, moments: list) -> tuple[list, bool]:
    last = {f"grade{len(moments)}": jobs["base"]} if ends_in_a_lost_patch(moments) else {}
    return PUSH_STATES(jobs | last, moments)


def lost_patch_before_the_end(state: dict, moments: list) -> str | None:
    return None if ends_in_a_lost_patch(moments) else LOST_PATCH(state, moments)


def unit_with_the_base_evaluation(*values: Any) -> None:
    states = (nd_push, "push_states", states_with_the_base_evaluation)
    with patched((nd_rows, "lost_patch", lost_patch_before_the_end), states):
        FILL_UNIT(*values)


def nothing(*values: Any) -> None:
    return None


SWAP_IS_FRESH = tuple(
    (name, letter, "fresh" if arm == "swap" else arm) for name, letter, arm in nd_summary.SEQUENCES
)
NOT_BOUGHT_AGAIN = "a_counted_step_is_never_bought_again"
NEVER_COUNTED = "a_lost_run_is_never_counted"
TRIES, STOPPED = "a_step_has_a_bounded_number_of_tries", "no_try_after_the_stop"
TREATMENT, SAVED_PATCH = "each_step_has_its_treatment", "each_arm_starts_from_the_saved_patch"
LANE_PLANTS: dict[str, Plant] = {
    "a state file is written in place": (
        (nd_files, "save_whole", save_in_place),
        "each_state_file_is_valid_at_each_moment",
    ),
    "a lane does not read an ended run again": (
        (Lane, "read_attempt", lambda self, out, words: None),
        NOT_BOUGHT_AGAIN,
    ),
    "the exit code of a run is not saved": ((nd_files, "save_whole", save_no_exit_code), TRIES),
    "a lost step gets 1 try more": ((nd_lane, "lane_of", one_try_more), TRIES),
    "a run with a problem is counted": (
        (nd_count, "problem_of", lambda row, letter: None if row else "no trial"),
        "a_lost_run_is_never_counted",
    ),
    "the stop file is not looked at": ((Lane, "stop_asked", stop_at_the_quota_only), STOPPED),
    "the quota limit is not looked at": ((Lane, "stop_asked", stop_at_the_file_only), STOPPED),
    "the quota of a run is not read": ((nd_count, "quota_of", lambda row: 0.0), STOPPED),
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
        (nd_lane, "lock_file", nothing),
        "no_second_runner_beside_a_live_one",
    ),
    "a saved trial of a dead runner is not looked for": (
        (nd_count, "saved_row", nothing),
        NOT_BOUGHT_AGAIN,
    ),
    "2 lanes work on 1 unit": ((Lane, "hold", no_hold), "a_unit_has_1_lane_at_a_time"),
    "2 lanes write 1 draft": ((nd_files, "draft_of", one_draft), "each_draft_has_a_new_name"),
    "a run without a record counts": ((nd_count, "problem_of", trusts("record")), NEVER_COUNTED),
    "a run of another model counts": ((nd_count, "problem_of", trusts("model")), NEVER_COUNTED),
    "a run with a test option counts": (
        (nd_count, "problem_of", trusts("a test option")),
        NEVER_COUNTED,
    ),
    "a run without an evaluation counts": (
        (nd_count, "problem_of", trusts("eval.json")),
        NEVER_COUNTED,
    ),
    "a repeat has the reply limit of the base": (
        (nd_repeat, "plan_of_job", options_of_the_base),
        TREATMENT,
    ),
    "a depth run has the reply limit of the first chat": (
        (nd_depth, "replace", lambda plan, **values: plan),
        TREATMENT,
    ),
    "a trial that can not be read is taken as absent": (
        (nd_count, "saved_row", saved_row_or_nothing),
        "an_unreadable_trial_stops_the_lane",
    ),
    "a run counts without the measurement rule": (
        (nd_count, "run_problem", nothing),
        NEVER_COUNTED,
    ),
    "a run with an absent token count counts": (
        (nd_count, "token_problem", nothing),
        NEVER_COUNTED,
    ),
    "a paid trial without a result is taken as absent": (
        (nd_run, "paid_trials", lambda folder: []),
        "an_unreadable_trial_stops_the_lane",
    ),
    "an exception without a message is not seen": (
        (nd_run, "exception_of", message_only),
        NEVER_COUNTED,
    ),
    "a row of an older runner is judged": (
        (nd_count, "is_old", lambda row: False),
        NOT_BOUGHT_AGAIN,
    ),
    "the log does not have the reason of a lost run": (
        (nd_count, "harbor_problem", problem_without_the_reason),
        "the_log_has_the_reason_of_a_lost_run",
    ),
    "a lane takes 3 tries": ((nd_lane, "tries_of", int), "another_number_of_tries_is_refused"),
    "the saved quota wins over the operator": (
        (Lane, "start_line", quota_of_the_log),
        "a_stop_is_never_inside_a_state_write",
    ),
    "the start line does not show the saved quota": (
        (Lane, "start_line", start_line_without_the_log),
        "the_start_line_has_both_quota_values",
    ),
    "the runner has no usable time limit": (
        (nd_lane, "RUNNER_SECONDS", 30 * 24 * 3600),
        "a_runner_has_its_time_limit",
    ),
    "a run number of another design is taken": (
        (nd_units, "RUNS", dict.fromkeys(nd_units.RUNS, range(100))),
        "a_run_number_of_another_design_is_refused",
    ),
    "a later patch is not kept": (
        (nd_units, "after_base", first_2_patches),
        "the_table_reads_each_final_state",
    ),
}
TRUE_STATE, TOTAL = "each_unit_has_its_true_state", "an_arm_total_has_the_complete_units_only"
PRICED, UNSOUND = "usd_uses_the_list_prices", "an_unsound_unit_is_a_hard_stop"
EXACT, COLD = "the_sign_test_is_exact", "the_cold_price_is_true"
FALSE_ROWS = "each_false_told_text_has_a_row"
TABLE_PLANTS: dict[str, Plant] = {
    "Sonnet has another price": (
        (nd_branches, "PRICES", prices(sonnet=(3.00, 0.30, 15.00))),
        PRICED,
    ),
    "cached input has the full price": (
        (nd_branches, "PRICES", prices(opus=(4.00, 4.00, 20.00))),
        PRICED,
    ),
    "keep costs the whole chat": ((nd_branches, "branch", cost_from_the_start), PRICED),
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
        (nd_branches, "cold_extra", cold_with_all_input),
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
    "the cold price leaves the output out": (
        (nd_branches, "cold_extra", cold_with_plain_input_only),
        COLD,
    ),
    "a message without a call has a cold price": (
        (nd_push, "cold_extra", cold_without_a_call),
        COLD,
    ),
    "a lost unit is no join partner": (
        (nd_table, "add_joins", only_whole_partners),
        "a_join_uses_the_right_other_units",
    ),
    "a join counts gained bugs only": (
        (nd_table, "join_summary", joins_by_gain),
        "the_join_total_is_true",
    ),
    "a false told text of a lost unit is left out": (
        (nd_table, "add_version_6", false_rows_of_kept_units),
        FALSE_ROWS,
    ),
    "a later lost step hides a false told text": (
        (nd_rows, "early_facts", early_facts_of_whole_units),
        FALSE_ROWS,
    ),
    "a demand or a claim counts as told": ((nd_rows, "other_message", nothing), TRUE_STATE),
    "a demand or a claim is a false told text": ((nd_push, "other_message", nothing), FALSE_ROWS),
    "a neutral nudge counts as told": ((nd_push, "TOLD_DESIGNS", (2, 3, 5, 6)), FALSE_ROWS),
    "a message is compared with the first complete": (
        (nd_push, "push_rows", push_from_the_first),
        "each_message_is_compared_with_the_state_before_it",
    ),
    "a message after a false told text is in the sums": (
        (nd_push, "push_rows", only_the_false_message),
        "a_false_told_text_is_seen",
    ),
    "a pending arm is not shown": (
        (nd_summary, "pending_summary", nothing_pending),
        "an_arm_of_a_running_unit_is_pending",
    ),
    "a small p is rounded to 0": ((nd_summary, "sign_test", rounded_p), "a_small_p_is_never_0"),
    "an absent input is an empty table": (
        (nd_table, "check_input", nothing),
        "an_absent_input_is_a_hard_stop",
    ),
    "1 pulled job is not enough": (
        (nd_table, "check_input", each_job_is_needed),
        "an_absent_input_is_a_hard_stop",
    ),
    "an absent input can not be allowed": (
        (nd_table, "table_of", table_of_checked_input),
        "an_absent_input_can_be_allowed",
    ),
    "a replay of try 1 hides a lost step in the table": (
        (nd_rows, "given_up", given_up_by_the_last_line),
        TRUE_STATE,
    ),
    "a lost push patch has the base evaluation": (
        (nd_rows, "fill_unit", unit_with_the_base_evaluation),
        TRUE_STATE,
    ),
} | RECOUNT_PLANTS

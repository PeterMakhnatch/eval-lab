import contextlib
import math
import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

from midgame._sim_fakes import patched
from mixswarm import (
    nd_branches,
    nd_count,
    nd_depth,
    nd_files,
    nd_lane,
    nd_net,
    nd_push,
    nd_records,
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
BRANCH, BRANCHES_OF, SUMMARY_OF = nd_branches.branch, nd_rows.branches_of, nd_table.summary_of
ADD_JOINS, WINS_NEEDED, DEPTH_ROW = nd_table.add_joins, nd_summary.wins_needed, nd_side.depth_row
AGENT_OPTIONS, HARBOR, PLAN_OF_BASE = nd_run.agent_options, nd_run.harbor, nd_units.plan_of_base
COLD_EXTRA, PROBLEM_OF, START_LINE = nd_branches.cold_extra, nd_count.problem_of, Lane.start_line
ADD_VERSION_6, EARLY_FACTS = nd_table.add_version_6, nd_rows.early_facts
JOIN_SUMMARY, PUSH_ROWS, SIGN_TEST = nd_table.join_summary, nd_push.push_rows, nd_summary.sign_test
PENDING, COMPARE_ARM = nd_summary.pending_summary, nd_recount.compare_arm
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


def option_of_the_command(lane: Lane, state: dict, plugin: str, design: int) -> Plan:
    return replace(PLAN_OF_BASE(lane, state, plugin, design), reply_seconds=300)


def no_hold(self: Lane, folder: str, unit: Unit) -> contextlib.AbstractContextManager[None]:
    return contextlib.nullcontext()


def one_draft(path: Path) -> Path:
    return path.with_suffix(".new")


def trusts(part: str) -> Callable[[dict | None, str], str | None]:
    def problem_of(row: dict | None, letter: str) -> str | None:
        problem = PROBLEM_OF(row, letter)
        return None if problem and part in problem else problem

    return problem_of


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


def lane_without_a_lock(command: list[str], log: Path, values: dict[str, str]) -> int:
    with patched((nd_run.os, "dup", lambda handle: os.open(os.devnull, os.O_RDONLY))):
        return HARBOR(command, log, values)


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


def branch_may_be_absent(count: nd_recount.Count, row: dict, arm: str, mine: Any) -> None:
    if arm in row["branches"]:
        COMPARE_ARM(count, row, arm, mine)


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
        (nd_count, "problem_of", trusts("test option")),
        NEVER_COUNTED,
    ),
    "a run without an evaluation counts": (
        (nd_count, "problem_of", trusts("evaluation")),
        NEVER_COUNTED,
    ),
    "a repeat has the reply limit of a constant": (
        (nd_repeat, "plan_of_base", option_of_the_command),
        TREATMENT,
    ),
    "a depth run has the reply limit of a constant": (
        (nd_depth, "plan_of_base", option_of_the_command),
        TREATMENT,
    ),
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
    "S and O have the models exchanged": (
        (nd_run, "MODELS", nd_run.MODELS | {"S": OPUS, "O": SONNET}),
        "harbor_gets_the_models",
    ),
    "harbor has no usable time limit": (
        (nd_run, "HARBOR_SECONDS", 30 * 24 * 3600),
        "harbor_has_its_time_limit",
    ),
    "harbor does not hold the lock of the lane": (
        (nd_run, "harbor", lane_without_a_lock),
        "harbor_holds_the_lock_of_the_lane",
    ),
    "a trial saved before the time limit is lost": (
        (nd_run, "finished_trials", lambda folder: []),
        "a_run_without_1_trial_has_failed",
    ),
}
TRUE_STATE, TOTAL = "each_unit_has_its_true_state", "an_arm_total_has_the_complete_units_only"
PRICED, UNSOUND = "usd_uses_the_list_prices", "an_unsound_unit_is_a_hard_stop"
EXACT, COLD = "the_sign_test_is_exact", "the_cold_price_is_true"
FALSE_ROWS = "each_false_told_text_has_a_row"
ABSENT_PART = "the_recount_sees_an_absent_part"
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
    "the recount does not see an absent unit": (
        (nd_recount, "compare_units", nothing),
        ABSENT_PART,
    ),
    "the recount does not see an absent first complete": (
        (nd_recount, "compare_partners", nothing),
        ABSENT_PART,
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

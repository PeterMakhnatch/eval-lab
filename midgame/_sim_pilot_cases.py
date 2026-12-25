import json
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from midgame import pilot, pilot_ledger, pilot_rows, spread
from midgame._sim_fakes import Result, patched
from midgame._sim_harbor import PLAN
from midgame._sim_pilot import pilot_world
from midgame._sim_pilot_world import PilotLab
from midgame.desk import Desk
from midgame.pilot_ledger import locked
from midgame.play import CHAT_FILE, START_FILE
from midgame.spread_design import SLOTS

BUG_SEED = 2


class Caught(Exception):
    pass


class FirstFound(Result):
    def require(self, step: str, invariant: str, good: bool, detail: object = "") -> None:
        if not good:
            raise Caught(f"{invariant}: {str(detail)[:4000]}")


def always_2(real: Any) -> Any:
    def row_of(*given: Any) -> dict:
        row = real(*given)
        return {**row, "attempt": min(2, row["attempt"])}

    return row_of


def lost_as_fail(real: Any) -> Any:
    def row_of(*given: Any) -> dict:
        row = real(*given)
        fail = {"graded": True, "reward": 0, "unmeasured_reason": None}
        return row if row["graded"] else {**row, **fail}

    return row_of


def forgets_start(real: Any) -> Any:
    planned = pilot.planned

    def mine_of(ledger: Any, block: int, attempt: int) -> Any:
        mine = planned(ledger, block, attempt)
        return mine if mine.claimed else replace(mine, launch="")

    def start(*given: Any) -> str:
        with patched((pilot, "planned", mine_of)):
            return real(*given)

    return start


def starts_again(real: Any) -> Any:
    def changed(ledger: Any, mine: Any, entry: dict) -> Any:
        fresh = entry["event"] == "started" and not mine.claimed
        return real(ledger, replace(mine, launch="") if fresh else mine, entry)

    return changed


def first_found(world: Callable[[Result], None], seed: int) -> str:
    try:
        world(FirstFound(seed))
    except Caught as caught:
        return str(caught)
    return "no invariant failed"


def check_bugs(result: Result) -> None:
    row_of = pilot_rows.pilot_row
    second_start = (pilot_ledger, "changed", starts_again(pilot_ledger.changed))
    bugs: tuple[tuple[Any, str, Any, str], ...] = (
        (pilot, "lost_slots", lambda rows: tuple(sorted(rows)), "only_lost_runs_run_again"),
        (pilot_rows, "pilot_row", always_2(row_of), "has the attempts"),
        (pilot_rows, "slot_of", lambda *_: None, "only_lost_runs_run_again"),
        (pilot_rows, "pilot_row", lost_as_fail(row_of), "is not closed"),
        (spread, "check_mark", lambda *_: None, "a_broken_export_has_no_result"),
        (pilot_ledger, "seal_of", lambda *_: "0", "the_command_refuses"),
        (pilot_rows, "check_traces", lambda *_: None, "has no claimed start in the ledger"),
        (pilot, "is_closed", lambda *_: True, "the_command_refuses"),
        (pilot_rows, "check_job", lambda d, m: pilot.job_file(d, m.job), "the_command_refuses"),
        (pilot, "start_job", forgets_start(pilot.start_job), "no second start"),
        (pilot, "is_stale", lambda *_: False, "a lost run got its result after the plan"),
        (pilot, "check_quiet", lambda *_: None, "a Harbor run is alive"),
    )
    for target, name, bug, wanted in bugs:
        more = (second_start,) if name == "start_job" else ()
        with patched((target, name, bug), *more):
            told = first_found(pilot_world, BUG_SEED)
        result.require("pilot.bugs", "a_planted_bug_is_caught", wanted in told, (name, told))
    result.scenarios += len(bugs)


def hurt_state(lab: PilotLab, kind: str) -> None:
    task = lab.table[lab.tasks[0]]
    state = {"keep": task["keep"][0], "restart": task["restart"]}.get(kind.split(" ")[0])
    folder = lab.home / "states-st" / (state or task["original"])
    start, config = folder / "environment" / START_FILE, folder / "task.toml"
    other = f"base/{lab.tasks[0]}:1" if state else "midgame/x:step-0"
    if kind.endswith("no folder"):
        shutil.rmtree(folder)
    elif kind.endswith("wrong step"):
        start.write_text(json.dumps({**json.loads(start.read_text()), "step": 13}))
    elif kind.endswith("no chat"):
        (folder / "environment" / CHAT_FILE).unlink()
    elif kind.endswith("late image"):
        config.write_text(config.read_text().replace(":step-0", ":step-1"))
    else:
        assert kind.endswith("wrong image"), kind
        config.write_text(f'[environment]\ndocker_image = "{other}"\n')


def state_cases(result: Result) -> None:
    for kind, words in (
        ("keep no folder", f"has no {START_FILE}"),
        ("keep wrong step", "does not start at step"),
        ("keep no chat", "has no saved chat"),
        ("keep wrong image", "does not use a snapshot image"),
        ("restart no folder", f"has no {START_FILE}"),
        ("restart wrong image", "does not use a snapshot image"),
        ("restart late image", "is no step-0 snapshot"),
        ("original no folder", f"has no {START_FILE}"),
        ("original wrong image", "does not use the original image"),
    ):
        with tempfile.TemporaryDirectory(prefix="midgame-pilot-") as raw:
            lab = PilotLab(result, Path(raw).resolve())
            lab.sure_step = kind
            hurt_state(lab, kind)
            lab.refuse(words, "open")
            lab.sure("a_refused_pilot_is_not_open", not lab.ledger.exists())
    result.scenarios += 9


def start_cases(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-pilot-") as raw:
        lab = PilotLab(result, Path(raw).resolve())
        lab.sure_step = "start"
        plain = json.loads(lab.design_path.read_text())
        name = lab.tasks[0]
        kept = lab.design_path.read_text()
        for run in plain["schedule"]:
            run["state"] = name if run["state"] == f"{name}-origin-s0" else run["state"]
        plain["tasks"][name]["original"] = name
        lab.design_path.write_text(json.dumps(plain))
        lab.refuse("needs the state", "open")
        lab.design_path.write_text(kept)
        lab.expect("open")
        lab.expect("plan", "1", "1")
        frozen = lab.experiment / "plan.md"
        frozen.write_text(PLAN.replace("Text", "New text"))
        lab.refuse("the freeze check fails", "start", "1", "1")
        frozen.write_text(PLAN)
        launch = lab.expect("start", "1", "1")
        frozen.write_text(PLAN.replace("Text", "New text"))
        lab.refuse_launch("the freeze check fails", launch)
        frozen.write_text(PLAN)
        lab.refuse_launch("is void, nothing starts", "")
        with patched((pilot, "AT_ONCE", 4)):
            lab.refuse_launch("the job is not the one of its plan", launch)
        lab.sure("the_launch_starts", lab.start(launch) == "")
        kept = lab.text()
        lab.ledger.unlink()
        lab.refuse("has no claimed start in the ledger", "open")
        lab.ledger.write_text(kept)
        lab.expect("withdraw", "1", "1")
        hurt_state(lab, "keep no chat")
        lab.refuse("has no saved chat", "start", "1", "1")
    result.scenarios += 1


def lose_last(lab: PilotLab) -> None:
    lab.sure_step, lab.fault_rate = "late", 0.0
    lab.expect("open")
    lab.expect("plan", "1", "1")
    told = lab.start(lab.expect("start", "1", "1"))
    lab.sure("the_first_launch_starts", told == "", told)
    lab.play_trials(lab.job(1, 1), 0.0, SLOTS - 1)
    lab.expect("dead", "1", "1")
    lab.expect("plan", "1", "2")
    lab.sure("1_run_is_lost", lab.expect("next") == "start 1 2")


def grade_last(lab: PilotLab) -> None:
    job = json.loads(lab.job(1, 1).read_text())
    state = Path(job["tasks"][-1]["path"])
    lab.trial(lab.folder(1, 1), state, job["agents"][0], 0.0)


def start_with(lab: PilotLab, desk: Desk) -> tuple[str, str]:
    with locked(desk.work):
        try:
            return pilot.start_job(pilot.read_design(desk, lab.design_path), 1, 2), ""
        except ValueError as error:
            return "", str(error)


def kept_desk(result: Result, late_claim: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-pilot-") as raw:
        lab = PilotLab(result, Path(raw).resolve())
        lose_last(lab)
        desk, words = Desk(lab.home, lab.experiment), "a lost run got its result after the plan"
        kept = pilot.read_design(desk, lab.design_path)
        lab.sure("the_desk_has_read_the_job", pilot.next_step(kept) == ("start", 1, 2))
        launch, told = start_with(lab, desk)
        lab.sure("a_repeat_starts", launch and not told, told)
        told = lab.start(launch, crash=True, desk=desk)
        lab.sure("a_launcher_can_stop", told == "the launcher stopped", told)
        lab.expect("withdraw", "1", "2")
        if late_claim:
            launch, told = start_with(lab, desk)
            lab.sure("a_repeat_starts_again", launch and not told, told)
            grade_last(lab)
            told = lab.start(launch, desk=desk)
            lab.sure("a_kept_desk_claims_no_graded_run", words in told, told)
            lab.expect("withdraw", "1", "2")
        else:
            grade_last(lab)
        launch, told = start_with(lab, desk)
        lab.sure("a_kept_desk_starts_no_graded_run", not launch and words in told, told)
        lab.sure("no_run_is_bought_twice", not lab.launched["st-pilot-b1-a2"], lab.launched)
        lab.sure("the_stale_plan_is_told", lab.expect("next") == "plan 1 2")


def late_claim_case(result: Result) -> None:
    kept_desk(result, True)
    result.scenarios += 1


def late_start_case(result: Result) -> None:
    kept_desk(result, False)
    result.scenarios += 1


def short_run_case(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-pilot-") as raw:
        lab = PilotLab(result, Path(raw).resolve())
        lab.sure_step, lab.fault_rate = "short", 0.0
        lab.expect("open")
        lab.expect("plan", "1", "1")
        told = lab.start(lab.expect("start", "1", "1"), crash=True)
        lab.sure("a_launcher_can_stop", told == "the launcher stopped", told)
        lab.during = lambda: lab.play_trials(lab.job(1, 1), 0.0, 3)
        lab.refuse("a dead job needs the word dead", "withdraw", "1", "1")
        lab.sure("harbor_ran_during_the_look", lab.during is None and lab.folder(1, 1).is_dir())
        lab.sure("the_short_run_is_told", lab.expect("next") == "wait 1 1")
        folder = lab.folder(1, 1)
        lab.now = 599 + max(path.lstat().st_mtime for path in (folder, *folder.rglob("*")))
        lab.refuse("a file changed less than 10 minutes ago", "dead", "1", "1")
        lab.now += 1
        lab.expect("dead", "1", "1")
        lab.sure("the_pilot_goes_on", lab.expect("next") == "plan 1 2")
        lab.expect("plan", "1", "2")
        told = lab.start(lab.expect("start", "1", "2"))
        lab.sure("the_repeat_starts", told == "", told)
        lab.check_job(1, 2)
        lab.sure("3_grades_stay", len(lab.true_lost(1, 1)) == SLOTS - 3)
    result.scenarios += 1


def only_first(real: Any) -> Any:
    seen: list[str] = []

    def look(mine_of: Any, mine: Any) -> None:
        seen.append(mine.job)
        if len(seen) == 1:
            real(mine_of, mine)

    return look


def check_case_bugs(result: Result) -> None:
    bugs: tuple[tuple[str, Any, Callable[[Result], None], str], ...] = (
        ("new_desk", lambda desk: desk, late_claim_case, "a_kept_desk_claims_no_graded_run"),
        ("new_desk", lambda desk: desk, late_start_case, "a_kept_desk_starts_no_graded_run"),
        ("refuse_folder", only_first(pilot.refuse_folder), short_run_case, "the_command_refuses"),
    )
    for name, bug, case, wanted in bugs:
        with patched((pilot, name, bug)):
            told = first_found(case, result.seed)
        result.require("pilot.bugs", "a_planted_bug_is_caught", wanted in told, (name, told))
    result.scenarios += len(bugs)


def late_case(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-pilot-") as raw:
        lab = PilotLab(result, Path(raw).resolve())
        lose_last(lab)
        grade_last(lab)
        lab.refuse("a lost run got its result after the plan", "start", "1", "2")
        code, _, err = lab.run("plan", "1", "2")
        lab.sure("a_graded_run_stays", code == 1 and "a graded run has no repeat" in err, err)
        lab.sure("the_next_block_follows", lab.expect("next") == "plan 2 1")
        lab.sure("84_trials_are_paid", len(lab.trials(1, 1)) == SLOTS)
    result.scenarios += 1


def process_case(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-pilot-") as raw:
        home, proc = Path(raw).resolve() / "home", Path(raw).resolve() / "proc"
        told = ""
        with patched((pilot, "PROCESSES", proc)):
            try:
                pilot.live_runs(home)
            except ValueError as error:
                told = str(error)
            result.require("pilot.alive", "no_sight_is_refused", "cannot be seen" in told, told)
            (proc / "self").mkdir(parents=True)
            none = pilot.live_runs(home)
            (proc / "77").mkdir()
            words = ("harbor", "run", "-c", f"{home}/st-pilot-b1-a1.json", "")
            (proc / "77" / "cmdline").write_text("\0".join(words))
            found = pilot.live_runs(home)
        good = none == [] and found == ["st-pilot-b1-a1"]
        result.require("pilot.alive", "a_live_run_is_seen", good, (none, found))
    result.scenarios += 1


def pilot_cases(result: Result) -> None:
    late_case(result)
    late_claim_case(result)
    late_start_case(result)
    short_run_case(result)
    check_case_bugs(result)
    process_case(result)
    state_cases(result)
    start_cases(result)
    check_bugs(result)

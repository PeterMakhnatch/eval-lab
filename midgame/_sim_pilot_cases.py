import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from midgame import pilot, pilot_ledger, pilot_rows, spread
from midgame._sim_fakes import Result, patched
from midgame._sim_harbor import PLAN
from midgame._sim_pilot import pilot_world
from midgame._sim_pilot_world import PilotLab
from midgame.play import CHAT_FILE, START_FILE

BUG_SEED = 2


class Caught(Exception):
    pass


class FirstFound(Result):
    def require(self, step: str, invariant: str, good: bool, detail: object = "") -> None:
        if not good:
            raise Caught(f"{invariant}: {str(detail)[:200]}")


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


def check_bugs(result: Result) -> None:
    row_of = pilot_rows.pilot_row
    bugs: tuple[tuple[Any, str, Any, str], ...] = (
        (pilot, "lost_slots", lambda rows: tuple(sorted(rows)), "only_lost_runs_run_again"),
        (pilot_rows, "pilot_row", always_2(row_of), "has the attempts"),
        (pilot_rows, "slot_of", lambda *_: None, "only_lost_runs_run_again"),
        (pilot_rows, "pilot_row", lost_as_fail(row_of), "is not closed"),
        (spread, "check_mark", lambda *_: None, "a_broken_export_has_no_result"),
        (pilot_ledger, "seal_of", lambda *_: "0", "the_command_refuses"),
        (pilot_rows, "check_traces", lambda *_: None, "has no start in the ledger"),
        (pilot, "is_closed", lambda *_: True, "the_command_refuses"),
        (pilot, "check_job", lambda desk, mine: pilot.job_file(desk, mine.job), "the_command"),
    )
    for target, name, bug, wanted in bugs:
        told = "no invariant failed"
        with patched((target, name, bug)):
            try:
                pilot_world(FirstFound(BUG_SEED))
            except Caught as caught:
                told = str(caught)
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
        hurt_state(lab, "keep no chat")
        lab.refuse("has no saved chat", "start", "1", "1")
        lab.ledger.unlink()
        lab.refuse("a pilot ran here before", "open")
    result.scenarios += 1


def pilot_cases(result: Result) -> None:
    state_cases(result)
    start_cases(result)
    check_bugs(result)

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from midgame.desk import Desk
from midgame.export import Run, job_ended, refuse_free_text, refuse_private, scan, trial_config
from midgame.export_mark import mark_of, write_mark
from midgame.pilot_ledger import LEDGER, Attempt, Ledger, digest, read_ledger
from midgame.points import write_whole
from midgame.runs import dig, text_of
from midgame.settings import RECORD_KEY
from midgame.spread_design import (
    ATTEMPTS_MAX,
    BLOCKS,
    PASSES_KEY,
    SLOTS,
    Place,
    check_design,
    read_lines,
    read_pilot,
    read_strict,
    refuse,
)

SLOT_FOLDER = "pilot-slots"
EXPORT = "export-pilot.jsonl"
Rows = dict[int, dict]


@dataclass(frozen=True)
class Pilot:
    desk: Desk
    frozen: bytes
    design: dict
    plan: dict[Place, dict]

    @property
    def path(self) -> Path:
        return self.desk.work / LEDGER

    @property
    def ledger(self) -> Ledger:
        ledger = read_ledger(self.path)
        same = digest(self.frozen) == ledger.design_sha256
        refuse(same, "the design file is not the one of the ledger: its SHA-256 differs")
        check_traces(self.desk, ledger)
        return ledger


def read_design(desk: Desk, path: Path) -> Pilot:
    frozen = path.read_bytes()
    design = read_strict(frozen.decode("utf-8"))
    plan = check_design(design)
    assert isinstance(design, dict)
    return Pilot(desk, frozen, design, plan)


def job_file(desk: Desk, job: str) -> Path:
    return desk.home / f"{job}.json"


def slot_path(desk: Desk, block: int, attempt: int, slot: int, state: str) -> Path:
    return desk.home / SLOT_FOLDER / f"b{block}-a{attempt}" / f"s{slot:02d}" / state


def check_traces(desk: Desk, ledger: Ledger) -> None:
    for folder in scan(desk.home / "jobs"):
        if folder.name.startswith("st-pilot-"):
            mine = ledger.named(folder.name)
            good = mine is not None and mine.claimed
            refuse(good, f"the job folder {folder.name} has no claimed start in the ledger")
    for path in scan(desk.home):
        if path.name.startswith("st-pilot-") and path.name.endswith(".json"):
            mine = ledger.named(path.stem)
            good = mine is not None and mine.claimed
            refuse(good, f"the job file {path.name} has no claimed start in the ledger")


def check_job(desk: Desk, mine: Attempt) -> Path:
    path = job_file(desk, mine.job)
    same = path.exists() and digest(path.read_bytes()) == mine.job_sha256
    refuse(same, f"the job file {path.name} is not the one of the ledger")
    return path


def ended(desk: Desk, mine: Attempt) -> bool:
    if not mine.claimed or mine.dead:
        return mine.dead
    path, exists = job_file(desk, mine.job), (desk.home / "jobs" / mine.job).exists()
    return (path.exists() or exists) and job_ended(check_job(desk, mine))


def slot_of(run: Run, places: dict[str, int]) -> int | None:
    if run.path is None:
        return None
    path = text_of(dig(trial_config(run.path)[0], "task", "path"))
    if path not in places:
        raise ValueError(f"{run.row['job']}/{run.path.name} belongs to no slot of the block")
    return places[path]


def pilot_row(pilot: Pilot, mine: Attempt, slot: int, row: dict) -> dict:
    run, reward = pilot.plan[mine.block, slot], row["reward"]
    for key in ("task", "state", "move"):
        text = f"{mine.job}, slot {slot}: {key} is {row[key]!r}, the design has {run[key]!r}"
        refuse(row[key] == run[key], text)
    if reward is not None and not 0 <= reward <= 1:
        reason = row["unmeasured_reason"] or "reward_invalid"
        row = {**row, "reward": None, "graded": False, "unmeasured_reason": reason}
    family = pilot.design["tasks"][run["task"]]["family"]
    place = {"block": mine.block, "slot": slot, "attempt": mine.attempt}
    return {**row, **place, "family": family, "start": run["start"]}


def attempt_rows(pilot: Pilot, ledger: Ledger, mine: Attempt) -> Rows:
    desk, found = pilot.desk, {}
    refuse(mine.claimed, f"{mine.job} has no claimed start in the ledger")
    path, places = check_job(desk, mine), {}
    for slot in mine.slots:
        state = pilot.plan[mine.block, slot]["state"]
        places[str(slot_path(desk, mine.block, mine.attempt, slot, state))] = slot
    lost = []
    for run in desk.runs(path, ledger.dead):
        slot = slot_of(run, places)
        if slot is None:
            lost.append(run.row)
            continue
        refuse(slot not in found, f"{mine.job} has 2 trials of slot {slot}")
        found[slot] = pilot_row(pilot, mine, slot, run.row)
    for slot in [slot for slot in mine.slots if slot not in found]:
        run = pilot.plan[mine.block, slot]
        row = next(r for r in lost if (r["state"], r["move"]) == (run["state"], run["move"]))
        lost.remove(row)
        found[slot] = pilot_row(pilot, mine, slot, row)
    assert not lost and set(found) == set(mine.slots)
    return found


def lost_slots(rows: Rows) -> tuple[int, ...]:
    return tuple(sorted(slot for slot, row in rows.items() if not row["graded"]))


def block_rows(
    pilot: Pilot, ledger: Ledger, block: int, before: int = ATTEMPTS_MAX + 1
) -> list[Rows]:
    everything: list[Rows] = []
    for mine in ledger.of(block)[: before - 1]:
        if everything:
            lost = lost_slots(everything[-1])
            wrong = sorted(set(lost) ^ set(mine.slots))
            text = f"{mine.job} does not repeat the lost runs of the attempt before it"
            refuse(not wrong, f"{text}: slots {wrong[:5]}")
        everything.append(attempt_rows(pilot, ledger, mine))
    return everything


def is_closed(ledger: Ledger, block: int, rows: list[Rows]) -> bool:
    assert len(rows) == len(ledger.of(block)) <= ATTEMPTS_MAX
    return bool(rows) and (len(rows) == ATTEMPTS_MAX or not lost_slots(rows[-1]))


def read_passes(path: Path, design: dict) -> dict[str, bool]:
    told = read_strict(path.read_text(encoding="utf-8"))
    keeps = {state for task in design["tasks"].values() for state in task["keep"]}
    if not isinstance(told, dict) or set(told) != keeps:
        raise ValueError(f"{path.name} does not name each KEEP state of the design and no other")
    wrong = sorted(state for state, value in told.items() if type(value) is not bool)
    refuse(not wrong, f"{path.name} needs true or false for {', '.join(wrong)}")
    return told


def pilot_rows(pilot: Pilot) -> list[dict]:
    ledger, rows = pilot.ledger, []
    for block in range(1, BLOCKS + 1):
        for mine in ledger.of(block):
            refuse(ended(pilot.desk, mine), f"not finished: {mine.job}")
        found = block_rows(pilot, ledger, block)
        closed = is_closed(ledger, block, found)
        refuse(closed, f"block {block} is not closed: runs or repeats are missing")
        rows += [part[slot] for part in found for slot in sorted(part)]
    assert len(rows) >= BLOCKS * SLOTS
    return rows


def export_pilot(pilot: Pilot, passes: Path | None, names: tuple[str, ...]) -> Path:
    path = pilot.desk.work / EXPORT
    mark_of(path).unlink(missing_ok=True)
    rows, settings = pilot_rows(pilot), pilot.desk.settings
    if passes is not None:
        told = read_passes(passes, pilot.design)
        keeps = [row for row in rows if row["move"] == "keep"]
        for row in keeps:
            row[PASSES_KEY] = told[row["state"]]
    refuse_free_text(rows)
    rows = [row | {RECORD_KEY: settings} for row in rows] if settings else rows
    text = "".join(json.dumps(row) + "\n" for row in rows)
    refuse_private(text, (Path.home().name, *names))
    read_pilot(pilot.design, read_lines(text.encode()))
    write_whole(path, text)
    write_mark(path, pilot.frozen, pilot.path)
    lost = BLOCKS * SLOTS - sum(1 for row in rows if row["graded"])
    print(f"{path.name}: {len(rows)} rows, {lost} unresolved runs", file=sys.stderr)
    return path

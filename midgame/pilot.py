import argparse
import json
import sys
from pathlib import Path

from midgame import freeze
from midgame.desk import Desk, new_job
from midgame.export import scan
from midgame.pilot_ledger import LEDGER, Attempt, Ledger, add_entry, digest, job_name, locked
from midgame.pilot_rows import (
    Pilot,
    block_rows,
    check_job,
    check_traces,
    ended,
    export_pilot,
    is_closed,
    job_file,
    lost_slots,
    read_design,
    slot_path,
)
from midgame.play import CHAT_FILE, START_FILE
from midgame.points import IMAGE_LINE
from midgame.settings import RECORD_KEY
from midgame.spread_design import ATTEMPTS_MAX, BLOCKS, SLOTS, read_strict, refuse

OWN_IMAGE = "midgame/"


def image_of(folder: Path) -> str:
    found = IMAGE_LINE.findall((folder / "task.toml").read_text(encoding="utf-8"))
    refuse(len(found) == 1, f"{folder.name} does not name exactly 1 image")
    return found[0].split('"')[1]


def check_state(desk: Desk, task: str, state: str, start: str) -> None:
    folder, step = desk.states / state, int(state.rsplit("-s", 1)[1])
    path = folder / "environment" / START_FILE
    refuse(path.is_file(), f"the state {state} has no {START_FILE} in {desk.states.name}")
    told = read_strict(path.read_text(encoding="utf-8"))
    count = told.get("next_input_tokens") if isinstance(told, dict) else None
    good = isinstance(told, dict) and told.get("step") == step
    refuse(good, f"the state {state} does not start at step {step}")
    if step:
        whole = type(count) is int and count > 0 and (folder / "environment" / CHAT_FILE).is_file()
        refuse(whole, f"the state {state} has no saved chat")
    image, base = image_of(folder), image_of(desk.task(task))
    if start == "original":
        refuse(image == base, f"the state {state} does not use the original image of its task")
        return
    refuse(image.startswith(OWN_IMAGE), f"the state {state} does not use a snapshot image")
    refuse(step > 0 or image.endswith(":step-0"), f"the state {state} is no step-0 snapshot")


def check_states(pilot: Pilot) -> None:
    for name, task in pilot.design["tasks"].items():
        plain = task["original"] != name
        refuse(plain, f"{name}: the original-image run needs the state {name}-origin-s0")
        for state in (*task["keep"], task["restart"]):
            check_state(pilot.desk, name, state, "snapshot")
        check_state(pilot.desk, name, task["original"], "original")


def open_pilot(pilot: Pilot) -> Ledger:
    desk = pilot.desk
    refuse(not pilot.path.exists(), f"{LEDGER} exists: the pilot is open already")
    check_traces(desk, Ledger(pilot.path))
    left = [path.name for path in scan(desk.home) if path.name.startswith("st-pilot-")]
    refuse(not left, f"a pilot ran here before: {left[:1]} has no ledger")
    check_states(pilot)
    names = sorted(pilot.design["tasks"])
    if (desk.work / "tasks.json").exists():
        known = set(desk.read("tasks")["tasks"])
        refuse(set(names) <= known, "tasks.json does not name each task of the design")
    else:
        settings = desk.settings
        desk.write("tasks", {"tasks": names} | ({RECORD_KEY: settings} if settings else {}))
    return add_entry(pilot.path, {"event": "open", "design_sha256": digest(pilot.frozen)})


def slots_of(pilot: Pilot, ledger: Ledger, block: int, attempt: int) -> tuple[int, ...]:
    known, name = ledger.of(block), job_name(block, attempt)
    refuse(attempt <= ATTEMPTS_MAX, f"{name}: a run has at most {ATTEMPTS_MAX} attempts")
    refuse(len(known) < attempt, f"{name} is planned already")
    refuse(len(known) == attempt - 1, f"{name}: the attempt before it is not planned")
    if attempt == 1:
        if block > 1:
            before = ledger.of(block - 1)
            done = bool(before) and all(ended(pilot.desk, mine) for mine in before)
            done = done and is_closed(ledger, block - 1, block_rows(pilot, ledger, block - 1))
            refuse(done, f"{name}: block {block - 1} is not closed")
        return tuple(range(1, SLOTS + 1))
    refuse(ended(pilot.desk, known[-1]), f"not finished: {known[-1].job}")
    lost = lost_slots(block_rows(pilot, ledger, block)[-1])
    refuse(bool(lost), f"{name}: each run of block {block} is graded, a graded run has no repeat")
    return lost


def link_slots(pilot: Pilot, block: int, attempt: int, slots: tuple[int, ...]) -> list[Path]:
    paths = []
    for slot in slots:
        state = pilot.plan[block, slot]["state"]
        path, target = slot_path(pilot.desk, block, attempt, slot, state), pilot.desk.states / state
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_symlink():
            path.symlink_to(target)
        refuse(path.readlink() == target, f"{path} is not the link to {state}")
        paths.append(path)
    return paths


def plan_job(
    pilot: Pilot, block: int, attempt: int, slots: tuple[int, ...] | None = None
) -> Attempt:
    assert 1 <= block <= BLOCKS and attempt >= 1
    ledger, name = pilot.ledger, job_name(block, attempt)
    wanted = slots_of(pilot, ledger, block, attempt)
    if slots is not None and slots != wanted:
        graded = sorted(set(slots) - set(wanted))
        text = f"{name}: slots {graded[:5]} are graded, a graded run has no repeat"
        refuse(not graded, text)
        raise ValueError(f"{name}: slots {sorted(set(wanted) - set(slots))[:5]} are lost too")
    check_states(pilot)
    paths = link_slots(pilot, block, attempt, wanted)
    path = job_file(pilot.desk, name)
    if path.exists():
        print(f"{path.name}: left by an interrupted plan, made again", file=sys.stderr)
        path.unlink()
    agent = pilot.desk.agents("keep")
    made = new_job(pilot.desk, name.removeprefix("st-"), paths, agent, 1)
    assert made == path and len(json.loads(path.read_text(encoding="utf-8"))["tasks"]) == len(paths)
    entry: dict = {"event": "planned", "job": name, "block": block, "attempt": attempt}
    entry |= {"slots": list(wanted), "job_sha256": digest(path.read_bytes())}
    return add_entry(pilot.path, entry).attempts[block, attempt]


def planned(ledger: Ledger, block: int, attempt: int) -> Attempt:
    mine = ledger.attempts.get((block, attempt))
    if mine is None:
        raise ValueError(f"{job_name(block, attempt)} is not planned")
    return mine


def start_job(pilot: Pilot, block: int, attempt: int) -> Path:
    mine = planned(pilot.ledger, block, attempt)
    refuse(not mine.started, f"{mine.job} has a start in the ledger already, no second start")
    path = check_job(pilot.desk, mine)
    problems = freeze.check(pilot.desk.experiment)
    refuse(not problems, f"the freeze check fails: {'; '.join(problems)}")
    pilot.desk.check_agents(path)
    check_states(pilot)
    add_entry(pilot.path, {"event": "started", "job": mine.job})
    return path


def job_folder(pilot: Pilot, mine: Attempt) -> Path:
    return pilot.desk.home / "jobs" / mine.job


def withdraw(pilot: Pilot, block: int, attempt: int) -> None:
    mine = planned(pilot.ledger, block, attempt)
    exists = job_folder(pilot, mine).exists()
    refuse(not exists, f"{mine.job} has a job folder: it ran, a dead job needs the word dead")
    add_entry(pilot.path, {"event": "withdrawn", "job": mine.job})


def declare_dead(pilot: Pilot, block: int, attempt: int) -> None:
    mine = planned(pilot.ledger, block, attempt)
    exists = job_folder(pilot, mine).is_dir()
    refuse(exists, f"{mine.job} has no job folder: it never ran, withdraw it")
    refuse(not ended(pilot.desk, mine), f"{mine.job} has ended, it is not dead")
    add_entry(pilot.path, {"event": "ended", "job": mine.job})


def next_step(pilot: Pilot) -> tuple[str, int, int]:
    ledger = pilot.ledger
    for block in range(1, BLOCKS + 1):
        known = ledger.of(block)
        if not known:
            return "plan", block, 1
        last = known[-1]
        if not last.started:
            return "start", block, last.attempt
        if not ended(pilot.desk, last):
            return "wait", block, last.attempt
        if block < BLOCKS and ledger.of(block + 1):
            continue
        if not is_closed(ledger, block, block_rows(pilot, ledger, block)):
            return "plan", block, last.attempt + 1
    return "export", BLOCKS, len(ledger.of(BLOCKS))


def act(args: argparse.Namespace) -> int:
    desk = Desk(args.home.resolve(), args.experiment.resolve())
    pilot, command = read_design(desk, args.design), args.command
    with locked(desk.work):
        if command == "open":
            open_pilot(pilot)
            print(f"open: {len(pilot.plan)} planned runs in {BLOCKS} blocks")
        elif command == "plan":
            mine = plan_job(pilot, args.block, args.attempt)
            print(f"{job_file(desk, mine.job)}: {len(mine.slots)} runs")
        elif command == "start":
            print(start_job(pilot, args.block, args.attempt))
        elif command == "withdraw":
            withdraw(pilot, args.block, args.attempt)
        elif command == "dead":
            declare_dead(pilot, args.block, args.attempt)
        elif command == "next":
            print(*next_step(pilot))
        else:
            assert command == "export", command
            print(export_pilot(pilot, args.passes, tuple(args.forbid)))
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python -m midgame.pilot")
    top.add_argument("--home", type=Path, default=Path("/root/midgame"))
    top.add_argument("--experiment", type=Path, required=True, help="folder with frozen.json")
    top.add_argument("--design", type=Path, required=True, help="the file of spread design")
    commands = top.add_subparsers(dest="command", required=True)
    commands.add_parser("open", help="check the states and open the ledger of this design")
    for name, text in (
        ("plan", "write the job file and the ledger line of 1 attempt of 1 block"),
        ("start", "write the start into the ledger, then print the job file to start 1 time"),
        ("withdraw", "take a start back that made no job folder"),
        ("dead", "declare that a job died: the runs without a result are lost"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("block", type=int, choices=range(1, BLOCKS + 1))
        command.add_argument("attempt", type=int, choices=range(1, ATTEMPTS_MAX + 1))
    commands.add_parser("next", help="print the next step: plan, start, wait or export")
    rows = commands.add_parser("export", help="write the rows for spread check and their mark")
    rows.add_argument("--passes", type=Path, help="JSON: KEEP state to true or false")
    rows.add_argument("--forbid", nargs="+", default=[], help="more names that must not occur")
    return top


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    try:
        return act(args)
    except (OSError, ValueError, KeyError, RecursionError) as error:
        print(f"pilot: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

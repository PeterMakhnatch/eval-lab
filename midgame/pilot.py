import argparse
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from time import time as clock

from midgame import freeze
from midgame.desk import AT_ONCE, Desk, new_job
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
from midgame.points import IMAGE_LINE, job_text
from midgame.screen_server import Places, Server, ServerError
from midgame.settings import RECORD_KEY
from midgame.spread_design import ATTEMPTS_MAX, BLOCKS, SLOTS, read_strict, refuse

OWN_IMAGE = "midgame/"
PROCESSES = Path("/proc")
SETTLED_SEC, FILES_MAX = 600, 100_000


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
    check_states(pilot)
    names = sorted(pilot.design["tasks"])
    if (desk.work / "tasks.json").exists():
        known = set(desk.read("tasks")["tasks"])
        refuse(set(names) <= known, "tasks.json does not name each task of the design")
    else:
        settings = desk.settings
        desk.write("tasks", {"tasks": names} | ({RECORD_KEY: settings} if settings else {}))
    return add_entry(pilot.path, {"event": "open", "design_sha256": digest(pilot.frozen)})


def lost_before(pilot: Pilot, ledger: Ledger, block: int, attempt: int) -> tuple[int, ...]:
    assert attempt > 1
    earlier = ledger.of(block)[attempt - 2]
    refuse(ended(pilot.desk, earlier), f"not finished: {earlier.job}")
    return lost_slots(block_rows(pilot, ledger, block, attempt)[-1])


def is_stale(pilot: Pilot, ledger: Ledger, mine: Attempt) -> bool:
    if mine.attempt == 1:
        return False
    return lost_before(pilot, ledger, mine.block, mine.attempt) != mine.slots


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
    lost = lost_before(pilot, ledger, block, attempt)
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


def job_digest(pilot: Pilot, name: str, paths: list[Path]) -> str:
    agents = pilot.desk.agents("keep")
    text = job_text(pilot.desk.home, name, paths, agents, runs=1, at_once=AT_ONCE)
    return digest(text.encode())


def drop_stale(pilot: Pilot, block: int, attempt: int) -> None:
    ledger = pilot.ledger
    mine = ledger.attempts.get((block, attempt))
    if mine is None or mine.launch or not is_stale(pilot, ledger, mine):
        return
    print(f"{mine.job}: its lost runs changed, the old plan is dropped", file=sys.stderr)
    add_entry(pilot.path, {"event": "dropped", "job": mine.job})


def plan_job(pilot: Pilot, block: int, attempt: int) -> Attempt:
    assert 1 <= block <= BLOCKS and attempt >= 1
    drop_stale(pilot, block, attempt)
    ledger, name = pilot.ledger, job_name(block, attempt)
    wanted = slots_of(pilot, ledger, block, attempt)
    check_states(pilot)
    paths = link_slots(pilot, block, attempt, wanted)
    entry: dict = {"event": "planned", "job": name, "block": block, "attempt": attempt}
    entry |= {"slots": list(wanted), "job_sha256": job_digest(pilot, name, paths)}
    return add_entry(pilot.path, entry).attempts[block, attempt]


def planned(ledger: Ledger, block: int, attempt: int) -> Attempt:
    mine = ledger.attempts.get((block, attempt))
    if mine is None:
        raise ValueError(f"{job_name(block, attempt)} is not planned")
    return mine


def check_ready(pilot: Pilot, ledger: Ledger, mine: Attempt) -> list[Path]:
    way = "withdraw it, then plan it again" if mine.launch else "plan it again"
    stale = is_stale(pilot, ledger, mine)
    refuse(not stale, f"{mine.job}: a lost run got its result after the plan: {way}")
    problems = freeze.check(pilot.desk.experiment)
    refuse(not problems, f"the freeze check fails: {'; '.join(problems)}")
    check_states(pilot)
    paths = link_slots(pilot, mine.block, mine.attempt, mine.slots)
    same = job_digest(pilot, mine.job, paths) == mine.job_sha256
    refuse(same, f"{mine.job}: the job is not the one of its plan: its SHA-256 differs")
    return paths


def new_desk(desk: Desk) -> Desk:
    return Desk(desk.home, desk.experiment)


def start_job(pilot: Pilot, block: int, attempt: int) -> str:
    pilot = replace(pilot, desk=new_desk(pilot.desk))
    ledger = pilot.ledger
    mine = planned(ledger, block, attempt)
    refuse(not mine.launch, f"{mine.job} has a start in the ledger already, no second start")
    check_ready(pilot, ledger, mine)
    launch = ledger.next_launch(mine.job)
    add_entry(pilot.path, {"event": "started", "job": mine.job, "launch": launch})
    return launch


def claim_launch(desk: Desk, design: Path, launch: str, starter: Callable[[Path], None]) -> Path:
    with locked(desk.work):
        desk = new_desk(desk)
        pilot = read_design(desk, design)
        ledger = pilot.ledger
        mine = next((one for one in ledger.attempts.values() if one.launch == launch), None)
        if not launch or mine is None:
            raise ValueError(f"the launch {launch} is void, nothing starts")
        refuse(not mine.claimed, f"the launch {launch} is claimed already, nothing starts")
        refuse(not job_folder(pilot, mine).exists(), f"{mine.job} has a job folder already")
        paths = check_ready(pilot, ledger, mine)
        add_entry(pilot.path, {"event": "claimed", "job": mine.job, "launch": launch})
        agents = desk.agents("keep")
        path = new_job(desk, mine.job.removeprefix("st-"), paths, agents, 1)
        assert path == check_job(desk, mine)
        starter(path)
    return path


def job_folder(pilot: Pilot, mine: Attempt) -> Path:
    return pilot.desk.home / "jobs" / mine.job


def live_runs(home: Path) -> list[str]:
    seen = (PROCESSES / "self").exists()
    refuse(seen, f"{PROCESSES} is not there: live Harbor runs cannot be seen on this computer")
    try:
        return Server(Places(str(home), ""), str(PROCESSES)).harbor_runs()
    except ServerError as error:
        raise ValueError(str(error)) from error


def last_change(folder: Path) -> float:
    newest = folder.stat().st_mtime
    for number, path in enumerate(folder.rglob("*"), 1):
        refuse(number <= FILES_MAX, f"{folder.name} has more than {FILES_MAX} files")
        newest = max(newest, path.lstat().st_mtime)
    return newest


def check_quiet(pilot: Pilot, mine: Attempt) -> None:
    alive = live_runs(pilot.desk.home)
    refuse(not alive, f"{mine.job} is not settled: a Harbor run is alive: {', '.join(alive)}")


def refuse_folder(pilot: Pilot, mine: Attempt) -> None:
    exists = job_folder(pilot, mine).exists()
    refuse(not exists, f"{mine.job} has a job folder: it ran, a dead job needs the word dead")


def withdraw(pilot: Pilot, block: int, attempt: int) -> None:
    mine = planned(pilot.ledger, block, attempt)
    refuse(bool(mine.launch), f"{mine.job} has no start in the ledger")
    refuse_folder(pilot, mine)
    if mine.claimed:
        check_quiet(pilot, mine)
        refuse_folder(pilot, mine)
        job_file(pilot.desk, mine.job).unlink(missing_ok=True)
    add_entry(pilot.path, {"event": "withdrawn", "job": mine.job, "launch": mine.launch})


def declare_dead(pilot: Pilot, block: int, attempt: int) -> None:
    mine = planned(pilot.ledger, block, attempt)
    folder = job_folder(pilot, mine)
    refuse(folder.is_dir(), f"{mine.job} has no job folder: it never ran, withdraw it")
    refuse(not ended(pilot.desk, mine), f"{mine.job} has ended, it is not dead")
    check_quiet(pilot, mine)
    quiet = clock() - last_change(folder)
    text = f"{mine.job} is not settled: a file changed less than {SETTLED_SEC // 60} minutes ago"
    refuse(quiet >= SETTLED_SEC, text)
    add_entry(pilot.path, {"event": "ended", "job": mine.job})


def next_step(pilot: Pilot) -> tuple[str, int, int]:
    ledger = pilot.ledger
    for block in range(1, BLOCKS + 1):
        known = ledger.of(block)
        if not known:
            return "plan", block, 1
        last = known[-1]
        if not last.launch:
            word = "plan" if is_stale(pilot, ledger, last) else "start"
            return word, block, last.attempt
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
            print(f"{mine.job}: {len(mine.slots)} runs")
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
        (
            "plan",
            "write the ledger line of 1 attempt of 1 block, or replace a repeat that is stale",
        ),
        (
            "start",
            "write the start into the ledger, then print the launch that 1 launcher can claim",
        ),
        ("withdraw", "make a launch void that made no job folder"),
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

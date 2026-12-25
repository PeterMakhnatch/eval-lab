import contextlib
import fcntl
import hashlib
import json
from collections import Counter
from collections.abc import Generator
from dataclasses import dataclass, field, replace
from pathlib import Path

from midgame.points import write_whole
from midgame.spread_design import ATTEMPTS_MAX, BLOCKS, SLOTS, read_strict, refuse

LEDGER = "pilot-ledger.jsonl"
SEAL = "seal"
KEYS = {
    "open": {"design_sha256"},
    "planned": {"job", "block", "attempt", "slots", "job_sha256"},
    "dropped": {"job"},
    "started": {"job", "launch"},
    "claimed": {"job", "launch"},
    "withdrawn": {"job", "launch"},
    "ended": {"job"},
}
LINES_MAX = 1000
Place = tuple[int, int]


@dataclass(frozen=True)
class Attempt:
    job: str
    block: int
    attempt: int
    slots: tuple[int, ...]
    job_sha256: str
    launch: str = ""
    claimed: bool = False
    dead: bool = False


@dataclass
class Ledger:
    path: Path
    design_sha256: str = ""
    seal: str = ""
    attempts: dict[Place, Attempt] = field(default_factory=dict)
    starts: Counter[str] = field(default_factory=Counter)

    def of(self, block: int) -> list[Attempt]:
        found = [self.attempts.get((block, attempt)) for attempt in range(1, ATTEMPTS_MAX + 1)]
        return [attempt for attempt in found if attempt is not None]

    def named(self, job: str) -> Attempt | None:
        return next((mine for mine in self.attempts.values() if mine.job == job), None)

    def next_launch(self, job: str) -> str:
        return f"{job}-l{self.starts[job] + 1}"

    @property
    def dead(self) -> frozenset[str]:
        return frozenset(mine.job for mine in self.attempts.values() if mine.dead)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def job_name(block: int, attempt: int) -> str:
    return f"st-pilot-b{block}-a{attempt}"


def seal_of(before: str, entry: dict) -> str:
    assert SEAL not in entry
    return digest((before + json.dumps(entry, sort_keys=True)).encode())


def is_planned(entry: dict) -> bool:
    slots, numbers = entry["slots"], (entry["block"], entry["attempt"])
    if not isinstance(slots, list) or any(type(number) is not int for number in (*numbers, *slots)):
        return False
    good = 1 <= numbers[0] <= BLOCKS and 1 <= numbers[1] <= ATTEMPTS_MAX
    good = good and bool(slots) and slots == sorted(set(slots))
    good = good and slots[0] >= 1 and slots[-1] <= SLOTS
    good = good and (numbers[1] > 1 or slots == list(range(1, SLOTS + 1)))
    return good and entry["job"] == job_name(*numbers)


def apply_plan(ledger: Ledger, entry: dict) -> None:
    refuse(is_planned(entry), "a planned job is not usable")
    block, attempt, slots = entry["block"], entry["attempt"], entry["slots"]
    before = ledger.of(block)
    refuse(len(before) == attempt - 1, f"{entry['job']} is planned out of order")
    earlier = before[-1].slots if before else slots
    refuse(set(slots) <= set(earlier), f"{entry['job']} repeats a run that was not lost")
    earlier_block = attempt > 1 or block == 1 or bool(ledger.of(block - 1))
    refuse(earlier_block, f"{entry['job']} is planned before its earlier block")
    ledger.attempts[block, attempt] = Attempt(
        entry["job"], block, attempt, tuple(slots), entry["job_sha256"]
    )


def apply(ledger: Ledger, entry: dict) -> None:
    event = entry["event"]
    refuse((event == "open") == (not ledger.design_sha256), "the ledger does not open once")
    if event == "open":
        ledger.design_sha256 = entry["design_sha256"]
        return
    if event == "planned":
        apply_plan(ledger, entry)
        return
    mine = ledger.named(entry["job"])
    if mine is None:
        raise ValueError(f"{entry['job']} is not planned in the ledger")
    ledger.attempts[mine.block, mine.attempt] = changed(ledger, mine, entry)
    if event == "dropped":
        del ledger.attempts[mine.block, mine.attempt]


def changed(ledger: Ledger, mine: Attempt, entry: dict) -> Attempt:
    event, launch = entry["event"], entry.get("launch", "")
    refuse(not mine.dead, f"{mine.job} is declared dead already")
    if event == "dropped":
        last = mine.attempt > 1 and mine == ledger.of(mine.block)[-1]
        refuse(last and not mine.launch, f"{mine.job} is no repeat that waits for its start")
        return mine
    if event == "started":
        refuse(not mine.launch, f"{mine.job} has a start in the ledger already")
        refuse(launch == ledger.next_launch(mine.job), f"{launch} is not the next launch")
        ledger.starts[mine.job] += 1
        return replace(mine, launch=launch)
    if event == "ended":
        refuse(mine.claimed, f"{mine.job} has no claimed start in the ledger")
        return replace(mine, dead=True)
    refuse(bool(launch) and mine.launch == launch, f"the launch {launch} is void")
    if event == "withdrawn":
        return replace(mine, launch="", claimed=False)
    assert event == "claimed", event
    refuse(not mine.claimed, f"the launch {launch} is claimed already")
    return replace(mine, claimed=True)


def read_ledger(path: Path) -> Ledger:
    refuse(path.exists(), f"{path.name} does not exist: open the pilot first")
    lines = path.read_text(encoding="utf-8").removesuffix("\n").split("\n")
    refuse(len(lines) <= LINES_MAX, f"{path.name} has {len(lines)} lines")
    ledger = Ledger(path)
    for number, line in enumerate(lines, 1):
        where = f"{path.name}, line {number}"
        try:
            entry = read_strict(line)
        except ValueError as error:
            raise ValueError(f"{where} cannot be read: {error}") from error
        if not isinstance(entry, dict) or entry.get("event") not in KEYS:
            raise ValueError(f"{where} is no event of a pilot")
        wanted = {"event", SEAL, *KEYS[entry["event"]]}
        refuse(set(entry) == wanted, f"{where} does not have the keys {', '.join(sorted(wanted))}")
        seal = entry.pop(SEAL)
        good = seal == seal_of(ledger.seal, entry)
        refuse(good, f"{where} was changed after it was written: its seal is wrong")
        apply(ledger, entry)
        ledger.seal = seal
    assert ledger.design_sha256 and ledger.seal
    return ledger


def add_entry(path: Path, entry: dict) -> Ledger:
    assert set(entry) == {"event", *KEYS[entry["event"]]}
    first = entry["event"] == "open"
    refuse(not first or not path.exists(), f"{path.name} exists: the pilot is open already")
    ledger = Ledger(path) if first else read_ledger(path)
    apply(ledger, entry)
    line = json.dumps({**entry, SEAL: seal_of(ledger.seal, entry)}) + "\n"
    before = "" if first else path.read_text(encoding="utf-8")
    write_whole(path, before + line)
    return read_ledger(path)


@contextlib.contextmanager
def locked(folder: Path) -> Generator[None]:
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "pilot.lock").open("w", encoding="utf-8") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("another pilot command runs") from error
        yield

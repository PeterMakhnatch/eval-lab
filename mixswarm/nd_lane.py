import argparse
import contextlib
import fcntl
import json
import re
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from mixswarm import nd_count, nd_files, nd_places
from mixswarm.nd_places import TOOLS, Places
from mixswarm.nd_rules import TRIES_MAX

QUOTA_STOP = 0.70
UNITS_MAX = 200
LOST_IN_ROW_MAX = 3
RUNNER_SECONDS = 7 * 3600
TIMED_OUT = 124
ENDED_SHOWN = 260
WORDS = "WORDS: "
LOG, LOG_READ_MAX = "nextdollar.log", 1 << 20
LOG_QUOTA = re.compile(r"\] try \d+ exit -?\d+ quota ([\d.]+) ")
OTHER = {"S": "O", "O": "S", "H": "S"}

Unit = tuple[str, str, int]


class LaneStop(Exception):
    pass


class LaneError(Exception):
    pass


@dataclass(frozen=True)
class Attempt:
    code: int
    row: dict | None
    ended: str


def start_runner(command: list[str], sink: IO[bytes]) -> int:
    try:
        done = subprocess.run(
            command,
            cwd=TOOLS,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=RUNNER_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return TIMED_OUT
    return done.returncode


def lock_file(stream: IO[bytes], owner: str) -> None:
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise LaneError(f"{owner} is still at work") from None


def now() -> float:
    return time.time()


def last_line(text: str) -> str:
    return text.strip().splitlines()[-1] if text.strip() else "no output"


def last_quota(path: Path) -> float | None:
    if not path.exists():
        return None
    with open(path, "rb") as source:
        source.seek(max(0, path.stat().st_size - LOG_READ_MAX))
        found = LOG_QUOTA.findall(source.read().decode(errors="replace"))
    return float(found[-1]) if found else None


def job_of(row: dict) -> str:
    return Path(row["trial"]).parent.name


def name_of(unit: Unit) -> str:
    return "-".join(map(str, unit))


@dataclass
class Lane:
    places: Places
    quota: float
    tries_max: int = TRIES_MAX

    def __post_init__(self) -> None:
        assert 0 <= self.quota <= 1 and self.tries_max == TRIES_MAX

    def log(self, text: str) -> None:
        stamp = time.strftime("%m-%d %H:%M:%SZ", time.gmtime(now()))
        line = f"{stamp} {text}".replace("\n", " ")
        nd_files.append_line(self.places.home / LOG, line)
        print(line, flush=True)

    def stop_asked(self) -> bool:
        home = self.places.home
        held = (home / "STOP").exists() and not (home / "STOP-IS-FOR-OLD-LANES").exists()
        return held or (home / "STOP-ND").exists() or self.quota >= QUOTA_STOP

    def output(self, label: str, number: int) -> Path:
        assert 1 <= number <= self.tries_max
        return self.places.tmp / f"nd-{label}-try{number}.out"

    def read_attempt(self, out: Path, words: list[str]) -> Attempt | None:
        if not out.exists():
            return None
        with open(out, "rb") as source:
            lock_file(source, f"the runner of {out.name}")
            text = source.read().decode(errors="replace")
        end, row = out.with_suffix(".end"), nd_count.printed_row(text)
        row = row or nd_count.saved_row(self.places.jobs, text)
        if not end.exists() and row is None:
            return None
        if text.partition("\n")[0] != WORDS + json.dumps(words):
            raise LaneError(f"{out.name} is from other options: move it away to run the step")
        code = int(end.read_text()) if end.exists() else 0
        return Attempt(code, row, last_line(text)[:ENDED_SHOWN])

    def buy(self, out: Path, words: list[str]) -> Attempt:
        end = out.with_suffix(".end")
        assert not end.exists() and not self.stop_asked()
        seat, *rest = words
        command = [str(self.places.python), "-B", "-m", "mixswarm.nd_run", seat]
        command += [*self.places.words(), *rest, "--quota-seen", f"{self.quota:.2f}"]
        with open(out, "ab") as sink:
            lock_file(sink, f"the runner of {out.name}")
            nd_files.start_output(sink, WORDS + json.dumps(words))
            code = start_runner(command, sink)
        found = self.read_attempt(out, words)
        nd_files.save_whole(end, str(code))
        return Attempt(code, found.row, found.ended) if found else Attempt(code, None, "no trial")

    def run_step(self, unit: Unit, step: str, words: list[str]) -> dict | None:
        label = f"{name_of(unit)}-{step}"
        for number in range(1, self.tries_max + 1):
            out = self.output(label, number)
            attempt, source = self.read_attempt(out, words), "read again: "
            if attempt is None:
                if self.stop_asked():
                    raise LaneStop
                attempt, source = self.buy(out, words), ""
                self.quota = max(self.quota, nd_count.quota_of(attempt.row))
            problem = nd_count.problem_of(attempt.row, words[0])
            word = f"NOT A MEASUREMENT: {problem}; " if problem else "counted: "
            self.log(
                f"[{label}] try {number} exit {attempt.code} quota {self.quota:.2f}"
                f" {word}{source}{attempt.ended}"
            )
            if problem is None:
                return attempt.row
        return None

    @contextlib.contextmanager
    def hold(self, folder: str, unit: Unit) -> Iterator[None]:
        name = f"{folder}-{name_of(unit)}"
        with open(self.places.tmp / f"{name}.lock", "ab") as stream:
            lock_file(stream, f"another lane with the unit {name}")
            yield

    def start_line(self, text: str) -> None:
        saved = last_quota(self.places.home / LOG)
        shown = "none" if saved is None else f"{saved:.2f}"
        self.log(
            f"{text}, quota seen by the operator {self.quota:.2f} (this value is used),"
            f" last saved {shown}"
        )

    def run_units(
        self, name: str, folder: str, units: list[Unit], run: Callable[[Unit], bool]
    ) -> int:
        (self.places.home / folder).mkdir(exist_ok=True)
        lost_in_row = 0
        for unit in units:
            try:
                with self.hold(folder, unit):
                    lost = run(unit)
            except LaneStop:
                self.log(f"{name} stops: stop file or quota {self.quota:.2f}")
                return 0
            except (LaneError, nd_count.CountError) as error:
                self.log(f"{name} stops: {error}")
                return 3
            lost_in_row = lost_in_row + 1 if lost else 0
            if lost_in_row >= LOST_IN_ROW_MAX:
                self.log(f"{name} stops: {lost_in_row} units in a row lost a step")
                return 2
        self.log(f"{name} ends: all units done")
        return 0


def read_units(path: Path) -> list[Unit]:
    lines = path.read_text().splitlines()
    rows = [line.split() for line in lines if line.strip() and not line.startswith("#")]
    assert 0 < len(rows) <= UNITS_MAX, f"a lane has 1 to {UNITS_MAX} units"
    for row in rows:
        good = len(row) == 3 and row[0] in OTHER and row[2].isdigit()
        assert good, f"a unit is a letter, a task and a run number: {row}"
    return [(row[0], row[1], int(row[2])) for row in rows]


def read_state(place: Path) -> dict:
    found = json.loads(place.read_text()) if place.exists() else {}
    assert isinstance(found, dict)
    return found


def save_state(place: Path, state: dict) -> None:
    assert place.suffix == ".json" and state
    nd_files.save_whole(place, json.dumps(state, indent=1))


def tries_of(text: str) -> int:
    if text != str(TRIES_MAX):
        reason = "the table and the recount read a step as lost after this number of tries"
        raise argparse.ArgumentTypeError(f"only {TRIES_MAX} is possible: {reason}")
    return TRIES_MAX


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("units_file", type=Path, help="1 unit a line: LETTER TASK RUN")
    nd_places.add_options(parser)
    parser.add_argument("--quota-seen", type=float, required=True)
    parser.add_argument(
        "--tries-max",
        type=tries_of,
        default=TRIES_MAX,
        help=f"tries of 1 step over all starts of the lane; only {TRIES_MAX} is possible",
    )


def lane_of(options: argparse.Namespace) -> Lane:
    places = nd_places.read(options)
    places.tmp.mkdir(parents=True, exist_ok=True)
    return Lane(places, options.quota_seen, options.tries_max)

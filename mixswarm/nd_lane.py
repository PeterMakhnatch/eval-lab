import argparse
import fcntl
import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from mixswarm import nd_files, nd_places
from mixswarm.nd_places import TOOLS, Places
from mixswarm.nd_run import ENDED

QUOTA_STOP = 0.70
TRIES_MAX, TRIES_MOST = 2, 10
UNITS_MAX = 200
LOST_IN_ROW_MAX = 3
RUNNER_SECONDS = 7 * 3600
TIMED_OUT = 124
ENDED_SHOWN = 260
WORDS = "WORDS: "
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


def lock_output(stream: IO[bytes], out: Path) -> None:
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise LaneError(f"the runner of {out.name} is still at work") from None


def now() -> float:
    return time.time()


def last_json(text: str) -> dict | None:
    start, end = text.rfind("\n{\n"), text.rfind("\n}\n")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(text[start : end + 2])
    except ValueError:
        return None


def last_line(text: str) -> str:
    return text.strip().splitlines()[-1] if text.strip() else "no output"


def is_lost(row: dict | None) -> bool:
    if row is None or row.get("exception") or row.get("reward") is None:
        return True
    return bool(row.get("failed_seats")) or bool(row["reward"].get("grader_failed"))


def quota_of(row: dict | None) -> float:
    seen = (row or {}).get("quota")
    known = isinstance(seen, int | float) and not isinstance(seen, bool)
    return min(1.0, max(0.0, float(seen))) if known else 0.0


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
        assert 0 <= self.quota <= 1 and TRIES_MAX <= self.tries_max <= TRIES_MOST

    def log(self, text: str) -> None:
        stamp = time.strftime("%m-%d %H:%M:%SZ", time.gmtime(now()))
        line = f"{stamp} {text}".replace("\n", " ")
        nd_files.append_line(self.places.home / "nextdollar.log", line)
        print(line, flush=True)

    def stop_asked(self) -> bool:
        home = self.places.home
        held = (home / "STOP").exists() and not (home / "STOP-IS-FOR-OLD-LANES").exists()
        return held or (home / "STOP-ND").exists() or self.quota >= QUOTA_STOP

    def output(self, label: str, number: int) -> Path:
        assert 1 <= number <= self.tries_max
        return self.places.tmp / f"nd-{label}-try{number}.out"

    def finished(self, out: Path, words: list[str]) -> Attempt | None:
        if not out.exists():
            return None
        with open(out, "rb") as source:
            lock_output(source, out)
            text = source.read().decode(errors="replace")
        end, ended = out.with_suffix(".end"), last_line(text)
        if not end.exists() and not ended.startswith(ENDED):
            return None
        if text.partition("\n")[0] != WORDS + json.dumps(words):
            raise LaneError(f"{out.name} is from other options: move it away to run the step")
        code = int(end.read_text()) if end.exists() else 0
        return Attempt(code, last_json(text), ended[:ENDED_SHOWN])

    def buy(self, out: Path, words: list[str]) -> Attempt:
        end = out.with_suffix(".end")
        assert not end.exists() and not self.stop_asked()
        seat, *rest = words
        command = [str(self.places.python), "-B", "-m", "mixswarm.nd_run", seat]
        command += [*self.places.words(), *rest, "--quota-seen", f"{self.quota:.2f}"]
        with open(out, "ab") as sink:
            lock_output(sink, out)
            if end.exists():
                raise LaneError(f"another lane ran {out.name}")
            nd_files.start_output(sink, WORDS + json.dumps(words))
            code = start_runner(command, sink)
        nd_files.save_whole(end, str(code))
        text = out.read_bytes().decode(errors="replace")
        return Attempt(code, last_json(text), last_line(text)[:ENDED_SHOWN])

    def run_step(self, unit: Unit, step: str, words: list[str]) -> dict | None:
        label = f"{name_of(unit)}-{step}"
        for number in range(1, self.tries_max + 1):
            out = self.output(label, number)
            attempt, source = self.finished(out, words), "read again: "
            if attempt is None:
                if self.stop_asked():
                    raise LaneStop
                attempt, source = self.buy(out, words), ""
                self.quota = max(self.quota, quota_of(attempt.row))
            row = attempt.row
            lost = is_lost(row)
            self.log(
                f"[{label}] try {number} exit {attempt.code} quota {self.quota:.2f}"
                f" {'NOT A MEASUREMENT' if lost else 'counted'}: {source}{attempt.ended}"
            )
            if not lost:
                return row
        return None

    def run_units(self, name: str, units: list[Unit], run: Callable[[Unit], bool]) -> int:
        lost_in_row = 0
        for unit in units:
            try:
                lost = run(unit)
            except LaneStop:
                self.log(f"{name} stops: stop file or quota {self.quota:.2f}")
                return 0
            except LaneError as error:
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


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("units_file", type=Path, help="1 unit a line: LETTER TASK RUN")
    nd_places.add_options(parser)
    parser.add_argument("--quota-seen", type=float, required=True)
    parser.add_argument(
        "--tries-max",
        type=int,
        default=TRIES_MAX,
        help="tries of 1 step over all starts of the lane; a higher number gives a lost step more",
    )


def lane_of(options: argparse.Namespace) -> Lane:
    places = nd_places.read(options)
    places.tmp.mkdir(parents=True, exist_ok=True)
    return Lane(places, options.quota_seen, options.tries_max)

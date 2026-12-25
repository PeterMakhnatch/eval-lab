import contextlib
import functools
import io
import json
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from random import Random
from typing import IO, Any

from midgame._sim_fakes import Result, patched
from mixswarm import nd_depth, nd_files, nd_lane, nd_repeat, nd_table, nd_units
from mixswarm._sim_nd_jobs import KNOWN_BUGS
from mixswarm._sim_nd_service import Killed, Killer, Service
from mixswarm._sim_nd_truth import NOTES, STEPS

STARTS_MAX = 40
KILLS_MAX = 5
KILL_SPAN = 90
EVERY_WRITE_SEEDS = 100
WRITES_MAX = 400
FOLDERS = ("nd", "nd-depth", "nd-repeat")
RUNS = {2: (1, 2), 3: (3, 4), 5: (5, 6)}
PLUGINS = {2: "v8", 3: "v10", 5: "v10"}
SIDE_STEPS = {"nd-depth": ("fresh2", "fresh3"), "nd-repeat": ("fresh_b", "freshtold_b")}
STATE_KEYS = {"patch", "patch2", "plugin", "design", "note"}
Program = Callable[[list[str]], int]


@dataclass(frozen=True)
class Setup:
    seed: str
    design: int
    units: tuple[tuple[str, str, int], ...]
    lost_rate: float
    tries_max: int


@dataclass
class Trouble:
    kills: tuple[int, ...] = ()
    stop_after: int = 0
    quota_after: int = 0
    orphan_at: int = 0


def make_setup(rng: Random, seed: str, units_max: int) -> Setup:
    design = rng.choice((2, 3, 3, 5))
    cells = [(letter, task, run) for letter in "SO" for task in KNOWN_BUGS for run in RUNS[design]]
    units = tuple(rng.sample(cells, rng.randrange(1, units_max + 1)))
    return Setup(seed, design, units, rng.choice((0.0, 0.2, 0.5)), rng.choice((2, 2, 3)))


def make_plugins(folder: Path) -> Path:
    for name in ("v8", "v10"):
        home = folder / "plugins" / f"mixswarm-{name}"
        (home / "mixswarm").mkdir(parents=True)
        (home / "mixswarm" / "harbor_agent.py").write_text("extra_blocks")
        (home / "COMMIT").write_text(name[1:].rjust(40, "a"))
    return folder / "plugins"


@dataclass
class Watch:
    home: Path
    require: Callable[[str, bool, object], None]
    seen: dict[Path, tuple[int, int, int]] = field(default_factory=dict)

    def __call__(self) -> None:
        for folder in FOLDERS:
            for place in (self.home / folder).glob("*.json"):
                found = place.stat()
                mark = (found.st_ino, found.st_size, found.st_mtime_ns)
                if self.seen.get(place) != mark:
                    self.seen[place] = mark
                    self.check(folder, place)

    def check(self, folder: str, place: Path) -> None:
        allowed = {*STATE_KEYS, *SIDE_STEPS.get(folder, STEPS[3])}
        try:
            state = json.loads(place.read_text())
            good = isinstance(state, dict) and set(state) <= allowed
            good = good and "plugin" in state and (folder != "nd" or "base" in state)
        except ValueError:
            good = False
        self.require("each_state_file_is_valid_at_each_moment", good, place.name)


@contextlib.contextmanager
def boundary(service: Service) -> Iterator[None]:
    append, start = nd_files.append_line, nd_files.start_output
    write, change, killer = nd_files.write_text, nd_files.replace, service.killer

    def append_line(path: Path, line: str) -> None:
        killer.tick()
        append(path, line)
        killer.tick()

    def start_output(sink: IO[bytes], line: str) -> None:
        killer.tick()
        sink.write(line.encode()[: len(line) // 2])
        sink.flush()
        killer.tick()
        start(sink, line)

    def write_text(path: Path, text: str) -> None:
        killer.tick()
        write(path, text[: len(text) // 2])
        killer.tick()
        write(path, text)

    def replace(draft: Path, path: Path) -> None:
        killer.tick()
        change(draft, path)
        killer.tick()

    with patched(
        (nd_files, "append_line", append_line),
        (nd_files, "start_output", start_output),
        (nd_files, "write_text", write_text),
        (nd_files, "replace", replace),
        (nd_lane, "start_runner", service.start),
        (nd_lane, "now", lambda: service.now),
    ):
        yield


@dataclass
class Drive:
    setup: Setup
    folder: Path
    service: Service
    trouble: Trouble
    kills: Counter
    starts: int = 0

    @property
    def home(self) -> Path:
        return self.service.home

    def words(self, name: str, units: tuple) -> list[str]:
        path = self.folder / f"{name}.txt"
        path.write_text("# lane\n" + "".join(f"{' '.join(map(str, unit))}\n" for unit in units))
        words = [str(path), "--home", str(self.home), "--python", "/made/up/python"]
        words += ["--plugins", str(self.folder / "plugins"), "--tasks", "/made/up/tasks"]
        return [*words, "--quota-seen", "0.10", "--tries-max", str(self.setup.tries_max)]

    def is_done(self) -> bool:
        log = self.home / "nextdollar.log"
        last = log.read_text().splitlines()[-1] if log.exists() else ""
        return " ends: " in last or " in a row lost" in last

    def drafts(self) -> set[Path]:
        return set(self.home.glob("nd*/*.new"))

    def one_start(self, program: Program, words: list[str]) -> bool:
        service, killer = self.service, self.service.killer
        kill_at = self.trouble.kills[self.starts] if self.starts < len(self.trouble.kills) else 0
        killer.kill_at, killer.writes, self.starts = kill_at, 0, self.starts + 1
        service.quota, service.stop_asked = 0.1, False
        (self.home / "STOP-ND").unlink(missing_ok=True)
        before, bought, live = self.drafts(), len(service.bought), service.orphan is not None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = program(words)
        except Killed:
            service.note("lane kill")
            if service.bought:
                self.kills[service.bought[-1].label] += 1
            return False
        if live:
            good = code == 3 and len(service.bought) == bought
            service.require("no_second_runner_beside_a_live_one", good, code)
            if service.orphan is not None:
                service.end_orphan()
            return False
        if self.is_done():
            return True
        asked = service.stop_asked or service.quota >= 0.70
        good = code == 0 and asked and self.drafts() <= before
        service.require("a_stop_is_never_inside_a_state_write", good, (code, asked))
        return False

    def run(self, program: Program, name: str, units: tuple, *more: str) -> None:
        words = [*self.words(name, units), *more]
        for _ in range(STARTS_MAX):
            if self.one_start(program, words):
                return
        self.service.require("each_lane_ends", False, name)

    def states(self) -> dict[str, dict]:
        paths = sorted(path for folder in FOLDERS for path in (self.home / folder).glob("*.json"))
        return {f"{path.parent.name}/{path.stem}": json.loads(path.read_text()) for path in paths}

    def plain(self, value: object) -> object:
        origins = self.service.origins
        if not isinstance(value, str):
            return value
        if "/" in value:
            path = Path(value)
            return [*origins[path.parents[2].name], path.name]
        return [*origins[value]] if value in origins else value

    def final(self) -> dict[str, dict]:
        return {
            name: {key: self.plain(value) for key, value in state.items()}
            for name, state in self.states().items()
        }


def drive(setup: Setup, folder: Path, name: str, result: Result, trouble: Trouble) -> Drive:
    home = folder / name
    (home / "runs").mkdir(parents=True)
    require = functools.partial(result.require, name)

    def note(kind: str) -> None:
        result.faults[kind if kind.startswith("lane") else f"lane run: {kind}"] += 1

    killer = Killer(watch=Watch(home, require))
    service = Service(setup.seed, home, killer, require, note, setup.lost_rate, setup.design)
    service.stop_after, service.quota_after = trouble.stop_after, trouble.quota_after
    service.orphan_at = trouble.orphan_at
    lane = Drive(setup, folder, service, trouble, Counter())
    plan = ("--plugin", PLUGINS[setup.design], "--design", str(setup.design))
    try:
        with boundary(service):
            lane.run(nd_units.main, name, setup.units, *plan, "--reply-seconds", "300")
            ready = tuple(unit for unit in setup.units if has_fresh(home, unit))
            if ready:
                lane.run(nd_depth.main, name, ready)
            if setup.design == 3:
                lane.run(nd_repeat.main, name, setup.units)
    finally:
        service.close()
    check_lane(lane)
    return lane


def has_fresh(home: Path, unit: tuple) -> bool:
    place = home / "nd" / f"{'-'.join(map(str, unit))}.json"
    return place.exists() and "fresh" in json.loads(place.read_text())


def check_lane(lane: Drive) -> None:
    service, setup = lane.service, lane.setup
    tries = Counter(purchase.label for purchase in service.bought)
    for label, count in tries.items():
        good = count <= setup.tries_max + lane.kills[label]
        service.require("a_step_has_a_bounded_number_of_tries", good, (label, count))
    lost = Counter(one.label for one in service.bought if one.lost)
    for name, state in lane.states().items():
        folder, unit = name.split("/")
        for step in SIDE_STEPS.get(folder, STEPS[setup.design]):
            job = state.get(step)
            if job is None or ":" in job:
                continue
            good = service.counted.get(f"{unit}-{step}") == job
            service.require("a_lost_run_is_never_counted", good, (unit, step, lost))
        if folder == "nd":
            check_note(service, unit, state)
    check_loads(lane)


def check_note(service: Service, unit: str, state: dict) -> None:
    label, number = service.origins[state["base"]]
    note = NOTES.get(service.kind_of(label, number))
    good = state.get("note") == note and (note is None or not set(STEPS[3][1:]) & set(state))
    service.require("a_unit_without_a_first_complete_has_a_note", good, (unit, state))


def check_loads(lane: Drive) -> None:
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            table = nd_table.table_of(lane.home, lane.home / "runs")
        problem = ""
    except Exception as error:
        table, problem = {"units": []}, f"{type(error).__name__}: {error}"
    lane.service.require("the_table_reads_each_final_state", not problem, problem)
    states = lane.states()
    for row in table["units"]:
        state = states[f"nd/{row['unit']}"]
        whole = set(STEPS[lane.setup.design]) <= set(state)
        good = whole or "note" in state or row["state"] == "lost"
        good = good and (whole or row["state"] != "complete")
        detail = (row["unit"], row["state"], row["note"])
        lane.service.require("the_table_agrees_with_the_lane", good, detail)


def random_trouble(rng: Random) -> Trouble:
    kills = tuple(rng.randrange(1, KILL_SPAN) for _ in range(rng.randrange(KILLS_MAX + 1)))
    values = [rng.randrange(1, 8) if rng.random() < 0.5 else 0 for _ in range(3)]
    return Trouble(kills, *values)


def same_end(result: Result, first: Drive, second: Drive, detail: Any) -> None:
    good = first.final() == second.final()
    result.require("lane", "a_killed_lane_ends_in_the_same_state", good, detail)


def lane_world(result: Result) -> None:
    rng = Random(f"nd-lane/{result.seed}")
    with tempfile.TemporaryDirectory(prefix="mixswarm-nd-") as name:
        folder = Path(name)
        make_plugins(folder)
        setup = make_setup(rng, f"lane/{result.seed}", 3)
        calm = drive(setup, folder, "calm", result, Trouble())
        trouble = random_trouble(rng)
        same_end(result, calm, drive(setup, folder, "rough", result, trouble), trouble)
        result.events.append(["lane", calm.final()])
        result.scenarios += 2
        if result.seed % EVERY_WRITE_SEEDS == 1:
            kill_at_every_write(result, rng, folder)


def kill_at_every_write(result: Result, rng: Random, folder: Path) -> None:
    setup = make_setup(rng, f"every/{result.seed}", 1)
    calm = drive(setup, folder, "every", result, Trouble())
    ended = False
    for place in range(1, WRITES_MAX + 1):
        trouble = Trouble((place,))
        rough = drive(setup, folder, f"every-{place}", result, trouble)
        same_end(result, calm, rough, trouble)
        result.scenarios += 1
        ended = rough.starts == calm.starts
        if ended:
            break
    result.require("lane", "a_kill_at_every_write_was_tried", ended, setup)

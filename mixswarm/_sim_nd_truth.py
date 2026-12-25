import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from random import Random

from mixswarm._sim_nd_jobs import (
    KNOWN_BUGS,
    NUDGES,
    OTHER_LETTER,
    Job,
    Moment,
    base_job,
    grade_job,
    new_chat,
)

STEPS = {
    2: ("base", "grade", "grade2", "fresh", "swap"),
    3: ("base", "grade", "grade2", "fresh", "freshtold", "swap"),
    5: ("base", "grade"),
}
ARMS = {
    2: ("keep", "keep2", "fresh", "swap"),
    3: ("keep", "keeptold", "fresh", "freshtold", "swap"),
    5: ("toldfirst",),
}
RUNS = {1: 2, 2: 2, 3: 3, 4: 3, 5: 5, 6: 5}
PLUGINS = {2: "v8 90bf468843c0", 3: "v10 2a69d0aebc16", 5: "v10 2a69d0aebc16"}
KINDS = {
    "whole": 50,
    "partial": 12,
    "no complete": 7,
    "first patch lost": 5,
    "second patch lost": 6,
    "not a measurement": 10,
    "lost in the log": 7,
    "not pulled": 7,
    "all repaired": 6,
}
NOTES = {
    "no complete": "the chat ended before a first complete",
    "first patch lost": "the first complete has no saved patch",
}
SECOND_NONE = "none: the chat has no second complete"
SECOND_LOST = "lost: the second complete has no saved patch"
Edit = Callable[[dict, dict], object]
SPOILS: tuple[Edit, ...] = (
    lambda record, verdict: verdict.update(error="made up"),
    lambda record, verdict: record.update(failed_seats=["a0"]),
    lambda record, verdict: record["options"].update(test_cut_calls=[1]),
    lambda record, verdict: record["seats"][0].update(models_seen=["other"]),
    lambda record, verdict: record["seats"][0].update(ending="cancelled"),
    lambda record, verdict: verdict.update(agent_patch_applied=False),
)


@dataclass(frozen=True)
class Arm:
    letter: str
    bugs: frozenset[int]
    usd: Fraction
    commands: int
    seconds: float


@dataclass
class UnitTruth:
    letter: str
    task: str
    run: int
    kind: str
    jobs: dict[str, Job] = field(default_factory=dict)
    state: dict = field(default_factory=dict)
    fate: str = "running"
    first: Moment | None = None
    arms: dict[str, Arm] = field(default_factory=dict)
    depth: list[Job] = field(default_factory=list)
    depth_ends: bool = False
    repeats: dict[str, Job] = field(default_factory=dict)

    @property
    def design(self) -> int:
        return RUNS[self.run]

    @property
    def name(self) -> str:
        return f"{self.letter}-{self.task}-{self.run}"

    @property
    def total(self) -> int:
        return KNOWN_BUGS[self.task]


@dataclass
class Book:
    rng: Random
    state: Path
    runs: Path
    units: list[UnitTruth] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    count: int = 0

    def name(self, letter: str, unit: UnitTruth) -> str:
        self.count += 1
        steps = 5 if letter == "G" else 200
        return f"{letter}-sim-{unit.task}-s{steps}-n{unit.run}-0101T{self.count:06d}"

    def change(self, job: Job, edit: Edit) -> None:
        paths = [self.runs / job.name / kind for kind in ("swarm-record.json", "eval.json")]
        record, verdict = (json.loads(path.read_text()) for path in paths)
        edit(record, verdict)
        for path, data in zip(paths, (record, verdict), strict=True):
            path.write_text(json.dumps(data))

    def save(self, folder: str, unit: UnitTruth, state: dict) -> None:
        (self.state / folder).mkdir(parents=True, exist_ok=True)
        (self.state / folder / f"{unit.name}.json").write_text(json.dumps(state))


def make_base(book: Book, unit: UnitTruth) -> Job:
    rng, (nudge, _) = book.rng, NUDGES[unit.design]
    least = 2 if unit.kind == "second patch lost" else 1
    said = 0 if unit.kind == "no complete" else rng.randrange(least, nudge + 2)
    base = base_job(rng, book.name(unit.letter, unit), unit.letter, unit.task, unit.design, said)
    spots = {"first patch lost": 0, "second patch lost": 1, "all repaired": rng.randrange(2)}
    spot = spots.get(unit.kind)
    if spot is None or spot >= said:
        return base
    moments = list(base.said)
    every = frozenset(range(1, unit.total + 1))
    change = {"bugs": every} if unit.kind == "all repaired" else {"saved": False}
    moments[spot] = replace(moments[spot], **change)
    return replace(base, said=tuple(moments))


def make_step(book: Book, unit: UnitTruth, step: str) -> Job:
    if step == "base":
        return make_base(book, unit)
    rng, base = book.rng, unit.jobs["base"]
    if step in ("grade", "grade2"):
        return grade_job(rng, book.name("G", unit), base, 1 if step == "grade" else 2)
    letter = OTHER_LETTER[unit.letter] if step == "swap" else unit.letter
    says = rng.random() < 0.8
    return new_chat(rng, book.name(letter, unit), letter, base, step == "freshtold", says)


def after_base(unit: UnitTruth, base: Job) -> None:
    paths = [
        f"/jobs/{base.name}/trial/agent/swarm-complete-a0-{place}.patch" if moment.saved else None
        for place, moment in enumerate(base.said[:2], 1)
    ]
    unit.state["patch"], unit.state["patch2"] = (*paths, None, None)[:2]
    unit.state["plugin"] = PLUGINS[unit.design]
    if unit.design != 2:
        unit.state["design"] = unit.design
    if unit.kind in NOTES:
        unit.state["note"] = NOTES[unit.kind]
    elif unit.kind == "second patch lost":
        unit.state["grade2"] = SECOND_LOST


def run_steps(book: Book, unit: UnitTruth) -> None:
    steps = STEPS[unit.design]
    cut = unit.kind in ("partial", "lost in the log")
    room = book.rng.randrange(cut and unit.kind == "partial", len(steps)) if cut else len(steps)
    for step in steps:
        if unit.state.get(step) or unit.state.get("note"):
            continue
        if step == "grade2" and not unit.state.get("patch2"):
            unit.state[step] = SECOND_NONE
            continue
        if len(unit.jobs) >= room:
            if unit.kind == "lost in the log":
                add_log(book, unit, step)
            break
        job = unit.jobs[step] = make_step(book, unit, step)
        job.write(book.runs)
        unit.state[step] = job.name
        if step == "base":
            after_base(unit, job)


def add_log(book: Book, unit: UnitTruth, step: str) -> None:
    start = f"01-01 00:00:00Z [{unit.name}-{step}] try"
    book.log += [f"{start} {number} exit 0 quota 0.10 NOT A MEASUREMENT: x" for number in (1, 2)]
    unit.fate = "lost"


def arm_of(start: Moment | None, end: Moment, job: Job) -> Arm:
    use = end.use - start.use if start else end.use
    commands = end.commands - start.commands if start else end.commands
    seconds = end.at - (start.at if start else job.started)
    return Arm(job.letter, end.bugs, use.usd(job.letter), commands, seconds)


def true_arms(unit: UnitTruth) -> dict[str, Arm]:
    base, found = unit.jobs["base"], {}
    first, end = base.said[0], base.end
    if unit.design == 5:
        return {"toldfirst": arm_of(first, end, base)}
    if len(base.said) == 1:
        found["keep"] = arm_of(first, end, base)
    elif "grade2" in unit.jobs:
        found["keep"] = arm_of(first, base.said[1], base)
    found["keeptold" if unit.design == 3 else "keep2"] = arm_of(first, end, base)
    for step in ("fresh", "freshtold", "swap"):
        if step in unit.jobs:
            found[step] = arm_of(None, unit.jobs[step].end, unit.jobs[step])
    return found


def told_was_false(unit: UnitTruth) -> bool:
    said = unit.jobs["base"].said
    if unit.design == 2:
        return False
    second = "grade2" in unit.jobs and said[1].nudged and len(said[1].bugs) == unit.total
    return len(said[0].bugs) == unit.total or second


def settle(book: Book, unit: UnitTruth) -> None:
    if unit.kind == "no complete":
        unit.fate = "no first complete"
        return
    if unit.kind == "first patch lost":
        unit.fate = "lost"
        return
    if unit.kind == "not a measurement":
        spoiled = book.rng.choice(sorted(unit.jobs))
        book.change(unit.jobs[spoiled], book.rng.choice(SPOILS))
        unit.fate = "lost"
        return
    if unit.kind == "not pulled":
        gone = unit.jobs.pop(book.rng.choice(sorted(unit.jobs)))
        (book.runs / gone.name).rename(book.runs / f"{gone.name}.gone")
    if unit.fate == "lost" or not {"base", "grade"} <= set(unit.jobs):
        return
    unit.first, unit.arms = unit.jobs["base"].said[0], true_arms(unit)
    if set(unit.arms) == set(ARMS[unit.design]):
        unit.fate = "complete"
    if told_was_false(unit) or (unit.kind == "second patch lost" and unit.design != 5):
        unit.fate = "lost"


def add_chain(book: Book, unit: UnitTruth) -> None:
    before, state = unit.jobs["fresh"], {"plugin": PLUGINS[unit.design]}
    for step in ("fresh2", "fresh3")[: book.rng.randrange(3)]:
        if not before.said:
            state["note"] = f"{step}: the chat before it has no first complete"
            break
        name, says = book.name(unit.letter, unit), book.rng.random() < 0.7
        job = new_chat(book.rng, name, unit.letter, before, says=says)
        job.write(book.runs)
        state[step] = job.name
        given = len(before.patch_text(1))
        wrong = book.rng.random() < 0.15
        size = {"files": [], "bytes": given + wrong}
        if wrong or book.rng.random() < 0.5:
            (book.runs / before.name / "patch-files.json").write_text(json.dumps(size))
        unit.depth_ends |= wrong
        if not unit.depth_ends:
            unit.depth.append(job)
        before = job
    book.save("nd-depth", unit, state)


def add_repeats(book: Book, unit: UnitTruth) -> None:
    state = {"plugin": PLUGINS[unit.design]}
    for arm in ("fresh", "freshtold")[: book.rng.randrange(1, 3)]:
        name = book.name(unit.letter, unit)
        job = new_chat(book.rng, name, unit.letter, unit.jobs["base"], arm == "freshtold")
        job.write(book.runs)
        state[f"{arm}_b"], unit.repeats[arm] = job.name, job
    book.save("nd-repeat", unit, state)


def add_unit(book: Book, letter: str, task: str, run: int, kind: str) -> UnitTruth:
    unit = UnitTruth(letter, task, run, kind)
    run_steps(book, unit)
    settle(book, unit)
    if unit.state:
        book.save("nd", unit, unit.state)
        book.units.append(unit)
    if "fresh" in unit.arms and book.rng.random() < 0.5:
        add_chain(book, unit)
    if {"fresh", "freshtold"} <= set(unit.arms) and book.rng.random() < 0.6:
        add_repeats(book, unit)
    return unit


def make_book(rng: Random, folder: Path, units_max: int) -> Book:
    book = Book(rng, folder / "state", folder / "runs")
    (book.state / "nd").mkdir(parents=True)
    book.runs.mkdir()
    tasks = rng.sample(sorted(KNOWN_BUGS), rng.randrange(1, 4))
    cells = [(letter, task, run) for task in tasks for letter in "SO" for run in RUNS]
    chosen = rng.sample(cells, min(len(cells), rng.randrange(1, units_max + 1)))
    for letter, task, run in chosen:
        kind = rng.choices(list(KINDS), list(KINDS.values()))[0]
        add_unit(book, letter, task, run, kind)
    book.units.sort(key=lambda unit: unit.name)
    (book.state / "nextdollar.log").write_text("".join(f"{line}\n" for line in book.log))
    return book

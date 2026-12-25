import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from itertools import pairwise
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
    total_use,
)

STEPS = {
    2: ("base", "grade", "grade2", "fresh", "swap"),
    3: ("base", "grade", "grade2", "fresh", "freshtold", "swap"),
    5: ("base", "grade"),
    6: ("base", "grade", "grade2", "grade3", "grade4", "grade5"),
}
ARMS = {
    2: ("keep", "keep2", "fresh", "swap"),
    3: ("keep", "keeptold", "fresh", "freshtold", "swap"),
    5: ("toldfirst",),
    6: ("toldfirst",),
}
RUNS = {1: 2, 2: 2, 3: 3, 4: 3, 5: 5, 6: 5, 7: 6, 8: 6}
PLUGIN_TOLD = "v10 2a69d0aebc16"
PLUGINS = {2: "v8 90bf468843c0", 3: PLUGIN_TOLD, 5: PLUGIN_TOLD, 6: PLUGIN_TOLD}
PATCHES = 5
REPLAY = "read again: "
KINDS = {
    "whole": 50,
    "partial": 12,
    "no complete": 7,
    "first patch lost": 5,
    "second patch lost": 6,
    "not a measurement": 10,
    "lost in the log": 7,
    "not pulled": 7,
    "later patch lost": 6,
    "all repaired": 9,
    "all repaired, later step lost": 6,
    "other message": 5,
    "other message, all repaired": 4,
}
NOTES = {
    "no complete": "the chat ended before a first complete",
    "first patch lost": "the first complete has no saved patch",
}
OTHER_MESSAGE = ("other message", "other message, all repaired")
FALSE_KINDS = ("all repaired", "all repaired, later step lost", OTHER_MESSAGE[1])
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


def spoil_tokens(record: dict, verdict: dict) -> None:
    record["seats"][0]["tokens"].update(output_tokens=1.5)


@dataclass(frozen=True)
class Arm:
    letter: str
    bugs: frozenset[int]
    usd: Fraction
    commands: int
    seconds: float


@dataclass(frozen=True)
class Push:
    message: int
    start: Moment
    end: Moment
    told_true: bool
    in_sums: bool


@dataclass
class UnitTruth:
    letter: str
    task: str
    run: int
    kind: str
    jobs: dict[str, Job] = field(default_factory=dict)
    state: dict = field(default_factory=dict)
    fate: str = "running"
    spoiled: str = ""
    push: list[Push] = field(default_factory=list)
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
    def has_other_message(self) -> bool:
        return self.kind in OTHER_MESSAGE and self.design != 2

    @property
    def folder(self) -> str:
        return "nd-push" if self.design == 6 else "nd"

    @property
    def partner(self) -> Moment | None:
        ready = {"base", "grade"} <= set(self.jobs) and self.spoiled not in ("base", "grade")
        return self.jobs["base"].said[0] if ready else None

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
    least = {"second patch lost": 2, "later patch lost": min(3, nudge)}.get(unit.kind, 1)
    said = 0 if unit.kind == "no complete" else rng.randrange(least, nudge + 2)
    base = base_job(rng, book.name(unit.letter, unit), unit.letter, unit.task, unit.design, said)
    if unit.has_other_message:
        kind = {"nudge_kind": rng.choice(("demand", "claim"))}
        base = replace(base, options=base.options | kind)
    spots = {"first patch lost": 0, "second patch lost": 1}
    if unit.kind in FALSE_KINDS:
        spots[unit.kind] = rng.randrange(max(1, min(said, PATCHES)))
    if unit.kind == "later patch lost" and unit.design == 6:
        spots["later patch lost"] = rng.randrange(2, max(3, min(said, PATCHES)))
    spot = spots.get(unit.kind)
    if spot is None or spot >= said:
        return base
    moments = list(base.said)
    every = frozenset(range(1, unit.total + 1))
    change = {"bugs": every} if unit.kind in FALSE_KINDS else {"saved": False}
    moments[spot] = replace(moments[spot], **change)
    base = replace(base, said=tuple(moments))
    if spot == said - 1 and moments[spot].calls == base.end.calls:
        base = replace(base, end=replace(base.end, bugs=moments[spot].bugs))
    return base


def make_step(book: Book, unit: UnitTruth, step: str) -> Job:
    if step == "base":
        return make_base(book, unit)
    rng, base = book.rng, unit.jobs["base"]
    if step.startswith("grade"):
        return grade_job(rng, book.name("G", unit), base, int(step[5:] or 1))
    letter = OTHER_LETTER[unit.letter] if step == "swap" else unit.letter
    says = rng.random() < 0.8
    return new_chat(rng, book.name(letter, unit), letter, base, step == "freshtold", says)


def after_base(unit: UnitTruth, base: Job) -> None:
    paths = [
        f"/jobs/{base.name}/trial/agent/swarm-complete-a0-{place}.patch" if moment.saved else None
        for place, moment in enumerate(base.said[:PATCHES], 1)
    ]
    later = unit.design == 6 and unit.kind not in NOTES
    count = PATCHES if later else 2
    for number, path in enumerate((*paths, *[None] * PATCHES)[:count], 1):
        unit.state["patch" if number == 1 else f"patch{number}"] = path
        if number > 2 and path is None and len(base.said) >= number:
            unit.state[f"grade{number}"] = f"lost: complete number {number} has no saved patch"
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
        number = step.removeprefix("grade")
        if number.isdigit() and not unit.state.get(f"patch{number}"):
            later = f"none: the chat has no complete number {number}"
            unit.state[step] = SECOND_NONE if number == "2" else later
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


def log_lost(book: Book, unit: UnitTruth, step: str) -> None:
    start = f"01-01 00:00:00Z [{unit.name}-{step}] try"
    book.log += [f"{start} {number} exit 0 quota 0.10 NOT A MEASUREMENT: x" for number in (1, 2)]
    if book.count % 2:
        book.log.append(f"{start} 1 exit 0 quota 0.10 NOT A MEASUREMENT: x; {REPLAY}x")


def add_log(book: Book, unit: UnitTruth, step: str) -> None:
    log_lost(book, unit, step)
    unit.fate = "lost"


def arm_of(start: Moment | None, end: Moment, job: Job) -> Arm:
    use = total_use(end.calls[start.call if start else 0 :])
    commands = end.commands - start.commands if start else end.commands
    seconds = end.at - (start.at if start else job.started)
    return Arm(job.letter, end.bugs, use.usd(job.letter), commands, seconds)


def true_arms(unit: UnitTruth) -> dict[str, Arm]:
    base, found = unit.jobs["base"], {}
    first, end = base.said[0], base.end
    if unit.design == 5:
        return {"toldfirst": arm_of(first, end, base)}
    if unit.design == 6:
        states, whole = push_states(unit)
        if len(states) > 1 or whole:
            found["toldfirst"] = arm_of(first, states[1] if len(states) > 1 else end, base)
        return found
    if len(base.said) == 1:
        found["keep"] = arm_of(first, end, base)
    elif "grade2" in unit.jobs:
        found["keep"] = arm_of(first, base.said[1], base)
    found["keeptold" if unit.design == 3 else "keep2"] = arm_of(first, end, base)
    for step in ("fresh", "freshtold", "swap"):
        if step in unit.jobs:
            found[step] = arm_of(None, unit.jobs[step].end, unit.jobs[step])
    return found


def push_states(unit: UnitTruth) -> tuple[list[Moment], bool]:
    base = unit.jobs["base"]
    states = [base.said[0]]
    for number, moment in enumerate(base.said[1:], 2):
        if number <= PATCHES and f"grade{number}" not in unit.jobs:
            return states, False
        if unit.spoiled == f"grade{number}":
            return states, False
        states.append(moment)
    if base.said[-1].nudged:
        states.append(replace(base.end, nudged=False))
    return states, True


def has_a_lost_patch(unit: UnitTruth) -> bool:
    return not all(moment.saved for moment in unit.jobs["base"].said[:PATCHES])


def true_push(unit: UnitTruth) -> list[Push]:
    states, _ = push_states(unit)
    found, true = [], True
    for message, (start, end) in enumerate(pairwise(states), 1):
        told_true = len(start.bugs) < unit.total
        true = true and told_true
        found.append(Push(message, start, end, told_true, true))
    return found


def true_false_rows(unit: UnitTruth) -> list[Push]:
    if unit.partner is None or unit.design == 2 or unit.has_other_message:
        return []
    if unit.design == 6:
        return [push for push in true_push(unit) if not push.in_sums]
    base, place = unit.jobs["base"], 1 if unit.design == 3 else 0
    ready = unit.design == 5 or ("grade2" in unit.jobs and unit.spoiled != "grade2")
    if not ready or len(base.said) <= place or not base.said[place].nudged:
        return []
    start = base.said[place]
    if len(start.bugs) < unit.total:
        return []
    return [Push(place + 1, start, base.end, False, False)]


def told_was_false(unit: UnitTruth) -> bool:
    said = unit.jobs["base"].said
    if unit.design == 2:
        return False
    if unit.design == 6:
        return len(said[0].bugs) == unit.total
    second = "grade2" in unit.jobs and said[1].nudged and len(said[1].bugs) == unit.total
    return len(said[0].bugs) == unit.total or second


def settle(book: Book, unit: UnitTruth) -> None:
    if unit.kind == "no complete":
        unit.fate = "no first complete"
        return
    if unit.kind == "first patch lost":
        unit.fate = "lost"
        return
    late = sorted(set(unit.jobs) - {"base", "grade", "grade2"})
    if unit.kind == "not a measurement" or (unit.kind == FALSE_KINDS[1] and late):
        spoiled = book.rng.choice(sorted(unit.jobs) if unit.kind == "not a measurement" else late)
        chats = () if spoiled.startswith("grade") else (spoil_tokens,)
        book.change(unit.jobs[spoiled], book.rng.choice((*SPOILS, *chats)))
        unit.fate, unit.spoiled = "lost", spoiled
        return
    if unit.kind == "not pulled":
        gone = unit.jobs.pop(book.rng.choice(sorted(unit.jobs)))
        if book.rng.random() < 0.5:
            (book.runs / gone.name / "swarm-record.json").unlink()
        else:
            (book.runs / gone.name).rename(book.runs / f"{gone.name}.gone")
    lost = unit.design == 6 and "base" in unit.jobs and has_a_lost_patch(unit)
    if unit.has_other_message or lost:
        unit.fate = "lost"
    if unit.fate == "lost" or not {"base", "grade"} <= set(unit.jobs):
        return
    unit.first, unit.arms = unit.jobs["base"].said[0], true_arms(unit)
    unit.push = true_push(unit) if unit.design == 6 else []
    ready = unit.design != 6 or push_states(unit)[1]
    if ready and set(unit.arms) == set(ARMS[unit.design]):
        unit.fate = "complete"
    if told_was_false(unit) or (unit.kind == "second patch lost" and unit.design in (2, 3)):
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
        book.save(unit.folder, unit, unit.state)
        book.units.append(unit)
    if "fresh" in unit.arms and book.rng.random() < 0.5:
        add_chain(book, unit)
    elif "fresh" in unit.arms:
        log_lost(book, unit, "fresh2")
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
    book.units.sort(key=lambda unit: (unit.folder, unit.name))
    (book.state / "nextdollar.log").write_text("".join(f"{line}\n" for line in book.log))
    return book

import hashlib
import json
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from random import Random

MODEL_NAMES = {"S": "claude-sonnet-5-6", "O": "claude-opus-5-6", "G": "grade"}
OTHER_LETTER = {"S": "O", "O": "S"}
LIST_PRICES = {"S": (2, Fraction(1, 10), 10), "O": (4, Fraction(1, 5), 20), "G": (0, 0, 0)}
KNOWN_BUGS = {"click": 13, "isort": 11, "pendulum": 9, "optuna": 7, "new-lib": 5}
NUDGES = {2: (2, 0), 3: (2, 2), 5: (1, 1)}
MILLION = 1_000_000


def hashed(*parts: object) -> str:
    return hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()


@dataclass(frozen=True)
class Use:
    plain: int = 0
    cached: int = 0
    written: int = 0

    def __add__(self, other: "Use") -> "Use":
        return Use(
            self.plain + other.plain, self.cached + other.cached, self.written + other.written
        )

    def __sub__(self, other: "Use") -> "Use":
        return Use(
            self.plain - other.plain, self.cached - other.cached, self.written - other.written
        )

    def usd(self, letter: str) -> Fraction:
        plain, cached, written = LIST_PRICES[letter]
        total = self.plain * plain + self.cached * cached + self.written * written
        return Fraction(total) / MILLION

    def row(self) -> dict:
        full = self.plain + self.cached
        return {
            "input_tokens": full,
            "cached_tokens": self.cached,
            "output_tokens": self.written,
        }


def random_use(rng: Random) -> Use:
    return Use(rng.randrange(1, 400_000), rng.randrange(0, 3_000_000), rng.randrange(100, 60_000))


@dataclass(frozen=True)
class Moment:
    call: int
    commands: int
    at: float
    use: Use
    bugs: frozenset[int]
    nudged: bool = False
    saved: bool = True


@dataclass(frozen=True)
class Job:
    name: str
    letter: str
    task: str
    total: int
    end: Moment
    said: tuple[Moment, ...] = ()
    options: dict = field(default_factory=dict)
    ending: str = "done"
    resumes: int = 0
    started: float = 0.0
    quota: float = 0.1
    failed: bool = False

    def patch_sha(self, number: int) -> str:
        return hashlib.sha256(self.patch_text(number).encode()).hexdigest()

    def patch_text(self, number: int) -> str:
        assert 1 <= number <= len(self.said)
        return f"patch {number} of {self.name}\n"

    def record(self) -> dict:
        texts = ("neutral", "told")
        if self.options.get("nudge_told") == 1:
            texts = ("told",)
        completes = [
            {
                "call": moment.call,
                "commands_run": moment.commands,
                "at": moment.at,
                "tokens": moment.use.row(),
                "patch": f"swarm-complete-a0-{place}.patch" if moment.saved else None,
                "nudged": moment.nudged,
                **({"nudge_text": texts[place - 1]} if moment.nudged else {}),
            }
            for place, moment in enumerate(self.said, 1)
        ]
        seat = {
            "seat": "a0",
            "model": MODEL_NAMES[self.letter],
            "ending": self.ending,
            "error": "ChatError: made up" if self.failed else None,
            "calls": self.end.call,
            "tokens": self.end.use.row(),
            "resumes": [{"call": 1}] * self.resumes,
            "commands_run": self.end.commands,
            "models_seen": [] if self.letter == "G" else [MODEL_NAMES[self.letter]],
            "started_at": self.started,
            "ended_at": self.end.at,
            "steps": [],
            **({"completes": completes} if self.options.get("snapshots") else {}),
        }
        return {
            "options": {"seats": [MODEL_NAMES[self.letter]], **self.options},
            "quota_used": self.quota,
            "failed_seats": ["a0"] if self.failed else [],
            "seats": [seat],
            "queue": None,
            "checkout": {"saved": "tar"},
        }

    def verdict(self) -> dict:
        rows = [
            {"subtask_id": f"made-up-{self.task}-{number}", "resolved": number in self.end.bugs}
            for number in range(1, self.total + 1)
        ]
        return {
            "error": None,
            "n_subtasks": self.total,
            "n_resolved": len(self.end.bugs),
            "subtasks": rows,
            "regressions": [],
            "visible_ok": True,
            "agent_patch_applied": True,
            "agent_build_ok": True,
        }

    def write(self, runs: Path) -> None:
        folder = runs / self.name
        folder.mkdir()
        (folder / "swarm-record.json").write_text(json.dumps(self.record()))
        (folder / "eval.json").write_text(json.dumps(self.verdict()))


def model_options(limit: int = 300) -> dict:
    return {
        "steps_max": 200,
        "queue": False,
        "budget": "hidden",
        "relay": 1,
        "reply_seconds": limit,
        "blocks": 5,
        "snapshots": True,
        "strip_tags": True,
    }


def start_of(job: Job, number: int) -> dict:
    name = f"swarm-complete-a0-{number}.patch"
    return {"name": name, "bytes": len(job.patch_text(number)), "sha256": job.patch_sha(number)}


def some_bugs(rng: Random, total: int, share: float) -> frozenset[int]:
    return frozenset(number for number in range(1, total + 1) if rng.random() < share)


def moved(rng: Random, bugs: frozenset[int], total: int) -> frozenset[int]:
    gained = some_bugs(rng, total, 0.15)
    lost = some_bugs(rng, total, 0.05)
    return (bugs | gained) - lost


def next_moment(rng: Random, before: Moment, total: int, still: bool = False) -> Moment:
    commands = 0 if still else rng.randrange(1, 30)
    bugs = before.bugs if still else moved(rng, before.bugs, total)
    return Moment(
        before.call + rng.randrange(1, 9),
        before.commands + commands,
        before.at + rng.randrange(5, 900),
        before.use + random_use(rng),
        bugs,
    )


def base_job(rng: Random, name: str, letter: str, task: str, design: int, said: int) -> Job:
    total, (nudge, told) = KNOWN_BUGS[task], NUDGES[design]
    assert 0 <= said <= nudge + 1
    started = float(rng.randrange(10**6))
    last = Moment(0, 0, started, Use(), some_bugs(rng, total, 0.3))
    found: list[Moment] = []
    for place in range(said):
        last = next_moment(rng, last, total, still=place > 0 and rng.random() < 0.3)
        found.append(replace(last, nudged=place < nudge))
    silent_end = 0 < said <= nudge and rng.random() < 0.15
    if silent_end:
        found[-1] = replace(found[-1], nudged=False)
    elif said <= nudge:
        last = next_moment(rng, last, total)
    options = model_options(rng.choice((90, 300))) | {"nudge": nudge}
    options |= {"nudge_told": told} if told else {}
    ending = "done" if said > nudge else rng.choice(("cap", "quit"))
    resumes = rng.choice((0, 0, 0, 1, 3))
    end = replace(last, nudged=False)
    return Job(name, letter, task, total, end, tuple(found), options, ending, resumes, started)


def grade_job(rng: Random, name: str, base: Job, number: int) -> Job:
    options: dict = {"steps_max": 5, "queue": False, "budget": "told", "relay": 1}
    options |= {"reply_seconds": 90, "blocks": 5, "start_patch": start_of(base, number)}
    started = float(rng.randrange(10**6))
    end = Moment(1, 0, started, Use(), base.said[number - 1].bugs)
    return Job(name, "G", base.task, base.total, end, (), options, started=started)


def new_chat(
    rng: Random, name: str, letter: str, before: Job, told: bool = False, says: bool = True
) -> Job:
    started = float(rng.randrange(10**6))
    last = Moment(0, 0, started, Use(), before.said[0].bugs)
    last = next_moment(rng, last, before.total)
    options = model_options() | {"start_patch": start_of(before, 1)}
    options |= {"earlier": "told"} if told else {}
    said, ending = ((last,), "done") if says else ((), "quit")
    resumes = rng.choice((0, 0, 0, 2))
    return Job(
        name, letter, before.task, before.total, last, said, options, ending, resumes, started
    )

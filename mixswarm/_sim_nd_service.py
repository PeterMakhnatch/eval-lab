import contextlib
import hashlib
import json
import os
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from types import SimpleNamespace
from typing import IO, Any

from mixswarm import nd_places, nd_run
from mixswarm._sim_nd_jobs import NUDGES, Job, base_job, grade_job, hashed, new_chat

START_TIME = 1_800_000_000
SECONDS_MAX = 7 * 3600
HANG_SECONDS = 10 * 24 * 3600
NO_TRIAL = ("crash", "silent", "timeout")
LOST_KINDS = (
    *NO_TRIAL,
    "exception",
    "exception without a message",
    "failed seat",
    "no reward",
    "grader failed",
    "test option",
    "other model",
    "no record",
    "no evaluation",
    "patch not applied",
    "cancelled chat",
    "no token count",
    "no token count at a complete",
)
UNREADABLE = "death, trial not readable"
NO_RESULT = "death before the result of the trial"
OLD_OUTPUT = "output of an older runner"
EXCEPTIONS = {
    "exception": {"exception_type": "MadeUp", "exception_message": "made up\nin 2 lines"},
    "exception without a message": {"exception_type": "MadeUp", "exception_message": ""},
}
LIMITS = (90, 300)
DEPTH_LIMIT = 300
CHATS = ("base", "fresh", "freshtold", "swap")
LATE_KINDS = ("torn", "death after the trial", "timeout after the trial")
LATE_KINDS += (UNREADABLE, NO_RESULT, OLD_OUTPUT)
BASE_KINDS = ("no complete", "first patch lost", "second patch lost")
LANE_FAULTS = (
    *(f"lane run: {kind}" for kind in (*LOST_KINDS, *LATE_KINDS, *BASE_KINDS)),
    "lane run: later patch lost",
    "lane kill",
    "lane kill beside a live runner",
    "lane stop file",
    "lane quota",
    "lane start with a low quota value",
    "lane rival",
)
STEP_OPTIONS = {
    "grade": {},
    "grade2": {},
    "grade3": {},
    "grade4": {},
    "grade5": {},
    "base": {},
    "fresh": {"earlier": "hidden"},
    "fresh2": {"earlier": "hidden"},
    "fresh3": {"earlier": "hidden"},
    "fresh_b": {"earlier": "hidden"},
    "freshtold": {"earlier": "told"},
    "freshtold_b": {"earlier": "told"},
    "swap": {"earlier": "hidden"},
}


def spoil_record(kind: str, record: dict) -> None:
    seat = record["seats"][0]
    if kind == "cancelled chat":
        seat["ending"] = "cancelled"
    if kind.startswith("no token count"):
        moments = seat.get("completes") or []
        at_moment = kind.endswith("complete") and record["options"].get("nudge") and moments
        spoiled = moments[0] if at_moment else seat
        spoiled["tokens"]["output_tokens"] = None


class Killed(BaseException):
    pass


@dataclass
class Killer:
    kill_at: int = 0
    writes: int = 0
    watch: Callable[[], None] = lambda: None
    paused: bool = False

    def tick(self) -> None:
        self.watch()
        if self.paused:
            return
        self.writes += 1
        if self.writes == self.kill_at:
            raise Killed


@dataclass
class Purchase:
    label: str
    number: int
    ended: bool = False
    lost: bool = False


@dataclass
class Service:
    seed: str
    home: Path
    killer: Killer
    require: Callable[[str, bool, object], None]
    note: Callable[[str], None]
    lost_rate: float
    design: int
    now: float = START_TIME
    quota: float = 0.1
    known_quota: float = 0.1
    reply_seconds: int = 300
    rival: Callable[[], None] = lambda: None
    quota_after: int = 0
    stop_after: int = 0
    orphan_at: int = 0
    stop_asked: bool = False
    jobs: dict[str, Job] = field(default_factory=dict)
    origins: dict[str, tuple[str, int]] = field(default_factory=dict)
    bought: list[Purchase] = field(default_factory=list)
    counted: dict[str, str] = field(default_factory=dict)
    orphan: tuple[int, bytes] | None = None
    broken: tuple[Path, str] | None = None
    bought_when_broken: int = 0

    def kind_of(self, label: str, number: int) -> str:
        rng = Random(hashed(self.seed, label, number))
        if rng.random() < self.lost_rate:
            kind = rng.choice(LOST_KINDS)
            grades = label.rsplit("-", 1)[1].startswith("grade")
            return "patch not applied" if grades and kind.startswith("no token") else kind
        if label.endswith("-base") and rng.random() < 0.3:
            later = ("later patch lost",) * 3 if self.design == 6 else ()
            return rng.choice((*BASE_KINDS, *later))
        return rng.choice(LATE_KINDS) if rng.random() < 0.15 else "good"

    def run(self, command: list[str], *, stdout: IO[bytes], timeout: float, **_: Any) -> Any:
        assert command[1:4] == ["-B", "-m", "mixswarm.nd_run"]
        label, number = Path(stdout.name).stem.removeprefix("nd-").rsplit("-try", 1)
        purchase = Purchase(label, int(number))
        self.before(purchase)
        options = nd_run.parser_of().parse_args(command[4:])
        places = nd_places.read(options)
        try:
            nd_run.check(options, places)
            taken = ""
        except nd_run.RunError as error:
            taken = str(error)
        self.require("the_runner_takes_the_words", not taken, (label, taken))
        self.check_words(label, options)
        self.killer.tick()
        self.rival()
        kind = self.kind_of(label, int(number))
        self.note(kind)
        self.pass_time(kind, label, timeout)
        code, text = self.work(purchase, kind, options, places, stdout)
        if len(self.bought) == self.orphan_at:
            self.orphan = (os.dup(stdout.fileno()), text)
            self.note("lane kill beside a live runner")
            raise Killed
        self.say(stdout, text)
        self.end(purchase, kind)
        self.killer.tick()
        if kind.startswith("timeout"):
            raise subprocess.TimeoutExpired(command, timeout)
        return SimpleNamespace(returncode=code)

    def say(self, stdout: IO[bytes], text: bytes) -> None:
        for part in (text[: len(text) // 2], text[len(text) // 2 :]):
            stdout.write(part)
            stdout.flush()
            self.killer.tick()

    def pass_time(self, kind: str, label: str, timeout: float) -> None:
        usual = 60 + Random(hashed(self.seed, label)).randrange(SECONDS_MAX - 60)
        needed = HANG_SECONDS if kind.startswith("timeout") else usual
        spent = min(needed, timeout)
        self.require("a_runner_has_its_time_limit", spent <= SECONDS_MAX, (label, spent))
        self.now += spent

    def before(self, purchase: Purchase) -> None:
        live = self.orphan is not None
        detail = (purchase.label, purchase.number)
        self.require("no_second_runner_beside_a_live_one", not live, detail)
        asked = self.stop_asked or self.known_quota >= 0.70
        self.require("no_try_after_the_stop", not asked, detail)
        good = purchase.label not in self.counted
        self.require("a_counted_step_is_never_bought_again", good, detail)
        self.bought.append(purchase)

    def end(self, purchase: Purchase, kind: str) -> None:
        purchase.ended, purchase.lost = True, kind in LOST_KINDS
        if kind not in (*NO_TRIAL, "no record"):
            self.known_quota = max(self.known_quota, self.quota)
        if len(self.bought) == self.stop_after:
            (self.home / "STOP-ND").write_text("")
            self.stop_asked = True
            self.note("lane stop file")

    def end_orphan(self) -> None:
        assert self.orphan is not None
        handle, text = self.orphan
        os.write(handle, text)
        os.close(handle)
        self.orphan = None
        last = self.bought[-1]
        self.end(last, self.kind_of(last.label, last.number))

    def check_words(self, label: str, options: Any) -> None:
        unit, step = label.rsplit("-", 1)
        letter, rest = unit.split("-", 1)
        task, run = rest.rsplit("-", 1)
        seat = "G" if step.startswith("grade") else letter
        seat = {"S": "O", "O": "S"}[letter] if step == "swap" else seat
        good = (options.seats, options.task, options.run) == (seat, task, int(run))
        good = good and options.queue == "off" and options.steps_max == (5 if seat == "G" else 200)
        nudges = NUDGES[self.design] if step == "base" else (0, 0)
        good = good and (options.nudge, options.nudge_told) == nudges
        good = good and (seat == "G" or options.reply_seconds == self.limit_of(unit, step))
        good = good and all(
            getattr(options, key) == word for key, word in STEP_OPTIONS[step].items()
        )
        self.require("each_step_has_its_treatment", good, (label, vars(options)))
        self.check_patch(unit, step, options.start_patch)

    def recorded_limit(self, unit: str, step: str) -> int:
        assert step in CHATS
        return Random(hashed(self.seed, unit, step, "limit")).choice(LIMITS)

    def limit_of(self, unit: str, step: str) -> int:
        if step in ("fresh2", "fresh3"):
            return DEPTH_LIMIT
        if step.endswith("_b"):
            return self.recorded_limit(unit, step.removesuffix("_b"))
        return self.reply_seconds

    def mend(self) -> None:
        assert self.broken is not None
        path, text = self.broken
        path.write_text(text)
        self.broken = None

    def check_patch(self, unit: str, step: str, patch: Path | None) -> None:
        if step == "base":
            self.require("each_arm_starts_from_the_saved_patch", patch is None, step)
            return
        before = {"fresh2": "fresh", "fresh3": "fresh2"}.get(step, "base")
        counted = f"{unit}-{before}" in self.counted
        self.require("a_lost_run_is_never_counted", counted, (unit, step, before))
        source = self.jobs[self.counted[f"{unit}-{before}"]]
        self.require("a_unit_without_a_first_complete_has_no_arm", bool(source.said), unit)
        number = int(step[5:] or 1) if step.startswith("grade") else 1
        saved = len(source.said) >= number and source.said[number - 1].saved
        found = patch.read_bytes() if patch is not None and patch.is_file() else b""
        good = saved and hashlib.sha256(found).hexdigest() == source.patch_sha(number)
        self.require("each_arm_starts_from_the_saved_patch", good, (unit, step, str(patch)))

    def job(self, purchase: Purchase, kind: str, options: Any) -> Job:
        rng = Random(hashed(self.seed, purchase.label, purchase.number, "job"))
        stamp = datetime.fromtimestamp(self.now, UTC)
        mark = f"u{hashed(purchase.label, purchase.number)[:8]}"
        name = nd_run.job_name(nd_run.shape_of(options), options, stamp, mark)
        unit, step = purchase.label.rsplit("-", 1)
        letter, task = options.seats, options.task
        if step == "base":
            least = {"second patch lost": 2, "later patch lost": 3}.get(kind, 1)
            said = 0 if kind == "no complete" else rng.randrange(least, NUDGES[self.design][0] + 2)
            made = base_job(rng, name, letter, task, self.design, said)
            spot = {"first patch lost": 0, "second patch lost": 1}.get(kind)
            spot = rng.randrange(2, min(said, 5)) if kind == "later patch lost" else spot
            if spot is not None:
                moments = list(made.said)
                moments[spot] = replace(moments[spot], saved=False)
                made = replace(made, said=tuple(moments))
            limit = {"reply_seconds": self.recorded_limit(unit, step)}
            return replace(made, options=made.options | limit)
        base = self.jobs[self.counted[f"{unit}-base"]]
        if step.startswith("grade"):
            return grade_job(rng, name, base, int(step[5:] or 1))
        before = {"fresh2": "fresh", "fresh3": "fresh2"}.get(step)
        source = self.jobs[self.counted[f"{unit}-{before}"]] if before else base
        made = new_chat(rng, name, letter, source, options.earlier == "told", rng.random() < 0.7)
        if step not in CHATS:
            return made
        limit = {"reply_seconds": self.recorded_limit(unit, step)}
        return replace(made, options=made.options | limit)

    def work(
        self, purchase: Purchase, kind: str, options: Any, places: Any, stdout: IO[bytes]
    ) -> tuple[int, bytes]:
        if kind == "silent":
            return 137, b""
        job = self.job(purchase, kind, options)
        if 0 < self.quota_after <= len(self.bought) and kind not in (*NO_TRIAL, "no record"):
            self.quota, self.quota_after = 0.75, 0
            self.note("lane quota")
        job = replace(job, quota=self.quota, failed=kind == "failed seat")
        self.require("each_job_name_is_new", job.name not in self.jobs, job.name)
        self.jobs[job.name] = job
        self.origins[job.name] = (purchase.label, purchase.number)
        self.say(stdout, f"job {job.name} starts\n".encode())
        if kind == "crash":
            return 1, b"RUN FAILED: RunError: no trial\n"
        if kind == "timeout":
            return 137, b""
        trial = places.jobs / job.name / "trial"
        self.write_trial(job, kind, trial)
        if kind not in LOST_KINDS:
            self.counted[purchase.label] = job.name
        if kind.endswith("after the trial"):
            return 137, b""
        if kind == UNREADABLE:
            record = trial / "agent" / "swarm-record.json"
            text = record.read_text()
            self.broken, self.bought_when_broken = (record, text), len(self.bought)
            record.write_text(text[: len(text) // 2])
            return 137, b""
        if kind == NO_RESULT:
            result = trial / "result.json"
            self.broken, self.bought_when_broken = (result, result.read_text()), len(self.bought)
            result.unlink()
            return 137, b""
        row = nd_run.look(trial)
        if kind == OLD_OUTPUT:
            del row["evaluation"]["agent_patch_applied"]
        text = f"{json.dumps(row, indent=1)}\n"
        if kind == "torn":
            return 137, text[: len(text) // 2].encode()
        line = nd_run.ended_line(nd_run.shape_of(options), options, row)
        return 0, f"{text}{line}\n".encode()

    def write_trial(self, job: Job, kind: str, trial: Path) -> None:
        for name in ("agent", "verifier"):
            (trial / name).mkdir(parents=True)
        for number, moment in enumerate(job.said, 1):
            if moment.saved:
                patch = trial / "agent" / f"swarm-complete-a0-{number}.patch"
                patch.write_text(job.patch_text(number))
        record, applied = job.record(), {"agent_patch_applied": kind != "patch not applied"}
        if kind == "test option":
            record["options"]["test_empty_calls"] = [1]
        if kind == "other model":
            record["seats"][0]["models_seen"] = record["seats"][0]["model"] = "other"
        spoil_record(kind, record)
        if kind != "no record":
            (trial / "agent" / "swarm-record.json").write_text(json.dumps(record))
        if kind != "no evaluation":
            (trial / "verifier" / "eval.json").write_text(json.dumps(job.verdict() | applied))
        if kind != "no reward":
            reward: dict[str, object] = {"n_resolved": len(job.end.bugs), "n_subtasks": job.total}
            reward["grader_failed"] = int(kind == "grader failed")
            (trial / "verifier" / "reward.json").write_text(json.dumps(reward))
        problem = EXCEPTIONS.get(kind)
        (trial / "result.json").write_text(json.dumps({"exception_info": problem}))
        job.write(self.home / "runs")

    def lost_tries(self) -> Counter:
        return Counter(one.label for one in self.bought if one.ended and one.lost)

    def close(self) -> None:
        if self.orphan is not None:
            with contextlib.suppress(OSError):
                os.close(self.orphan[0])

import json
import random
import tempfile
from datetime import timedelta
from pathlib import Path

from midgame import disk, export, runner_jobs, screen
from midgame._sim_disk import RUNS, put_job
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer
from midgame._sim_screen_ids import calm_world, run_act
from midgame._sim_screen_world import START, World
from midgame.runner_jobs import Jobs, RunPlaces
from midgame.screen_server import Server, ServerError
from midgame.screen_state import ScreenState

JOB = "st-a"
FULL = "cannot write: No space left on device"
FOREVER = 100
CASES = ((9000, 9000, 0, 0, 0), (9000, 9000, 0, 9000), (9000, 4000, 0, 0), (9000, 9000, 9000))
LOST = "a_full_disk_leaves_its_measure"
WORLDS = 4


class FullServer(Server):
    def __init__(self, places: RunPlaces, frees: list[int], after: int):
        super().__init__(places)
        self.frees, self.after, self.at = frees, after, 0
        self.told: list[str] = []

    def now(self):
        return START + timedelta(seconds=30 * self.at)

    def say(self, text: str) -> None:
        self.told.append(text)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.at += 1
        if self.at == len(self.frees):
            path = Path(self.places.jobs) / JOB / "result.json"
            path.write_text(json.dumps({"finished_at": self.now().isoformat()}))

    def disk_mb(self) -> int:
        if self.at < len(self.frees):
            return self.frees[self.at]
        return 0 if self.at < len(self.frees) + self.after else 9000

    def alive(self, job: str) -> bool:
        return job == JOB and self.at < len(self.frees)

    def harbor_runs(self) -> list[str]:
        return []

    def write(self, path: str, text: str) -> None:
        if self.disk_mb() == 0:
            raise ServerError(FULL)
        super().write(path, text)

    def append(self, path: str, text: str) -> None:
        if self.disk_mb() == 0:
            raise ServerError(FULL)
        super().append(path, text)


def check_runner(result: Result, frees: list[int], after: int) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home = Path(raw).resolve()
        path = put_job(home, "ENOSPC", "agent", "")
        experiment = home / "experiment"
        experiment.mkdir()
        (experiment / "allowlist.json").write_text("{}")
        server = FullServer(RunPlaces(str(home), ""), frees, after)
        jobs = Jobs(server, RunPlaces(str(home), ""), experiment, None)
        jobs.save()
        told = ""
        try:
            jobs.run_job(path)
        except ServerError as error:
            told = str(error)
        case = (frees, after, told, server.told[-3:])
        if after == FOREVER:
            line = told.rsplit(": ", 1)[-1]
            good = "add this line to" in told and disk.lows_of(line) == {JOB: 0}
            result.require("disk.watch", "a_disk_that_stays_full_is_told", good, case)
            log = home / "runner" / "disk.log"
            log.write_text((log.read_text() if log.exists() else "") + line + "\n")
        rule = disk.rule_of(home, JOB, experiment / "allowlist.json")
        rows = export.job_rows(path, None, rule)
        lost = sum(row["unmeasured_reason"] == "disk" for row in rows)
        good = rule.low_mb == min(frees) and lost == (min(frees) < disk.DISK_WATCH_MIN_MB)
        good = good and len(rows) == RUNS
        result.require("disk.watch", LOST, good, (*case, rule, lost))
        result.scenarios += 1


class FullScreenServer(FakeServer):
    def __init__(self, world: World, after: int):
        super().__init__(world)
        self.after, self.marked = after, ""

    def do_launch(self, job: str) -> None:
        super().do_launch(job)
        if self.marked:
            return
        process, minute = self.world.processes[job], timedelta(minutes=1)
        for trial in process.trials:
            trial.end = min(trial.end, process.end - minute)
        trial = process.trials[-1]
        trial.fault, trial.passed, trial.steps, self.marked = "disk_record", False, 9, trial.name
        self.world.fill = (process.end - 9 * minute, process.end + self.after * minute, 0)

    def write(self, path: str, text: str) -> None:
        if self.world.free_disk() == 0:
            self.write_failed = True
            raise ServerError(FULL)
        super().write(path, text)


def check_screen(result: Result, seed: int, after: int) -> None:
    world = calm_world(seed, False)
    server = FullScreenServer(world, after)
    code, told = run_act(world, server)
    case = (seed, after, code, told[-400:])
    if after == FOREVER:
        good = code == screen.SERVER and "make room and set disk_min_mb of current" in told
        result.require("disk.watch", "a_disk_that_stays_full_is_told", good, case)
        return
    rows = [json.loads(line) for line in world.files.get(world.places.ledger, "").splitlines()]
    reasons = [row["unmeasured_reason"] for row in rows if row["trial"] == server.marked]
    good = code == screen.DISK_WATCH and reasons == ["disk"]
    result.require("disk.watch", LOST, good, (*case, reasons))
    result.scenarios += 1


def watch_world(result: Result) -> None:
    rng = random.Random(f"midgame-watch/{result.seed}")
    chosen = [list(case) for case in CASES]
    for _ in CASES:
        polls = [rng.choice((9000, 6000, 5119, 0)) for _ in range(rng.randint(1, 6))]
        chosen.append([9000, *polls])
    for frees in chosen:
        for after in (0, 5, FOREVER) if frees[-1] == 0 else (0,):
            check_runner(result, frees, after)
    for turn in range(WORLDS):
        check_screen(result, result.seed * SEED_STEP + turn, (-3, 0, 5, FOREVER)[turn])


def forgets_the_low(self: Jobs, job: str) -> None:
    self.server.append(self.places.disk_log, f"t {job} {self.server.disk_mb()}\n")
    self.unlogged.pop(job, None)


def writes_first(self: ScreenState, job: object) -> None:
    current, free = self.state["current"], self.server.disk_mb()
    if free < disk.DISK_WATCH_MIN_MB and not self.watch_fired:
        self.watch_fired, self.stop_due = True, "disk watch"
    try:
        self.write_stop()
        current["disk_min_mb"] = min(free, current["disk_min_mb"] or free)
        self.save()
    except ServerError as error:
        self.server.say(f"{job}: {error}")


def watch_cases(result: Result) -> None:
    for bug, wanted in (
        ((runner_jobs.Jobs, "log_low", forgets_the_low), LOST),
        ((runner_jobs.Jobs, "keep_low", lambda *_: None), LOST),
        ((ScreenState, "watch_disk", writes_first), LOST),
        ((screen.Screen, "keep_low", lambda *_: None), "wrong graded value"),
    ):
        planted, told = Result(result.seed), ""
        try:
            with patched(bug):
                watch_world(planted)
        except AssertionError as error:
            told = str(error).split(" for a run")[0]
        seen = {told, *(violation.invariant for violation in planted.violations)}
        result.require("disk.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))

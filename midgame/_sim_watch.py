import contextlib
import errno
import json
import random
import tempfile
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

from midgame import disk, export, runner_jobs, screen, screen_server
from midgame._sim_disk import RUNS, put_job
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer
from midgame._sim_screen_ids import calm_world, run_act
from midgame._sim_screen_world import START, World
from midgame.runner_jobs import Jobs, RunPlaces
from midgame.runs import Job
from midgame.screen_server import Server, ServerError
from midgame.screen_state import ScreenState

JOB = "st-a"
FULL = "cannot write: No space left on device"
FOREVER = 100
CASES = ((9000, 9000, 0, 0, 0), (9000, 9000, 0, 9000), (9000, 4000, 0, 0), (9000, 9000, 9000))
LOST = "a_full_disk_leaves_its_measure"
OVERDUE = "a_job_over_its_limit_leaves_its_measure"
OVER = timedelta(hours=2)
REAL_KEEP, REAL_SCREEN_KEEP = Jobs.keep_low, screen.Screen.keep_low
PARTIAL = "a_part_of_a_line_does_not_stay"
WORLDS = 4


class FullServer(Server):
    def __init__(self, places: RunPlaces, frees: list[int], after: int):
        super().__init__(places)
        self.frees, self.after, self.at, self.overdue = frees, after, 0, False
        self.told: list[str] = []

    def now(self):
        return START + timedelta(seconds=30 * self.at)

    def say(self, text: str) -> None:
        self.told.append(text)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.at += 1
        if self.at == len(self.frees) and not self.overdue:
            path = Path(self.places.jobs) / JOB / "result.json"
            path.write_text(json.dumps({"finished_at": self.now().isoformat()}))

    def disk_mb(self) -> int:
        if self.at < len(self.frees):
            return self.frees[self.at]
        return 0 if self.at < len(self.frees) + self.after else 9000

    def alive(self, job: str) -> bool:
        return job == JOB and (self.overdue or self.at < len(self.frees))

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


def full_jobs(home: Path, frees: list[int], after: int) -> tuple[Path, FullServer, Jobs]:
    path = put_job(home, "ENOSPC", "agent", "")
    experiment = home / "experiment"
    experiment.mkdir()
    (experiment / "allowlist.json").write_text("{}")
    server = FullServer(RunPlaces(str(home), ""), frees, after)
    jobs = Jobs(server, RunPlaces(str(home), ""), experiment, None)
    jobs.save()
    return path, server, jobs


def check_overdue(result: Result, frees: list[int], after: int) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home = Path(raw).resolve()
        path, server, jobs = full_jobs(home, frees, after)
        server.overdue = True
        limit = runner_jobs.POLL_SEC * (len(frees) - 1)
        code, told = None, ""
        with patched((runner_jobs, "time_limit", lambda _: limit)):
            try:
                jobs.run_job(path)
            except runner_jobs.Stop as stop:
                code, told = stop.code, str(stop)
            except ServerError as error:
                told = str(error)
        low = disk.rule_of(home, JOB, home / "experiment" / "allowlist.json").low_mb
        good = code == runner_jobs.LONG and low == min(frees)
        if after == FOREVER:
            line = told.rsplit(": ", 1)[-1]
            good = "add this line to" in told and disk.lows_of(line) == {JOB: 0}
        case = (frees, after, code, low, told)
        result.require("disk.watch", OVERDUE, good, case)
        result.scenarios += 1


def check_runner(result: Result, frees: list[int], after: int) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home = Path(raw).resolve()
        path, server, jobs = full_jobs(home, frees, after)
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
        rule = disk.rule_of(home, JOB, home / "experiment" / "allowlist.json")
        rows = export.job_rows(path, None, rule)
        lost = sum(row["unmeasured_reason"] == "disk" for row in rows)
        good = rule.low_mb == min(frees) and lost == (min(frees) < disk.DISK_WATCH_MIN_MB)
        good = good and len(rows) == RUNS
        result.require("disk.watch", LOST, good, (*case, rule, lost))
        result.scenarios += 1


class FullScreenServer(FakeServer):
    def __init__(self, world: World, after: int, overdue: bool):
        super().__init__(world)
        self.after, self.marked, self.overdue = after, "", overdue

    def do_launch(self, job: str) -> None:
        super().do_launch(job)
        if self.marked:
            return
        process, minute = self.world.processes[job], timedelta(minutes=1)
        limit = process.end
        if self.overdue:
            limit = process.begin + timedelta(hours=self.world.hours)
            process.end = limit + OVER
        for trial in process.trials:
            trial.end = min(trial.end, limit - minute)
        trial = process.trials[-1]
        trial.fault, trial.passed, trial.steps, self.marked = "disk_record", False, 9, trial.name
        self.world.fill = (limit - 9 * minute, limit + self.after * minute, 0)

    def write(self, path: str, text: str) -> None:
        if self.world.free_disk() == 0:
            self.write_failed = True
            raise ServerError(FULL)
        super().write(path, text)


class ShortFile:
    def __init__(self, file: Any, part: int, raises: bool):
        self.file, self.part, self.raises = file, part, raises

    def __enter__(self) -> "ShortFile":
        return self

    def __exit__(self, *_: object) -> None:
        self.file.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.file, name)

    def write(self, data: Any) -> int:
        done = self.file.write(data[: self.part])
        if self.raises:
            raise OSError(errno.ENOSPC, FULL)
        return done


@contextlib.contextmanager
def short_open(part: int, raises: bool) -> Iterator[None]:
    def opened(*args: Any, **more: Any) -> ShortFile:
        return ShortFile(open(*args, **more), part, raises)

    assert "open" not in vars(screen_server)
    vars(screen_server)["open"] = opened
    try:
        yield
    finally:
        del vars(screen_server)["open"]


def check_partial(result: Result, old: str, line: str, part: int, raises: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        log, told = Path(raw).resolve() / "disk.log", ""
        log.write_text(old)
        server = Server(RunPlaces(raw, ""))
        try:
            with short_open(part, raises):
                server.append(str(log), line)
        except ServerError as error:
            told = str(error)
        kept = log.read_text()
        server.append(str(log), line)
        whole = old if old.endswith("\n") or not old else old + "\n"
        good = told != "" and kept == old and log.read_text() == whole + line
        good = good and disk.lows_of(log.read_text())[JOB] == 0
        case = (old, line, part, raises, told, kept, log.read_text())
        result.require("disk.watch", PARTIAL, good, case)


def check_partials(result: Result) -> None:
    line = f"{START.isoformat()} {JOB} 0\n"
    for old in ("", f"{START.isoformat()} {JOB} 9000\n", f"{START.isoformat()} {JOB}"):
        for part in (0, 1, len(line) // 2, len(line) - 2, len(line) - 1):
            for raises in (False, True):
                check_partial(result, old, line, part, raises)
        result.scenarios += 1


def check_screen(result: Result, seed: int, after: int, overdue: bool) -> None:
    world, rule = calm_world(seed, False), OVERDUE if overdue else LOST
    server = FullScreenServer(world, after, overdue)
    code, told = run_act(world, server)
    case = (seed, after, code, told[-200:])
    if after == FOREVER:
        good = code == screen.SERVER and "make room and set disk_min_mb of current" in told
        result.require("disk.watch", "a_disk_that_stays_full_is_told", good, case)
        return
    rows = [json.loads(line) for line in world.files.get(world.places.ledger, "").splitlines()]
    reasons = [row["unmeasured_reason"] for row in rows if row["trial"] == server.marked]
    good = code == screen.DISK_WATCH and reasons == ["disk"]
    if overdue:
        done = json.loads(world.files[world.places.state])["jobs"][:1]
        good = good and [(job["timed_out"], job["disk_min_mb"]) for job in done] == [(True, 0)]
    result.require("disk.watch", rule, good, (reasons, *case))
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
            check_overdue(result, frees, after)
    check_partials(result)
    for turn in range(WORLDS):
        for overdue in (False, True):
            check_screen(result, result.seed * SEED_STEP + turn, (-3, 0, 5, FOREVER)[turn], overdue)


def forgets_the_low(self: Jobs, job: str) -> None:
    self.server.append(self.places.disk_log, f"t {job} {self.server.disk_mb()}\n")
    self.unlogged.pop(job, None)


def leaves_the_part(file: Any, data: bytes) -> None:
    if file.write(data) != len(data):
        raise OSError(errno.ENOSPC, FULL)


def after_its_end(self: Jobs, job: str) -> None:
    if not self.alive(job):
        REAL_KEEP(self, job)


def after_the_stop(self: screen.Screen, job: Job) -> None:
    if not self.server.alive(job.name):
        REAL_SCREEN_KEEP(self, job)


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
        ((runner_jobs.Jobs, "keep_low", after_its_end), OVERDUE),
        ((screen_server, "add_whole", leaves_the_part), PARTIAL),
        ((screen.Screen, "keep_low", after_the_stop), OVERDUE),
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

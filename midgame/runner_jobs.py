import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from midgame import freeze
from midgame.desk import Dead, Desk, missing_retries, write_again
from midgame.disk import DISK_WATCH_MIN_MB
from midgame.driver import STATE_MB_FROZEN, STATE_MB_TOP
from midgame.export import expected_cells, job_ended
from midgame.runs import moment, parse
from midgame.screen import (
    BUSY,
    DISK,
    DISK_WATCH,
    GUARD_TRIES,
    GUARD_WAIT_SEC,
    LAUNCH_GRACE_SEC,
    LAUNCH_GRACE_TRIES,
    MEMORY,
    POLL_SEC,
    QUOTA,
    SERVER,
    SETUP,
    STOPPED,
    quota_problems,
)
from midgame.screen_guards import room_problems
from midgame.screen_rows import read_quota
from midgame.screen_server import Places, Server, ServerError
from midgame.screen_state import WATCH_MARK

NOT_FINAL, SAYS_STOP, NO_PERMISSION, TASK_LEFT, GATE_OPEN, DIED, LONG, RETRY_HELD = range(12, 20)
CODES = {
    SETUP: "setup or driver refusal",
    DISK: "less than 20 GB of disk free",
    MEMORY: "memory low",
    BUSY: "another copy or an own harbor run is alive",
    QUOTA: "weekly quota",
    STOPPED: "stop file",
    SERVER: "error of the server or of docker",
    DISK_WATCH: "disk watch",
    NOT_FINAL: "screen not final",
    SAYS_STOP: "screen says stop",
    NO_PERMISSION: "no permission",
    TASK_LEFT: "a task left the test",
    GATE_OPEN: "a gate is unmeasured",
    DIED: "a job died",
    LONG: "a job is over its time limit",
    RETRY_HELD: "too many lost runs for a retry",
}
LIMIT_MIN_SEC, RUN_LIMIT_SEC, AT_ONCE = 3 * 3600, 15 * 60, 3
LOST_MIN = 8
NEXT_START = "next start"
EMPTY: dict[str, Any] = {
    "version": 1,
    "step": "",
    "job": "",
    "started": {},
    "limit_from": {},
    "ended": [],
    "removed": [],
    "accepted": 0,
    "state_mb_max": STATE_MB_FROZEN,
    "disk_min_mb": {},
}


class Stop(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        assert code in CODES
        self.code = code


@dataclass(frozen=True)
class RunPlaces(Places):
    @property
    def folder(self) -> str:
        return f"{self.home}/runner"

    @property
    def disk_log(self) -> str:
        return f"{self.folder}/disk.log"

    @property
    def sizes(self) -> str:
        return f"{self.folder}/sizes.json"

    @property
    def permission(self) -> str:
        return f"{self.home}/supervisor-test/POOL-ALLOWED"

    def retry_permission(self, kind: str) -> str:
        return f"{self.home}/supervisor-test/RETRY-ALLOWED-{kind}"

    def config(self, job: str) -> str:
        return f"{self.home}/{job}.json"


def time_limit(runs: int) -> int:
    assert runs > 0
    return max(LIMIT_MIN_SEC, runs * RUN_LIMIT_SEC // AT_ONCE)


def held_text(rows: list[dict]) -> str:
    lost = [row for row in rows if not row["graded"]]
    states = {row["state"] for row in lost} - {row["state"] for row in rows if row["graded"]}
    many = len(lost) > LOST_MIN and 10 * len(lost) > len(rows)
    if not states and not many:
        return ""
    reasons = Counter(row["unmeasured_reason"] for row in lost)
    counts = ", ".join(f"{name} {count}" for name, count in sorted(reasons.items()))
    text = f"{len(lost)} of {len(rows)} runs are unmeasured ({counts})"
    return f"{text}, {len(states)} states have no graded run"


def read_state(server: Server, places: Places) -> dict:
    text = server.read(places.state)
    state = json.loads(json.dumps(EMPTY)) if text is None else parse(text)
    if isinstance(state, dict):
        state.setdefault("state_mb_max", STATE_MB_FROZEN)
    if not isinstance(state, dict) or set(state) != set(EMPTY) or state["version"] != 1:
        raise Stop(SETUP, f"{places.state} is not readable")
    limit = state["state_mb_max"]
    if type(limit) is not int or not STATE_MB_FROZEN <= limit <= STATE_MB_TOP:
        raise Stop(SETUP, f"{places.state} has a wrong size limit: {limit}")
    return state


def limit_lines(state: dict) -> list[str]:
    limit = state["state_mb_max"]
    text = f"size limit for a stored state: {limit} MB (frozen value {STATE_MB_FROZEN} MB)"
    return [text] if limit != STATE_MB_FROZEN else []


class Jobs:
    def __init__(self, server: Server, places: RunPlaces, experiment: Path, since: datetime | None):
        self.server, self.places, self.experiment = server, places, experiment
        self.since = since
        self.state = read_state(server, places)
        self.stop_due = ""
        self.unlogged: dict[str, int] = {}

    @property
    def desk(self) -> Desk:
        return Desk(Path(self.places.home), self.experiment)

    @property
    def dead(self) -> Dead:
        return frozenset(self.state["ended"])

    def save(self) -> None:
        self.server.write(self.places.state, json.dumps(self.state, indent=1))

    def step(self, text: str) -> None:
        self.check_stop()
        if self.state["step"] != text:
            self.state["step"] = text
            self.save()
            self.server.say(text)

    def write_stop(self) -> None:
        if self.stop_due and self.server.read(self.places.stop) is None:
            self.server.write(self.places.stop, self.stop_due + "\n")
        self.stop_due = ""

    def check_stop(self) -> None:
        self.write_stop()
        text = self.server.read(self.places.stop)
        if text is not None:
            code = DISK_WATCH if text.startswith(WATCH_MARK) else STOPPED
            raise Stop(code, f"the stop file {self.places.stop} exists: {text.strip()}")

    def alive(self, job: str) -> bool:
        return self.server.alive(job) or job in self.server.harbor_runs()

    def wait_guards(self) -> None:
        problems: list[tuple[int, str]] = []
        told = ""
        for turn in range(GUARD_TRIES):
            self.check_stop()
            quota = read_quota(self.server, self.places, self.since)
            if quota.blind not in ("", told):
                self.server.say(quota.blind)
            told = quota.blind
            problems = quota_problems(quota.value)
            if problems:
                break
            busy = self.server.harbor_runs()
            problems = [(BUSY, f"a harbor run is alive: {', '.join(busy)}")] if busy else []
            problems += room_problems(self.server)
            if not problems:
                return
            if turn + 1 < GUARD_TRIES:
                self.server.say(f"wait {turn + 1} of {GUARD_TRIES - 1}: {problems[0][1]}")
                self.server.sleep(GUARD_WAIT_SEC)
        raise Stop(*problems[0])

    def was_launched(self, job: str) -> bool:
        written = (self.server.read(self.places.pid(job)) or "").strip()
        return bool(written) or self.server.exists(f"{self.places.jobs}/{job}")

    def appears(self, job: str) -> bool:
        for _ in range(LAUNCH_GRACE_TRIES):
            if self.was_launched(job):
                return True
            self.server.sleep(LAUNCH_GRACE_SEC)
        return False

    def check_freeze(self, job: str) -> None:
        problems = freeze.check(self.experiment)
        if problems:
            raise Stop(SETUP, f"{job} not started, the freeze check fails: {'; '.join(problems)}")

    def found(self, path: Path) -> bool:
        if not self.was_launched(path.stem) and not job_ended(path):
            return False
        self.server.say(f"{path.stem}: found again, not started")
        return True

    def launch(self, path: Path) -> None:
        job = path.stem
        started = job in self.state["started"]
        if started:
            self.appears(job)
        if self.found(path):
            return
        self.wait_guards()
        if self.found(path):
            return
        self.state["started"][job] = self.server.now().isoformat()
        self.state["job"] = job
        self.save()
        self.check_freeze(job)
        self.desk.check_agents(path)
        self.check_stop()
        if self.found(path):
            return
        self.server.say(f"{job}: start")
        self.server.launch(job)
        if not self.appears(job):
            text = f"{job} started but wrote no process number, look at {self.places.log(job)}"
            raise Stop(SERVER, text)

    def watch_disk(self, job: str) -> None:
        free, lows = self.server.disk_mb(), self.state["disk_min_mb"]
        self.unlogged[job] = min(free, self.unlogged.get(job, free))
        fell = free < lows.get(job, free + 1)
        if free < DISK_WATCH_MIN_MB:
            self.stop_due = f"{WATCH_MARK}: only {free} MB of disk was free during {job}"
            if lows.get(job, free + DISK_WATCH_MIN_MB) >= DISK_WATCH_MIN_MB:
                self.server.say(f"{self.stop_due}. No new job starts. {job} goes on")
        lows[job] = min(free, lows.get(job, free))
        try:
            self.write_stop()
            self.log_low(job)
            if fell:
                self.save()
        except ServerError as error:
            self.server.say(f"{job}: the disk watch cannot write, it tries again: {error}")

    def log_low(self, job: str) -> None:
        if job in self.unlogged:
            line = f"{self.server.now().isoformat()} {job} {self.unlogged[job]}\n"
            self.server.append(self.places.disk_log, line)
            del self.unlogged[job]

    def keep_low(self, job: str) -> None:
        for _ in range(GUARD_TRIES):
            if job not in self.unlogged:
                return
            try:
                self.log_low(job)
            except ServerError as error:
                self.server.say(f"{job}: the lowest free disk is not written yet: {error}")
                self.server.sleep(GUARD_WAIT_SEC)
        if job in self.unlogged:
            line = f"{self.server.now().isoformat()} {job} {self.unlogged[job]}"
            text = f"{job}: the lowest free disk is not written, make room"
            raise ServerError(f"{text} and add this line to {self.places.disk_log}: {line}")

    def wait_end(self, path: Path) -> None:
        job, state = path.stem, self.state
        runs = sum(expected_cells(json.loads(path.read_text(encoding="utf-8"))).values())
        if state["limit_from"].get(job) == NEXT_START:
            state["limit_from"][job] = self.server.now().isoformat()
            self.save()
        begin = moment(state["limit_from"].get(job) or state["started"][job])
        assert begin is not None
        limit = time_limit(runs)
        for _ in range(limit // POLL_SEC + 2):
            if not self.alive(job):
                return
            self.watch_disk(job)
            if self.server.now() >= begin + timedelta(seconds=limit):
                break
            self.server.sleep(POLL_SEC)
        self.keep_low(job)
        state["limit_from"][job] = NEXT_START
        self.save()
        text = f"{job} is over its limit of {limit / 3600:.1f} hours for {runs} runs"
        raise Stop(LONG, f"{text}. It was NOT stopped. The next start waits 1 more limit for it")

    def check_died(self, path: Path) -> None:
        if job_ended(path):
            return
        job = path.stem
        if self.server.exists(f"{self.places.jobs}/{job}"):
            text = f"{job} died before its end: look, then start again with --ended {job}"
            raise Stop(DIED, f"{text} (log: {self.places.log(job)})")
        self.server.write(self.places.pid(job), "")
        text = f"{job} died and made no job folder: the next start of the runner starts it again"
        raise Stop(DIED, f"{text} (log: {self.places.log(job)})")

    def run_job(self, path: Path) -> None:
        job = path.stem
        if not job_ended(path) and job not in self.dead:
            self.step(f"run {job}")
            self.launch(path)
            self.state["job"] = job
            self.state["started"].setdefault(job, self.server.now().isoformat())
            self.save()
            self.wait_end(path)
            self.keep_low(job)
            self.check_died(path)
        rows = [run.row for run in self.desk.runs(path, self.dead)]
        graded = sum(row["graded"] for row in rows)
        self.server.say(f"{job}: ended, {graded} of {len(rows)} runs are graded")

    def check_retry(self, desk: Desk, kind: str) -> None:
        first, *retries = desk.jobs(kind)
        if retries and all(job_ended(path) or path.stem in self.dead for path in retries):
            return
        text = held_text([run.row for run in desk.runs(first, self.dead)])
        permission = self.places.retry_permission(kind)
        if text and not self.server.exists(permission):
            raise Stop(RETRY_HELD, f"{first.stem}: {text}: look, then write {permission}")

    def run_kind(self, kind: str) -> None:
        self.run_job(self.desk.job(kind))
        desk = self.desk
        self.check_retry(desk, kind)
        if missing_retries(desk, kind, self.dead):
            self.step(f"write the retries of {kind}")
            write_again(desk, kind, self.dead)
        for path in self.desk.jobs(kind)[1:]:
            self.run_job(path)

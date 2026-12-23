from __future__ import annotations

import os
import random
import select
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import _supervisor
from ._supervisor import (
    NOT_REMOVED,
    NOT_STARTED,
    NOT_STOPPED,
    REMOVE_ROUNDS,
    STOP_SECONDS,
    STOP_SIGNALS,
    TICK_SECONDS,
    TIMED_OUT,
    Job,
)

SEEDS = (26122301, 26122302, 26122303)
WORLDS = 400
MAX_PLANS = 6
MAX_WORKERS = 3
HELPER_SECONDS = 90
DEADLINE_SECONDS = 45.0
MAX_READS = 64
LAUNCHER = """
import os, signal, sys
for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
    signal.signal(number, signal.SIG_IGN if number.name == sys.argv[1] else signal.SIG_DFL)
os.execv(sys.argv[2], sys.argv[2:])
"""
HOST = "import sys; from repo_suites import _supervisor as s; sys.exit(s.run_alone(s.Job('job', tuple(sys.argv[1:])), 'rs-owned-'))"
SLEEPER = f"""
import subprocess, sys, tempfile, time
code, depth = sys.argv[1], int(sys.argv[2])
tempfile.mkdtemp()
if depth > 1:
    subprocess.Popen([sys.executable, "-c", code, code, str(depth - 1)])
else:
    print("ready", flush=True)
time.sleep({HELPER_SECONDS})
"""
WAITER = f"import select, sys; select.select([sys.stdin], [], [], {HELPER_SECONDS})"
Trace = list[tuple[str, str, float]]


@dataclass(frozen=True)
class Plan:
    name: str
    ends: int | None
    status: int
    dies: int | None
    refused: bool


class _Fake:
    def __init__(self, world: _World, plan: Plan) -> None:
        self.world, self.plan, self.status = world, plan, plan.status
        self.exit_at = None if plan.ends is None else world.clock + plan.ends * TICK_SECONDS
        self.reaped = self.killed = self.zombie = False

    def _seen(self, limit: float) -> int | None:
        assert not self.reaped, (self.plan.name, "asked for its exit code after it was reaped")
        if self.exit_at is None or self.exit_at > limit:
            return None
        self.reaped = True
        self.world.trace.append(("reap", self.plan.name, max(self.world.clock, self.exit_at)))
        return self.status

    def poll(self) -> int | None:
        return self._seen(self.world.clock)

    def kill_group(self) -> None:
        assert not self.reaped, (self.plan.name, "signalled after it was reaped")
        self.world.trace.append(("kill", self.plan.name, self.world.clock))
        self.killed = True
        self.zombie = self.exit_at is not None and self.exit_at <= self.world.clock
        if not self.zombie:
            self.exit_at = None if self.plan.dies is None else self.world.clock + self.plan.dies * TICK_SECONDS
            self.status = -signal.SIGKILL

    def wait(self, seconds: float) -> int | None:
        assert seconds >= 0 and self.killed
        code = self._seen(self.world.clock + seconds)
        self.world.clock = self.world.clock + seconds if self.exit_at is None or code is None else max(self.world.clock, self.exit_at)
        return code


class _World:
    def __init__(self, plans: Sequence[Plan], workers: int, arrivals: Mapping[int, Sequence[int]]) -> None:
        self.plans = {plan.name: plan for plan in plans}
        self.workers, self.arrivals = workers, arrivals
        self.clock, self.sleeps = 0.0, 0
        self.received: list[int] = []
        self.started: list[str] = []
        self.children: dict[str, _Fake] = {}
        self.said: list[str] = []
        self.trace: Trace = []

    def now(self) -> float:
        return self.clock

    def sleep(self, seconds: float) -> None:
        assert seconds == TICK_SECONDS
        self.sleeps += 1
        self.clock += seconds
        self.received.extend(self.arrivals.get(self.sleeps, ()))

    def start(self, argv: Sequence[str], folder: Path, log: Path | None) -> _supervisor.Child:
        (name,) = argv
        assert name not in self.started and not self.received, (name, "started twice or after a signal")
        assert sum(not child.reaped for child in self.children.values()) < self.workers, (name, "too many at the same time")
        assert folder.name == name and (log is None or log.parent == folder.parent)
        self.started.append(name)
        self.trace.append(("start", name, self.clock))
        if self.plans[name].refused:
            raise OSError("the start was refused")
        self.children[name] = _Fake(self, self.plans[name])
        return self.children[name]

    def say(self, text: str) -> None:
        self.said.append(text)


class _Folder:
    def __init__(self, path: Path, rounds: int | None) -> None:
        self.name, self.rounds, self.calls = str(path), rounds, 0

    def cleanup(self) -> None:
        self.calls += 1
        if self.rounds is not None and self.calls >= self.rounds:
            shutil.rmtree(self.name)


def _plans(rng: random.Random) -> list[Plan]:
    return [Plan(f"job-{index}", rng.choice((None, 0, 1, 2, 5, 12)), rng.choice((0, 0, 0, 1, 3, -signal.SIGKILL)),
                 rng.choice((0, 0, 1, 4, 150, 250, None)), rng.random() < 0.1) for index in range(rng.randint(1, MAX_PLANS))]


def _arrivals(rng: random.Random) -> dict[int, list[int]]:
    arrivals: dict[int, list[int]] = {}
    for _ in range(rng.choice((0, 0, 1, 1, 2))):
        arrivals.setdefault(rng.randint(1, 16), []).append(rng.choice(STOP_SIGNALS))
    return arrivals


def _supervised(root: Path, plans: Sequence[Plan], workers: int, arrivals: Mapping[int, Sequence[int]], ticks: int,
                fault: int) -> tuple[_World, dict[str, int] | None, list[tuple[str, int, float]]]:
    world = _World(plans, workers, arrivals)
    reports: list[tuple[str, int, float]] = []

    def finished(job: Job, code: int, seconds: float, log: Path) -> None:
        assert log.parent == root and seconds >= 0
        reports.append((job.name, code, seconds))
        if len(reports) == fault:
            raise OSError("the report failed")

    try:
        codes = _supervisor.supervise([Job(plan.name, (plan.name,)) for plan in plans], root, workers, finished, world, world.received, ticks)
    except OSError:
        assert len(reports) == fault
        return world, None, reports
    return world, codes, reports


def _check_children(case: tuple[int, int], world: _World, reports: Sequence[tuple[str, int, float]]) -> None:
    for name, child in world.children.items():
        dies = world.plans[name].dies
        stoppable = child.zombie or (dies is not None and dies * TICK_SECONDS <= STOP_SECONDS)
        assert child.reaped == (stoppable or not child.killed), (case, name, "a child was left without a reason")
    alone = [name for name, child in world.children.items() if not child.killed]
    assert sorted(name for name, _, _ in reports) == sorted(alone), (case, reports, alone)
    refused = [f"{name}: could not be started" for name in world.started if name not in world.children]
    unstopped = [f"{name}: could not be stopped in {STOP_SECONDS:.0f} s" for name, child in world.children.items() if not child.reaped]
    assert world.said == [*refused, *unstopped], (case, world.said)


def _check_codes(case: tuple[int, int], world: _World, codes: Mapping[str, int], reports: Sequence[tuple[str, int, float]], ticks: int) -> None:
    cut = 128 + world.received[0] if world.received else TIMED_OUT
    names = list(world.plans)
    assert world.started == names[:len(world.started)] and world.sleeps <= ticks, (case, world.started, world.sleeps)
    assert len(world.started) == len(names) or world.received or world.sleeps == ticks, (case, "a job was not started without a reason")
    for name in names:
        status, child = world.plans[name].status, world.children.get(name)
        if name not in world.started:
            want = cut
        elif child is None:
            want = NOT_STARTED
        elif child.killed:
            want = cut if child.reaped else NOT_STOPPED
        else:
            want = status if status >= 0 else 128 - status
        assert codes[name] == want, (case, name, codes[name], want)
    assert all(codes[name] == code for name, code, _ in reports), (case, reports)


def _check_world(root: Path, case: tuple[int, int], rng: random.Random) -> None:
    plans, workers, arrivals = _plans(rng), rng.randint(1, MAX_WORKERS), _arrivals(rng)
    ticks, fault = rng.choice((1, 8, 40, 400)), rng.choice((0, 0, 0, 1, 2))
    world, codes, reports = _supervised(root, plans, workers, arrivals, ticks, fault)
    _check_children(case, world, reports)
    if codes is not None:
        _check_codes(case, world, codes, reports, ticks)
    again, same, repeated = _supervised(root, plans, workers, arrivals, ticks, fault)
    assert (again.trace, again.said, same, repeated) == (world.trace, world.said, codes, reports), (case, "2 runs of 1 seed differ")


def _check_removal(root: Path, case: tuple[int, int], rng: random.Random) -> None:
    names = [f"job-{index}" for index in range(rng.randint(1, MAX_PLANS))]
    kept = rng.sample(names, rng.randint(0, len(names)))
    rounds = rng.choice((1, 2, REMOVE_ROUNDS, REMOVE_ROUNDS + 1, None))
    path = root / f"folder-{case[0]}-{case[1]}"
    for name in ("", *kept):
        (path / name).mkdir(parents=True, exist_ok=True)
    folder, world = _Folder(path, rounds), _World([], 1, {})
    left = _supervisor.remove(folder, names, world)
    removed = rounds is not None and rounds <= REMOVE_ROUNDS
    assert left == ([] if removed else [name for name in names if name in kept] or names), (case, left, kept)
    message = f"{path}: could not be removed, it holds the temporary files of: {', '.join(left)}"
    assert path.exists() != removed and folder.calls == (rounds if removed else REMOVE_ROUNDS), (case, folder.calls)
    assert world.said == ([] if removed else [message]), (case, world.said)
    codes = {name: rng.choice((0, 0, 1, TIMED_OUT)) for name in names}
    marked = _supervisor.unremoved(codes, left)
    assert marked == {name: NOT_REMOVED if name in left and not code else code for name, code in codes.items()}, (case, marked)
    shutil.rmtree(path, ignore_errors=True)


def _check_reaped() -> None:
    stranger = subprocess.Popen([sys.executable, "-c", WAITER], stdin=subprocess.PIPE, start_new_session=True)
    ended = subprocess.Popen([sys.executable, "-c", ""], stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        assert ended.wait(timeout=DEADLINE_SECONDS) == 0
        ended.pid = stranger.pid
        assert _supervisor.end(ended), "a reaped child was reported as not stopped"
        stranger.communicate(b"\n", timeout=DEADLINE_SECONDS)
        assert stranger.returncode == 0, ("a process with the number of a reaped child was signalled", stranger.returncode)
    finally:
        _supervisor.end(stranger)


def _read(stream: int, wanted: bytes | None, deadline: float) -> bool:
    seen = b""
    for _ in range(MAX_READS):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            return False
        chunk = os.read(stream, 4096)
        seen += chunk
        if not chunk or (wanted is not None and wanted in seen):
            return bool(chunk) == (wanted is not None)
    return False


def _check_stop(root: Path, sent: Sequence[signal.Signals], ignored: str, depth: int) -> None:
    case = (SEEDS[0], [number.name for number in sent], ignored, depth)
    temp = root / "tmp"
    temp.mkdir(parents=True)
    argv = (sys.executable, "-c", LAUNCHER, ignored, sys.executable, "-c", HOST, sys.executable, "-c", SLEEPER, SLEEPER, str(depth))
    deadline = time.monotonic() + DEADLINE_SECONDS
    with (root / "errors").open("wb") as errors:
        host = subprocess.Popen(argv, env={**os.environ, "TMPDIR": str(temp)}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=errors, start_new_session=True)
    try:
        assert host.stdout is not None
        assert _read(host.stdout.fileno(), b"ready\n", deadline), (case, "the job did not start")
        for number in sent:
            host.send_signal(number)
        code = host.wait(timeout=max(0.0, deadline - time.monotonic()))
        seen = {"code": code, "folders": sorted(path.name for path in temp.iterdir()), "all ended": _read(host.stdout.fileno(), None, deadline)}
        assert seen == {"code": 128 + sent[-1], "folders": [], "all ended": True}, (case, seen)
    finally:
        _supervisor.end(host)
        if host.stdout is not None:
            host.stdout.close()


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for seed in SEEDS:
        rng = random.Random(seed)
        for index in range(WORLDS):
            _check_world(root, (seed, index), rng)
            _check_removal(root, (seed, index), rng)
    rng = random.Random(SEEDS[0])
    _check_reaped()
    _check_stop(root / "stop", (rng.choice(STOP_SIGNALS),), "", rng.randint(1, 3))
    _check_stop(root / "nohup", (signal.SIGHUP, signal.SIGTERM), signal.SIGHUP.name, rng.randint(1, 3))

from __future__ import annotations

import errno
import os
import random
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any

from . import _supervisor
from ._supervisor import (
    COMPLETED,
    INCOMPLETE,
    MAX_SIGNALS,
    NOT_REMOVED,
    NOT_STARTED,
    NOT_STOPPED,
    REFUSED,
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
EXITS_SECONDS = 120.0
MAX_READS = 64
MAX_LINES = 8
LAND = Path(__file__).resolve().parents[1] / "scripts" / "land"
FULL_GATE_SECONDS = 1450
LANDINGS_AHEAD = 2
LAUNCHER = """
import os, signal, sys
for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGCHLD):
    signal.signal(number, signal.SIG_IGN if number.name == sys.argv[1] else signal.SIG_DFL)
os.execv(sys.argv[2], sys.argv[2:])
"""
HOST = "import sys; from repo_suites import _supervisor as s; sys.exit(s.run_alone(s.Job('job', tuple(sys.argv[1:])), 'rs-owned-'))"
CONTRACT = """
import os, signal, sys, threading
from types import SimpleNamespace
from repo_suites import _supervisor as s
mode, code, marker = sys.argv[1:]
calls, sent, release = [], [], threading.Event()
handler = lambda *_: calls.append("called")
kept = {"handler": handler, "ignored": signal.SIG_IGN}.get(mode, signal.SIG_DFL)
signal.signal(signal.SIGCHLD, kept)
if mode == "thread":
    threading.Thread(target=release.wait, daemon=True).start()
real, os.killpg = os.killpg, lambda *call: sent.append(call)
s.Process(SimpleNamespace(pid=os.getpid(), returncode=None)).kill_group()
os.killpg = real
job = s.Job("job", (sys.executable, "-c", "import sys; open(sys.argv[1], 'wb').close(); sys.exit(int(sys.argv[2]))", marker, code))
result = s.run_alone(job, "rs-owned-")
print(len(sent), len(calls), signal.getsignal(signal.SIGCHLD) is kept, flush=True)
release.set()
sys.exit(result)
"""
LATE_STOP = """
import os, signal, sys
from repo_suites import _supervisor as s
number, entry, inner, job = int(sys.argv[1]), sys.argv[2], s._reap, s.Job("job", (sys.executable, "-c", ""))
if number:
    signal.signal(number, signal.SIG_IGN if sys.argv[3] == "ignored" else signal.SIG_DFL)
def reap(live, codes, *rest):
    inner(live, codes, *rest)
    if codes == {"job": 0} and number:
        os.kill(os.getpid(), number)
s._reap = reap
sys.exit(s.run_alone(job, "rs-owned-") if entry == "alone" else s.run([job], "rs-owned-", 1)[1])
"""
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
EARLY_EXIT = """
import os, sys
from concurrent.futures import Future
from types import SimpleNamespace
place, kind, record = sys.argv[1:]
leave = (lambda *_: os._exit(0)) if kind == "abrupt" else (lambda *_: sys.exit(0))
class Leaver:
    def find_spec(self, name, path=None, target=None):
        if name == "repo_suites._sim_batch_status":
            leave()
if place == "first-import":
    sys.meta_path.insert(0, Leaver())
from repo_suites import _job
if place != "first-import":
    from repo_suites import sim
    done = Future()
    done.set_result(([], 1))
    sim._options = leave if place == "options" else sim._options
    sim._check_generation = leave if place == "generation" else lambda root: root
    sim._check_modes = sim._check_static = lambda *_: []
    sim._check_seed = lambda pool, *_: [pool.submit(leave) if place == "seed" else done]
    sim.check_platform = lambda root, guard: guard("platform", leave) if place == "check" else []
    sim.PLATFORM_CHECKS = ()
    sim.importlib = SimpleNamespace(import_module=leave if place == "import" else lambda *_: None)
sys.exit(_job.main(["repo_suites.sim", "replay", "--fast", record]))
"""
EXITS = {("soft", "generation"): 1, ("soft", "seed"): 1, ("soft", "check"): 1, ("soft", "import"): 1, ("soft", "nowhere"): 0,
         ("soft", "options"): INCOMPLETE, ("soft", "first-import"): INCOMPLETE, ("abrupt", "check"): INCOMPLETE, ("abrupt", "seed"): INCOMPLETE}
Trace = list[tuple[str, str, float]]
PARTS = ("", ".log", ".done")
SEEN = ("soft", "abrupt")


@dataclass(frozen=True)
class Plan:
    name: str
    ends: int | None
    status: int
    dies: int | None
    refused: bool
    recorded: bool = False
    record: bytes | None = None
    stale: bool = False


class _Fake:
    def __init__(self, world: _World, plan: Plan, record: Path | None) -> None:
        self.world, self.plan, self.status, self.record = world, plan, plan.status, record
        self.exit_at = None if plan.ends is None else world.clock + plan.ends * TICK_SECONDS
        self.reaped = self.killed = self.zombie = False

    def _seen(self, limit: float) -> int | None:
        assert not self.reaped, (self.plan.name, "asked for its exit code after it was reaped")
        if self.exit_at is None or self.exit_at > limit:
            return None
        self.reaped = True
        self.world.trace.append(("reap", self.plan.name, max(self.world.clock, self.exit_at)))
        if self.record is not None and self.plan.record is not None and (self.zombie or not self.killed):
            self.record.write_bytes(self.plan.record)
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
        self.stops = _supervisor.Stops()
        self.started: list[str] = []
        self.children: dict[str, _Fake] = {}
        self.said: list[str] = []
        self.trace: Trace = []
        self.blind: dict[str, OSError] = {}

    def now(self) -> float:
        return self.clock

    def sleep(self, seconds: float) -> None:
        assert seconds == TICK_SECONDS
        self.sleeps += 1
        self.clock += seconds
        for number in self.arrivals.get(self.sleeps, ()):
            self.stops.record(number, None)

    def start(self, argv: Sequence[str], folder: Path, log: Path | None) -> _supervisor.Child:
        name, *records = argv
        assert name not in self.started and not self.stops.first, (name, "started twice or after a signal")
        assert records == [str(folder.parent / f"{name}.done")] * self.plans[name].recorded, (name, records)
        assert not any(os.path.lexists(record) for record in records), (name, "an old completion record was left")
        assert sum(not child.reaped for child in self.children.values()) < self.workers, (name, "too many at the same time")
        assert folder.name == name and (log is None or log.parent == folder.parent)
        self.started.append(name)
        self.trace.append(("start", name, self.clock))
        if self.plans[name].refused:
            raise OSError("the start was refused")
        self.children[name] = _Fake(self, self.plans[name], Path(records[0]) if records else None)
        return self.children[name]

    def say(self, text: str) -> None:
        self.said.append(text)

    def lstat(self, path: str) -> object:
        if path in self.blind:
            raise self.blind[path]
        return os.lstat(path)


class _Folder:
    def __init__(self, path: Path, rounds: int | None) -> None:
        self.name, self.rounds, self.calls = str(path), rounds, 0

    def cleanup(self) -> None:
        self.calls += 1
        if self.rounds is not None and self.calls >= self.rounds:
            shutil.rmtree(self.name, ignore_errors=True)


def _plans(rng: random.Random) -> list[Plan]:
    records = (COMPLETED, COMPLETED, COMPLETED, None, COMPLETED[:4], COMPLETED * 2)
    return [Plan(f"job-{index}", rng.choice((None, 0, 1, 2, 5, 12)), rng.choice((0, 0, 0, 1, 3, -signal.SIGKILL)),
                 rng.choice((0, 0, 1, 4, 150, 250, None)), rng.random() < 0.1, rng.random() < 0.7, rng.choice(records),
                 rng.random() < 0.2) for index in range(rng.randint(1, MAX_PLANS))]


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

    for plan in plans:
        (root / f"{plan.name}.done").unlink(missing_ok=True)
        if plan.stale:
            (root / f"{plan.name}.done").write_bytes(COMPLETED)
    try:
        jobs = [Job(plan.name, (plan.name,), plan.recorded) for plan in plans]
        codes = _supervisor.supervise(jobs, root, workers, finished, world, world.stops, ticks)
    except OSError:
        assert len(reports) == fault
        return world, None, reports
    return world, codes, reports


def _incomplete(world: _World, name: str) -> bool:
    plan, child = world.plans[name], world.children[name]
    return not child.killed and plan.status == 0 and plan.recorded and plan.record != COMPLETED


def _check_children(case: tuple[int, int], world: _World, reports: Sequence[tuple[str, int, float]]) -> None:
    for name, child in world.children.items():
        dies = world.plans[name].dies
        stoppable = child.zombie or (dies is not None and dies * TICK_SECONDS <= STOP_SECONDS)
        assert child.reaped == (stoppable or not child.killed), (case, name, "a child was left without a reason")
    alone = [name for name, child in world.children.items() if not child.killed]
    assert sorted(name for name, _, _ in reports) == sorted(alone), (case, reports, alone)
    refused = [f"{name}: could not be started" for name in world.started if name not in world.children]
    early = [f"{name}: ended with exit code 0 and without its completion record" for name in world.children if _incomplete(world, name)]
    unstopped = [f"{name}: could not be stopped in {STOP_SECONDS:.0f} s" for name, child in world.children.items() if not child.reaped]
    assert sorted(world.said) == sorted([*refused, *early, *unstopped]), (case, world.said)
    assert world.said[len(world.said) - len(unstopped):] == unstopped, (case, world.said)


def _check_codes(case: tuple[int, int], world: _World, codes: Mapping[str, int], reports: Sequence[tuple[str, int, float]], ticks: int) -> None:
    first = next((world.arrivals[sleep][0] for sleep in sorted(world.arrivals) if sleep <= world.sleeps), 0)
    assert world.stops.first == first, (case, world.stops.first, first, "the first stop signal was not kept")
    cut = 128 + first if first else TIMED_OUT
    names = list(world.plans)
    assert world.started == names[:len(world.started)] and world.sleeps <= ticks, (case, world.started, world.sleeps)
    assert len(world.started) == len(names) or first or world.sleeps == ticks, (case, "a job was not started without a reason")
    for name in names:
        status, child = world.plans[name].status, world.children.get(name)
        if name not in world.started:
            want = cut
        elif child is None:
            want = NOT_STARTED
        elif child.killed:
            want = cut if child.reaped else NOT_STOPPED
        else:
            want = INCOMPLETE if _incomplete(world, name) else status if status >= 0 else 128 - status
        assert codes[name] == want, (case, name, codes[name], want)
    assert all(codes[name] == code for name, code, _ in reports), (case, reports)
    stopped = [cut] if first else []
    assert _supervisor.overall(codes, world.stops.first) == max([*codes.values(), *stopped]), (case, "a stop did not give its exit code")


def _check_world(root: Path, case: tuple[int, int], rng: random.Random) -> None:
    plans, workers, arrivals = _plans(rng), rng.randint(1, MAX_WORKERS), _arrivals(rng)
    ticks, fault = rng.choice((1, 8, 40, 400)), rng.choice((0, 0, 0, 1, 2))
    world, codes, reports = _supervised(root, plans, workers, arrivals, ticks, fault)
    _check_children(case, world, reports)
    if codes is not None:
        _check_codes(case, world, codes, reports, ticks)
    again, same, repeated = _supervised(root, plans, workers, arrivals, ticks, fault)
    assert (again.trace, again.said, same, repeated) == (world.trace, world.said, codes, reports), (case, "2 runs of 1 seed differ")


def _check_records(root: Path) -> None:
    plans = [Plan("completes", 1, 0, 0, False, True, COMPLETED), Plan("exits-early", 1, 0, 0, False, True),
             Plan("old-record", 1, 0, 0, False, True, None, True), Plan("cut-record", 1, 0, 0, False, True, COMPLETED[:4]),
             Plan("fails", 1, 1, 0, False, True, COMPLETED), Plan("tool", 1, 0, 0, False)]
    world, codes, _ = _supervised(root, plans, 2, {}, 40, 0)
    wanted = {"completes": 0, "exits-early": INCOMPLETE, "old-record": INCOMPLETE, "cut-record": INCOMPLETE, "fails": 1, "tool": 0}
    assert codes == wanted and len(world.said) == 3, (codes, world.said)


class _Quiet(_supervisor.Real):
    def __init__(self) -> None:
        self.said: list[str] = []

    def say(self, text: str) -> None:
        self.said.append(text)


def write_seen_record(arguments: Sequence[str]) -> int:
    root = os.path.dirname(os.environ["TMPDIR"])
    for value in sorted({*arguments, *sys.argv, *sys.orig_argv, *os.environ.values()}):
        if value.endswith(".done") and os.path.dirname(value) == root:
            Path(value).write_bytes(COMPLETED)
    if arguments == ["abrupt"]:
        os._exit(0)
    sys.exit(0)


def _check_exits(root: Path) -> None:
    root.mkdir(parents=True)
    wanted = {f"{kind}-exit-in-{place}": code for (kind, place), code in EXITS.items()}
    wanted.update({f"{kind}-exit-after-seen-record": INCOMPLETE for kind in SEEN})
    jobs = [Job(f"{kind}-exit-in-{place}", (sys.executable, "-c", EARLY_EXIT, place, kind), True) for kind, place in EXITS]
    jobs += [_supervisor.simulation(f"{kind}-exit-after-seen-record", __name__, "write_seen_record", [kind]) for kind in SEEN]
    system = _Quiet()
    codes = _supervisor.supervise(jobs, root, 4, lambda *_: None, system, _supervisor.Stops(), int(EXITS_SECONDS / TICK_SECONDS))
    early = [f"{name}: ended with exit code 0 and without its completion record" for name, code in wanted.items() if code == INCOMPLETE]
    assert codes == wanted and sorted(system.said) == sorted(early), (SEEDS[0], codes, system.said)


def _check_hidden(case: tuple[int, int], rng: random.Random) -> None:
    record = f"/rs-gate-{case[0]}/job-{case[1]}.done"
    plain = [f"--option-{index}" for index in range(rng.randint(0, 4))]
    lists = [rng.sample([*plain, *[record] * copies], len(plain) + copies) for copies in (rng.randint(0, 2), rng.randint(0, 2))]
    environment = {f"NAME_{index}": rng.choice((record, f"{record}.log", "value")) for index in range(rng.randint(0, 4))}
    kept = ([[value for value in held if value != record] for held in lists],
            {key: value for key, value in environment.items() if value != record})
    assert _supervisor.take_record(record, lists, environment) == Path(record), case
    assert (lists, environment) == kept, (case, "the completion record stayed visible")


def _check_signal_bound(seed: int, rng: random.Random, count: int) -> None:
    sent = [rng.choice(STOP_SIGNALS) for _ in range(count)]
    with _supervisor.recorded_signals() as stops:
        installed = [signal.getsignal(number) for number in STOP_SIGNALS]
        assert all(handler in (stops.record, signal.SIG_IGN) for handler in installed), (seed, "a stop signal has another handler")
        for number in sent:
            stops.record(number, None)
    assert stops.first == (sent[0] if sent else 0) and list(stops.seen) == sent[-MAX_SIGNALS:], (seed, count, len(stops.seen))


def _interrupted(stops: _supervisor.Stops, outer: int, inner: int, point: int) -> int:
    lines = [0]

    def trace(frame: FrameType, event: str, _argument: object) -> Any:
        if frame.f_code is not _supervisor.Stops.record.__code__:
            return None
        if event == "line":
            lines[0] += 1
            if lines[0] == point:
                stops.record(inner, None)
        return trace

    earlier = sys.gettrace()
    sys.settrace(trace)
    try:
        stops.record(outer, None)
    finally:
        sys.settrace(earlier)
    return lines[0]


def _check_nested_signals(seed: int, rng: random.Random, length: int) -> None:
    sent = [rng.choice(STOP_SIGNALS) for _ in range(length)]
    outer, inner = rng.sample(STOP_SIGNALS, 2)
    for point in range(1, MAX_LINES + 1):
        stops = _supervisor.Stops()
        for number in sent:
            stops.record(number, None)
        lines = _interrupted(stops, outer, inner, point)
        assert 0 < lines < MAX_LINES, (seed, lines, "the handler was not traced or it is too long for this check")
        last = [outer, inner] if point <= lines else [outer]
        kept = list(stops.seen)
        assert len(kept) == min(length + len(last), MAX_SIGNALS), (seed, length, point, len(kept), "the list of stop signals is not bounded")
        assert sorted(kept[-len(last):]) == sorted(last) and kept[:-len(last)] == sent[length + len(last) - len(kept):], (seed, length, point)
        assert stops.first in (sent[:1] or last), (seed, length, point, stops.first, "the first stop signal was lost")


def _queue_fits(text: str, queue: Sequence[int]) -> bool:
    waits = [int(found) for found in (*re.findall(r"flock -w (\d+) 9", text), *re.findall(r"\$waited -ge (\d+)", text))]
    assert len(waits) == 2 and waits[0] == waits[1], (waits, "scripts/land must hold 2 equal lock waits")
    return sum(queue) <= waits[0]


def _check_land_wait(seed: int, rng: random.Random) -> None:
    text = LAND.read_text(encoding="utf-8")
    full = [FULL_GATE_SECONDS] * LANDINGS_AHEAD
    queues = [full, *([rng.randint(1, FULL_GATE_SECONDS) for _ in range(LANDINGS_AHEAD)] for _ in range(WORLDS))]
    late = [queue for queue in queues if not _queue_fits(text, queue)]
    assert not late, (seed, late[:1], "a landing behind this queue gives up before it gets the lock")
    reduced = str(rng.randint(1, sum(full) - 1))
    short = re.sub(r"(flock -w |\$waited -ge )\d+", lambda found: found.group(1) + reduced, text)
    assert short != text and not _queue_fits(short, full), (seed, reduced, "a lock wait below 2 full gates was accepted")


def _check_removal(root: Path, case: tuple[int, int], rng: random.Random) -> None:
    names = [f"job-{index}" for index in range(rng.randint(1, MAX_PLANS))]
    kept = {name: rng.sample(PARTS, rng.choice((0, 0, 1, 2, 3))) for name in names}
    rounds = rng.choice((1, 2, REMOVE_ROUNDS, REMOVE_ROUNDS + 1, None))
    path = root / f"folder-{case[0]}-{case[1]}"
    path.mkdir(parents=True)
    for held in (path / f"{name}{part}" for name in names for part in kept[name]):
        if held.suffix:
            held.write_bytes(b"")
        else:
            held.mkdir()
    folder, world = _Folder(path, rounds), _World([], 1, {})
    hidden = rng.choice((None, None, str(path), str(path / f"{rng.choice(names)}{rng.choice(PARTS)}")))
    if hidden is not None:
        world.blind[hidden] = rng.choice((PermissionError(errno.EACCES, "refused"), OSError(errno.EIO, "failed")))
    left = _supervisor.remove(folder, names, world)
    removed = rounds is not None and rounds <= REMOVE_ROUNDS
    proven = removed and hidden != str(path)
    unproven = [name for name in names if not removed and (kept[name] or hidden in [str(path / f"{name}{part}") for part in PARTS])]
    assert left == ([] if proven else unproven or names), (case, left, kept, hidden)
    message = f"{path}: could not be removed, it holds the temporary files of: {', '.join(left)}"
    assert path.exists() != removed and folder.calls == (rounds if proven else REMOVE_ROUNDS), (case, folder.calls)
    assert world.said == ([] if proven else [message]), (case, world.said)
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


def _check_contract(root: Path, mode: str, code: int) -> None:
    temp, marker = root / "tmp", root / "started"
    temp.mkdir(parents=True)
    host = subprocess.run([sys.executable, "-c", CONTRACT, mode, str(code), str(marker)], env={**os.environ, "TMPDIR": str(temp)},
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=DEADLINE_SECONDS, check=False)
    signals = b"1" if mode in ("normal", "thread") else b"0"
    refused = mode != "normal"
    seen = (host.returncode, host.stdout, host.stderr == f"{REFUSED}\n".encode() * refused, marker.exists(), sorted(path.name for path in temp.iterdir()))
    wanted = (NOT_STARTED if refused else code, signals + b" 0 True\n", True, not refused, [])
    assert seen == wanted, (SEEDS[0], "the supervisor must refuse a host with a second thread or with its own SIGCHLD handling", mode, seen)


def _check_late_stop(root: Path, number: int, entry: str, handling: str) -> None:
    temp = root / "tmp"
    temp.mkdir(parents=True)
    host = subprocess.run([sys.executable, "-c", LATE_STOP, str(number), entry, handling], env={**os.environ, "TMPDIR": str(temp)},
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=DEADLINE_SECONDS, check=False)
    seen = (host.returncode, sorted(path.name for path in temp.iterdir()))
    wanted = 128 + number if number and handling == "default" else 0
    assert seen == (wanted, []), (SEEDS[0], "a stop as the last job ended with success", number, entry, handling, seen)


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
        for count in (0, 1, MAX_SIGNALS - 1, MAX_SIGNALS, MAX_SIGNALS + 1, 3 * MAX_SIGNALS):
            _check_signal_bound(seed, rng, count)
        for length in (0, MAX_SIGNALS - 2, MAX_SIGNALS - 1, MAX_SIGNALS):
            _check_nested_signals(seed, rng, length)
        _check_land_wait(seed, rng)
        for index in range(WORLDS):
            _check_world(root, (seed, index), rng)
            _check_removal(root, (seed, index), rng)
            _check_hidden((seed, index), rng)
    _check_records(root)
    _check_exits(root / "exits")
    rng = random.Random(SEEDS[0])
    _check_reaped()
    for mode in ("thread", "handler", "ignored", "normal"):
        _check_contract(root / f"contract-{mode}", mode, rng.choice((0, 3, 7, 21)))
    for entry in ("alone", "many"):
        _check_late_stop(root / f"late-stop-{entry}", rng.choice(STOP_SIGNALS), entry, "default")
    _check_late_stop(root / "late-ignored-stop", rng.choice(STOP_SIGNALS), rng.choice(("alone", "many")), "ignored")
    _check_late_stop(root / "no-stop", 0, rng.choice(("alone", "many")), "default")
    _check_stop(root / "stop", (rng.choice(STOP_SIGNALS),), "NONE", rng.randint(1, 3))
    _check_stop(root / "nohup", (signal.SIGHUP, signal.SIGTERM), signal.SIGHUP.name, rng.randint(1, 3))

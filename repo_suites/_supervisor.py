from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT)
ENTRY = (sys.executable, "-m", "repo_suites._job")
MAX_JOBS = 64
TICK_SECONDS = 0.05
MAX_TICKS = int(24 * 3600 / TICK_SECONDS)
STOP_SECONDS = 10.0
REMOVE_ROUNDS = 100
MAX_SIGNALS = 64
COMPLETED = b"completed\n"
INCOMPLETE = 123
TIMED_OUT = 124
NOT_STARTED = 125
NOT_STOPPED = 126
NOT_REMOVED = 127
REFUSED = "the supervisor started no job: its process must have 1 thread and the default SIGCHLD handling"


@dataclass(frozen=True)
class Job:
    name: str
    argv: tuple[str, ...]
    recorded: bool = False


class Child(Protocol):
    def poll(self) -> int | None: ...

    def kill_group(self) -> None: ...

    def wait(self, seconds: float) -> int | None: ...


class System(Protocol):
    def now(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...

    def start(self, argv: Sequence[str], folder: Path, log: Path | None) -> Child: ...

    def say(self, text: str) -> None: ...

    def lstat(self, path: str) -> object: ...


class Folder(Protocol):
    name: str

    def cleanup(self) -> None: ...


Finished = Callable[[Job, int, float, Path], None]
Live = dict[str, tuple[Job, Child, float]]


class Process:
    def __init__(self, child: subprocess.Popen[bytes]) -> None:
        assert child.pid > 1
        self._child = child

    def poll(self) -> int | None:
        return self._child.poll()

    def kill_group(self) -> None:
        if self._child.returncode is not None or signal.getsignal(signal.SIGCHLD) is not signal.SIG_DFL:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._child.pid, signal.SIGKILL)

    def wait(self, seconds: float) -> int | None:
        assert seconds >= 0
        try:
            return self._child.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return None


class Real:
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def start(self, argv: Sequence[str], folder: Path, log: Path | None) -> Child:
        folder.mkdir()
        env = {**os.environ, "TMPDIR": str(folder)}
        with contextlib.ExitStack() as opened:
            stream = None if log is None else opened.enter_context(log.open("wb"))
            return Process(subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                                            start_new_session=True))

    def say(self, text: str) -> None:
        with contextlib.suppress(OSError):
            print(text, file=sys.stderr)

    def lstat(self, path: str) -> object:
        return os.lstat(path)


REAL = Real()


def simulation(name: str, module: str, function: str, arguments: Sequence[str]) -> Job:
    return Job(name, (*ENTRY, module, function, *arguments), True)


def take_record(argument: str, lists: Sequence[list[str]], environment: MutableMapping[str, str]) -> Path:
    record = Path(argument)
    assert record.is_absolute() and record.suffix == ".done", "the last argument must be the completion record that a supervisor gave"
    for held in lists:
        held[:] = [value for value in held if value != argument]
    for key in [key for key, value in environment.items() if value == argument]:
        del environment[key]
    assert not any(argument in held for held in lists) and argument not in environment.values()
    return record


def complete(record: Path) -> None:
    with record.open("xb") as stream:
        stream.write(COMPLETED)


def completed(record: Path) -> bool:
    try:
        status = os.lstat(record)
        return stat.S_ISREG(status.st_mode) and status.st_size == len(COMPLETED) and record.read_bytes() == COMPLETED
    except OSError:
        return False


class Stops:
    def __init__(self) -> None:
        self.first = 0
        self.seen: deque[int] = deque(maxlen=MAX_SIGNALS)

    def record(self, number: int, _frame: object) -> None:
        if not self.first:
            self.first = number
        self.seen.append(number)


@contextlib.contextmanager
def recorded_signals() -> Iterator[Stops]:
    assert threading.current_thread() is threading.main_thread()
    stops = Stops()
    with contextlib.ExitStack() as restore:
        for number in STOP_SIGNALS:
            if signal.getsignal(number) is not signal.SIG_IGN:
                restore.callback(signal.signal, number, signal.signal(number, stops.record))
        yield stops


def end(child: subprocess.Popen[bytes]) -> bool:
    process = Process(child)
    process.kill_group()
    return process.wait(STOP_SECONDS) is not None


def _reap(live: Live, codes: dict[str, int], root: Path, finished: Finished | None, system: System) -> None:
    for name, (job, child, started) in list(live.items()):
        code = child.poll()
        if code is None:
            continue
        del live[name]
        codes[name] = code if code >= 0 else 128 - code
        if code == 0 and job.recorded and not completed(root / f"{name}.done"):
            codes[name] = INCOMPLETE
            system.say(f"{name}: ended with exit code 0 and without its completion record")
        if finished is not None:
            finished(job, codes[name], system.now() - started, root / f"{name}.log")


def _launch(waiting: list[Job], live: Live, codes: dict[str, int], root: Path, room: int, captured: bool, system: System) -> None:
    for _ in range(min(len(waiting), max(0, room))):
        job = waiting.pop(0)
        record = root / f"{job.name}.done"
        try:
            record.unlink(missing_ok=True)
            argv = (*job.argv, str(record)) if job.recorded else job.argv
            child = system.start(argv, root / job.name, root / f"{job.name}.log" if captured else None)
        except OSError:
            codes[job.name] = NOT_STARTED
            system.say(f"{job.name}: could not be started")
            continue
        live[job.name] = (job, child, system.now())


def _stop(live: Live, system: System) -> list[str]:
    for _, child, _ in live.values():
        child.kill_group()
    deadline = system.now() + STOP_SECONDS
    unstopped = [name for name, (_, child, _) in live.items() if child.wait(max(0.0, deadline - system.now())) is None]
    for name in unstopped:
        system.say(f"{name}: could not be stopped in {STOP_SECONDS:.0f} s")
    return unstopped


def supervise(jobs: Sequence[Job], root: Path, workers: int, finished: Finished | None, system: System,
              stops: Stops, ticks: int = MAX_TICKS) -> dict[str, int]:
    names = [job.name for job in jobs]
    assert 0 < len(names) <= MAX_JOBS and len(set(names)) == len(names) and workers > 0 and ticks > 0
    assert all(name == os.path.basename(name) and name.strip(".") and not name.endswith((".log", ".done")) for name in names), names
    waiting = list(jobs)
    codes: dict[str, int] = {}
    live: Live = {}
    try:
        for _ in range(ticks):
            _reap(live, codes, root, finished, system)
            if stops.first or not (waiting or live):
                break
            _launch(waiting, live, codes, root, workers - len(live), finished is not None, system)
            system.sleep(TICK_SECONDS)
    finally:
        unstopped = _stop(live, system)
    cut = 128 + stops.first if stops.first else TIMED_OUT
    codes.update({job.name: cut for job in waiting})
    codes.update({name: NOT_STOPPED if name in unstopped else cut for name in live})
    assert set(codes) == set(names) and all(codes[name] for name in (*live, *(job.name for job in waiting)))
    return codes


def _gone(path: str, system: System) -> bool:
    try:
        system.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def remove(folder: Folder, names: Sequence[str], system: System) -> list[str]:
    for _ in range(REMOVE_ROUNDS):
        folder.cleanup()
        if _gone(folder.name, system):
            return []
        system.sleep(TICK_SECONDS)
    parts = {name: [os.path.join(folder.name, name + part) for part in ("", ".log", ".done")] for name in names}
    left = [name for name in names if not all(_gone(path, system) for path in parts[name])] or list(names)
    system.say(f"{folder.name}: could not be removed, it holds the temporary files of: {', '.join(left)}")
    return left


def unremoved(codes: dict[str, int], left: Sequence[str]) -> dict[str, int]:
    assert set(left) <= set(codes)
    return {name: (code or NOT_REMOVED) if name in left else code for name, code in codes.items()}


def overall(codes: Mapping[str, int], first: int) -> int:
    assert codes and 0 <= first < signal.NSIG and all(0 <= code <= 255 for code in codes.values()), (codes, first)
    return max([*codes.values(), *([128 + first] if first else [])])


def reaps_alone() -> bool:
    return threading.active_count() == 1 and signal.getsignal(signal.SIGCHLD) is signal.SIG_DFL


def run(jobs: Sequence[Job], prefix: str, workers: int, finished: Finished | None = None) -> tuple[dict[str, int], int]:
    if not reaps_alone():
        REAL.say(REFUSED)
        return {job.name: NOT_STARTED for job in jobs}, NOT_STARTED
    with recorded_signals() as stops:
        folder = TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
        try:
            codes = supervise(jobs, Path(folder.name).resolve(), workers, finished, REAL, stops)
        finally:
            left = remove(folder, [job.name for job in jobs], REAL)
    codes = unremoved(codes, left)
    assert len(stops.seen) <= MAX_SIGNALS, "the list of received stop signals is over its bound"
    return codes, overall(codes, stops.first)


def run_alone(job: Job, prefix: str) -> int:
    _, code = run([job], prefix, 1)
    if code == TIMED_OUT or code > NOT_REMOVED:
        REAL.say(f"{job.name}: stopped with exit code {code}")
    return code

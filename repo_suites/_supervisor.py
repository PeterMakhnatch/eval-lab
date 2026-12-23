from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT)
OWNED = "REPO_SUITES_OWNED_TMPDIR"
WITH_ENVIRONMENT = ("-A", "-E", "-ww") if sys.platform == "darwin" else ("axeww",)
MAX_JOBS = 64
MAX_SECONDS = 24 * 3600
TICK_SECONDS = 0.05
PS_SECONDS = 10.0
FREEZE_ROUNDS = 16
REMOVE_ROUNDS = 100
TIMED_OUT = 124


@dataclass(frozen=True)
class Job:
    name: str
    argv: tuple[str, ...]


Finished = Callable[[Job, int, float, Path], None]


def active() -> bool:
    owned = os.environ.get(OWNED)
    return owned is not None and owned == os.environ.get("TMPDIR")


def _say(text: str) -> None:
    with contextlib.suppress(OSError):
        print(text, file=sys.stderr)


@contextlib.contextmanager
def _recorded_signals() -> Iterator[list[int]]:
    assert threading.current_thread() is threading.main_thread()
    received: list[int] = []
    with contextlib.ExitStack() as restore:
        for number in STOP_SIGNALS:
            if signal.getsignal(number) is not signal.SIG_IGN:
                restore.callback(signal.signal, number, signal.signal(number, lambda got, _frame: received.append(got)))
        yield received


@contextlib.contextmanager
def _owned_folder(prefix: str) -> Iterator[Path]:
    folder = TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    try:
        yield Path(folder.name).resolve()
    finally:
        for _ in range(REMOVE_ROUNDS):
            folder.cleanup()
            if not os.path.lexists(folder.name):
                break
            time.sleep(TICK_SECONDS)
        else:
            _say(f"{folder.name}: could not be removed")


def _processes(options: Sequence[str], columns: str) -> list[str]:
    try:
        return subprocess.run(["ps", *options, "-o", columns], stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=PS_SECONDS, check=True).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def family(roots: Iterable[int], owned: Path | None = None) -> dict[int, int]:
    groups = {pid: pid for pid in roots}
    if owned is not None:
        mark = f" {OWNED}={owned}/"
        marked = [line.split(None, 2) for line in _processes(WITH_ENVIRONMENT, "pid=,pgid=,args=") if mark in line]
        groups.update({int(pid): int(group) for pid, group, _ in marked})
    rows = [[int(field) for field in line.split()] for line in _processes(("-A",), "pid=,ppid=,pgid=")] if groups else []
    for _ in rows:
        found = {pid: group for pid, parent, group in rows if parent in groups and pid not in groups}
        if not found:
            break
        groups.update(found)
    assert os.getpid() not in groups and os.getpgrp() not in groups.values()
    return groups


def signal_groups(groups: Iterable[int], number: signal.Signals) -> None:
    for group in groups:
        assert group > 1
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, number)


def freeze(roots: Sequence[int], owned: Path | None = None) -> list[int]:
    frozen: list[int] = []
    for _ in range(FREEZE_ROUNDS):
        fresh = [group for group in dict.fromkeys(family(roots, owned).values()) if group not in frozen]
        if not fresh:
            break
        signal_groups(fresh, signal.SIGSTOP)
        frozen.extend(fresh)
    return frozen


def stop(children: Sequence[subprocess.Popen[bytes]], owned: Path) -> None:
    frozen = freeze([child.pid for child in children if child.poll() is None], owned)
    signal_groups(reversed(frozen), signal.SIGKILL)
    for child in children:
        child.wait(timeout=PS_SECONDS)


def _start(job: Job, root: Path, captured: bool) -> subprocess.Popen[bytes]:
    folder = root / job.name
    folder.mkdir()
    env = {**os.environ, "TMPDIR": str(folder), OWNED: str(folder)}
    with (root / f"{job.name}.log").open("wb") as log:
        return subprocess.Popen(job.argv, env=env, stdin=subprocess.DEVNULL, stdout=log if captured else None,
                                stderr=log if captured else None, start_new_session=True)


def run(jobs: Sequence[Job], prefix: str, workers: int, finished: Finished | None = None) -> dict[str, int]:
    assert 0 < len(jobs) <= MAX_JOBS and len({job.name for job in jobs}) == len(jobs) and workers > 0
    waiting = list(jobs)
    codes: dict[str, int] = {}
    live: dict[str, tuple[Job, subprocess.Popen[bytes], float]] = {}
    with _recorded_signals() as received, _owned_folder(prefix) as root:
        try:
            for _ in range(int(MAX_SECONDS / TICK_SECONDS)):
                for name, (job, child, started) in list(live.items()):
                    if (code := child.poll()) is not None:
                        codes[name] = code if code >= 0 else 128 - code
                        del live[name]
                        if finished is not None:
                            finished(job, codes[name], time.monotonic() - started, root / f"{name}.log")
                if received or not (waiting or live):
                    break
                while waiting and len(live) < workers:
                    job = waiting.pop(0)
                    live[job.name] = (job, _start(job, root, finished is not None), time.monotonic())
                time.sleep(TICK_SECONDS)
        finally:
            stop([child for _, child, _ in live.values()], root)
    cut = 128 + received[0] if received else TIMED_OUT
    codes.update({job.name: cut for job in (*waiting, *(job for job, _, _ in live.values()))})
    assert set(codes) == {job.name for job in jobs}
    return codes


def run_alone(name: str, argv: Sequence[str], prefix: str) -> int:
    code = run([Job(name, tuple(argv))], prefix, 1)[name]
    if code >= TIMED_OUT:
        _say(f"{name}: stopped with exit code {code}")
    return code

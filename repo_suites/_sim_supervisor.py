from __future__ import annotations

import os
import random
import signal
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import _supervisor

SEED = 26122204
TICK_SECONDS = 0.05
START_SECONDS = 180.0
STOP_SECONDS = 60.0
GONE_ROUNDS = 100
MAX_DEPTH = 3
GATE_CHECK = str(Path(__file__).parents[1] / "scripts/gates/scope.py")
LAUNCHER = """
import os, signal, sys
for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
    signal.signal(number, signal.SIG_IGN if number.name == sys.argv[1] else signal.SIG_DFL)
os.execv(sys.argv[2], sys.argv[2:])
"""
HOST = "import sys; from repo_suites import _supervisor as s; sys.exit(s.run_alone('job', sys.argv[1:], 'rs-owned-'))"
WRITER = """
import contextlib, os, signal, subprocess, sys
from pathlib import Path
for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
    signal.signal(number, signal.SIG_IGN)
code, depth = sys.argv[1], int(sys.argv[2])
if depth > 1:
    subprocess.Popen([sys.executable, "-c", code, code, str(depth - 1)], start_new_session=True)
for count in range(10**9):
    with contextlib.suppress(OSError):
        (Path(os.environ["TMPDIR"]) / str(depth) / str(count % 50)).mkdir(parents=True, exist_ok=True)
"""
EARLY_EXIT = """
import os, sys
from concurrent.futures import Future
from types import SimpleNamespace
from repo_suites import _supervisor, sim
os.environ[_supervisor.OWNED] = os.environ["TMPDIR"]
leave = lambda *_: sys.exit(0)
done = Future()
done.set_result(([], 1))
sim._check_generation = leave if sys.argv[1] == "generation" else lambda root: root
sim._check_modes = sim._check_static = lambda *_: []
sim._check_seed = lambda pool, *_: [pool.submit(leave) if sys.argv[1] == "seed" else done]
sim.start_checks = lambda *_: []
sim.check_platform = lambda root, guard: guard("platform", leave) if sys.argv[1] == "check" else []
sim.PLATFORM_CHECKS = ()
sim.importlib = SimpleNamespace(import_module=leave if sys.argv[1] == "import" else lambda *_: None)
sys.exit(sim.main(["--fast"]))
"""
LEAVER = """
import os, signal, sys, tempfile
tempfile.mkdtemp()
if sys.argv[1:] == ["crash"]:
    os.kill(os.getpid(), signal.SIGKILL)
sys.exit(3)
"""


@dataclass(frozen=True)
class Case:
    name: str
    argv: tuple[str, ...]
    code: int
    sent: tuple[signal.Signals, ...] = ()
    groups: int = 0
    ignored: str = ""
    crash: bool = False


def _cases(rng: random.Random) -> list[Case]:
    host = (sys.executable, "-c", HOST, sys.executable, "-c")
    cases = [
        Case("failure", (*host, LEAVER), 3),
        Case("crash", (*host, LEAVER, "crash"), 128 + signal.SIGKILL),
        Case("simulation", (sys.executable, "-m", "repo_suites", "sim", "--fast"), 128 + signal.SIGTERM, (signal.SIGTERM,), 3),
        Case("gate", (sys.executable, GATE_CHECK, "check"), 128 + signal.SIGTERM, (signal.SIGTERM,), 3),
    ]
    cases.extend(Case(f"exit in {place}", (sys.executable, "-c", EARLY_EXIT, place), 1) for place in ("generation", "seed", "check", "import"))
    cases.append(Case("no exit", (sys.executable, "-c", EARLY_EXIT, "nowhere"), 0))
    for number in _supervisor.STOP_SIGNALS:
        depth = rng.randint(1, MAX_DEPTH)
        cases.append(Case(number.name, (*host, WRITER, WRITER, str(depth)), 128 + number, (number,), depth + 1))
    nohup = (signal.SIGHUP, signal.SIGTERM)
    cases.append(Case("nohup", (*host, WRITER, WRITER, "1"), 128 + signal.SIGTERM, nohup, 2, signal.SIGHUP.name))
    depth = rng.randint(2, MAX_DEPTH)
    cases.append(Case("orphans", (*host, WRITER, WRITER, str(depth)), 128 + signal.SIGKILL, (signal.SIGKILL,), depth + 1, crash=True))
    return rng.sample(cases, len(cases))


def _tail(log: Path) -> str:
    return log.read_text(encoding="utf-8")[-600:]


def _interrupt(host: subprocess.Popen[bytes], case: Case, log: Path) -> dict[int, int]:
    for _ in range(int(START_SECONDS / TICK_SECONDS)):
        assert host.poll() is None, (SEED, case.name, host.returncode, _tail(log))
        if len(set(_supervisor.family([host.pid]).values())) >= case.groups:
            break
        time.sleep(TICK_SECONDS)
    else:
        raise AssertionError((SEED, case.name, f"fewer than {case.groups} process groups in {START_SECONDS} s"))
    frozen = _supervisor.freeze([host.pid])
    family = _supervisor.family([host.pid])
    target = list(family)[1] if case.crash else host.pid
    for number in case.sent:
        os.kill(target, number)
    _supervisor.signal_groups(frozen, signal.SIGCONT)
    return family


def _alive(pids: Iterable[int]) -> list[int]:
    listing = subprocess.run(["ps", "-A", "-o", "pid=,stat="], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=STOP_SECONDS, check=True).stdout
    states = {int(pid): state for pid, state in (line.split() for line in listing.splitlines())}
    return sorted(pid for pid in pids if not states.get(pid, "Z").startswith("Z"))


def _survivors(pids: Iterable[int]) -> list[int]:
    left = _alive(pids)
    for _ in range(GONE_ROUNDS):
        if not left:
            break
        time.sleep(TICK_SECONDS)
        left = _alive(left)
    return left


def _play(root: Path, case: Case) -> None:
    owned = root / case.name
    temp, log = owned / "tmp", owned / "log"
    temp.mkdir(parents=True)
    env = {**os.environ, "TMPDIR": str(temp), _supervisor.OWNED: str(owned / "host")}
    argv = (sys.executable, "-c", LAUNCHER, case.ignored, *case.argv)
    with log.open("wb") as stream:
        host = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, start_new_session=True)
    family: dict[int, int] = {}
    try:
        if case.sent:
            family = _interrupt(host, case, log)
        code = host.wait(timeout=STOP_SECONDS)
        seen = {"code": code, "folders": sorted(path.name for path in temp.iterdir()), "processes": _survivors(family)}
        assert seen == {"code": case.code, "folders": [], "processes": []}, (SEED, case.name, seen, _tail(log))
    finally:
        _supervisor.stop([host], owned)


def _check_reused_number(root: Path) -> None:
    env = {**os.environ, _supervisor.OWNED: f"{root}-other/job"}
    stranger = subprocess.Popen([sys.executable, "-c", "input()"], env=env, stdin=subprocess.PIPE, start_new_session=True)
    ended = subprocess.Popen([sys.executable, "-c", ""], stdin=subprocess.DEVNULL, start_new_session=True)
    assert ended.wait(timeout=STOP_SECONDS) == 0
    ended.pid = stranger.pid
    _supervisor.stop([ended], root)
    stranger.communicate(b"\n", timeout=STOP_SECONDS)
    assert stranger.returncode == 0, (SEED, "a process with the number of an ended child was stopped", stranger.returncode)


def run_dst(root: Path) -> None:
    _check_reused_number(root)
    for case in _cases(random.Random(SEED)):
        _play(root, case)

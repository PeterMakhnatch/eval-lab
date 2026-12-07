from __future__ import annotations

import argparse
import errno
import json
import math
import os
import random
import re
import select
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
MAX_DIRS = 64
MAX_LINE = 64
MAX_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 5.0
METHODS = ("flock", "lockf")
DEFAULT_METHOD = "flock"
LOCK_PREFIX = ".output-lock-probe-"
STATUSES = (
    "ok", "create_denied", "holder_failed", "holder_died", "no_contention", "contender_failed",
    "stale_after_exit",
)
OUTCOME_RE = re.compile(r"held|acquired|busy|timeout|crashed|garbled|error:[A-Z0-9]{1,24}")
CHILD_SOURCE = (
    "import errno, fcntl, os, sys\n"
    "path, method, role = sys.argv[1:4]\n"
    "fd = -1\n"
    "try:\n"
    "    fd = os.open(path, os.O_RDWR)\n"
    "    lock = fcntl.flock if method == 'flock' else fcntl.lockf\n"
    "    lock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "except OSError as exc:\n"
    "    busy = fd >= 0 and exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK)\n"
    "    name = errno.errorcode.get(exc.errno or 0, 'UNKNOWN')\n"
    "    print('busy' if busy else 'error:' + name, flush=True)\n"
    "    sys.exit(0 if busy else 3)\n"
    "print('held' if role == 'hold' else 'acquired', flush=True)\n"
    "if role == 'hold':\n"
    "    sys.stdin.buffer.read(1)\n"
)
DST_SEEDS = (1, 7, 42, 2024, 31337)
DST_STEPS = 24
DST_EXPECTED = {
    "none": ("ok", None),
    "create_denied": ("create_denied", "EACCES"),
    "holder_enolck": ("holder_failed", "error:ENOLCK"),
    "holder_timeout": ("holder_failed", "timeout"),
    "holder_crash": ("holder_died", "holder_exited_early"),
    "no_enforce": ("no_contention", "lock_not_enforced"),
    "stale_lock": ("stale_after_exit", "lock_outlives_holder"),
    "contender_error": ("contender_failed", "error:EIO"),
    "after_error": ("contender_failed", "error:EIO"),
    "release_hang": ("ok", None),
    "cleanup_denied": ("ok", None),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))


class Probe(TypedDict):
    dir: str
    lock: str
    status: str
    cause: str | None
    holder: str | None
    contended: str | None
    after_exit: str | None
    holder_exit: int | None
    cleaned: bool


class Ops(NamedTuple):
    prepare: Callable[[Path], None]
    hold: Callable[[Path, str, float], tuple[str, object | None]]
    alive: Callable[[object], bool]
    attempt: Callable[[Path, str, float], str]
    release: Callable[[object, float], int]
    remove: Callable[[Path], None]
    token: Callable[[], str]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 60]") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 60]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.output_lock_probe",
        description=(
            "Hold a trial lock on the output filesystem in one process, require a second process "
            "to see contention while it is held, and require acquisition after the holder exits."
        ),
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument(
        "--dir", dest="dirs", action="append", type=Path, metavar="PATH",
        help="output directory to probe (repeatable; default: current directory)",
    )
    parser.add_argument(
        "--method", choices=METHODS, default=DEFAULT_METHOD,
        help=f"lock call the trial runner uses (default: {DEFAULT_METHOD})",
    )
    parser.add_argument(
        "--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds per process step, in (0, 60]",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when any directory fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "UNKNOWN")


def _create_lock(path: Path) -> None:
    assert path.is_absolute()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    os.close(os.open(path, flags, 0o600))


def _child_argv(path: Path, method: str, role: str) -> list[str]:
    assert method in METHODS and role in ("hold", "try")
    return [sys.executable, "-I", "-S", "-c", CHILD_SOURCE, str(path), method, role]


def _parse(output: bytes) -> str:
    if not output:
        return "crashed"
    line = output[:MAX_LINE].split(b"\n", 1)[0].decode("ascii", "replace")
    return line if OUTCOME_RE.fullmatch(line) else "garbled"


def _stop(handle: object, timeout: float) -> int:
    assert isinstance(handle, subprocess.Popen) and 0 < timeout <= MAX_TIMEOUT
    if handle.stdin is not None:
        handle.stdin.close()
    try:
        code = handle.wait(timeout)
    except subprocess.TimeoutExpired:
        handle.kill()
        code = handle.wait()
    if handle.stdout is not None:
        handle.stdout.close()
    return code


def _spawn_holder(path: Path, method: str, timeout: float) -> tuple[str, object | None]:
    try:
        handle = subprocess.Popen(
            _child_argv(path, method, "hold"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError as exc:
        return f"error:{_errno_name(exc)}", None
    assert handle.stdout is not None
    ready, _, _ = select.select([handle.stdout], [], [], timeout)
    outcome = _parse(handle.stdout.readline(MAX_LINE)) if ready else "timeout"
    if outcome == "held":
        return outcome, handle
    _stop(handle, timeout)
    return outcome, None


def _holder_alive(handle: object) -> bool:
    assert isinstance(handle, subprocess.Popen)
    return handle.poll() is None


def _try_lock(path: Path, method: str, timeout: float) -> str:
    try:
        done = subprocess.run(
            _child_argv(path, method, "try"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout, check=False, start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError as exc:
        return f"error:{_errno_name(exc)}"
    return _parse(done.stdout)


def _remove_lock(path: Path) -> None:
    path.unlink(missing_ok=True)


def _random_token() -> str:
    return os.urandom(8).hex()


REAL_OPS = Ops(_create_lock, _spawn_holder, _holder_alive, _try_lock, _stop, _remove_lock, _random_token)


def _classify(row: Probe, alive: bool) -> tuple[str, str | None]:
    holder, contended, after = row["holder"], row["contended"], row["after_exit"]
    assert holder is not None
    if holder != "held":
        return "holder_failed", holder
    assert contended is not None and after is not None
    if not alive:
        return "holder_died", "holder_exited_early"
    if contended == "acquired":
        return "no_contention", "lock_not_enforced"
    if contended != "busy":
        return "contender_failed", contended
    if after == "busy":
        return "stale_after_exit", "lock_outlives_holder"
    if after != "acquired":
        return "contender_failed", after
    return "ok", None


def _checked(row: Probe) -> Probe:
    assert row["status"] in STATUSES
    assert (row["cause"] is None) == (row["status"] == "ok")
    assert (row["holder"] is None) == (row["status"] == "create_denied")
    held = row["holder"] == "held"
    assert held == (row["contended"] is not None) == (row["after_exit"] is not None)
    assert held == (row["holder_exit"] is not None)
    ok = held and row["contended"] == "busy" and row["after_exit"] == "acquired"
    assert ok == (row["status"] == "ok")
    for value in (row["holder"], row["contended"], row["after_exit"]):
        assert value is None or OUTCOME_RE.fullmatch(value), value
    return row


def _exercise(row: Probe, ops: Ops, lock: Path, method: str, timeout: float) -> None:
    holder, handle = ops.hold(lock, method, timeout)
    assert OUTCOME_RE.fullmatch(holder) and (handle is not None) == (holder == "held")
    row["holder"] = holder
    alive = False
    if handle is not None:
        try:
            row["contended"] = ops.attempt(lock, method, timeout)
            alive = ops.alive(handle)
        finally:
            row["holder_exit"] = ops.release(handle, timeout)
        row["after_exit"] = ops.attempt(lock, method, timeout)
    row["status"], row["cause"] = _classify(row, alive)


def _cleaned(ops: Ops, lock: Path) -> bool:
    try:
        ops.remove(lock)
    except OSError:
        return False
    return True


def probe_dir(directory: Path, method: str, timeout: float, ops: Ops) -> Probe:
    assert directory.is_absolute() and method in METHODS
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    token = ops.token()
    assert token.isascii() and token.isalnum() and 0 < len(token) <= 64
    lock = directory / f"{LOCK_PREFIX}{token}.lock"
    row: Probe = {
        "dir": str(directory), "lock": lock.name, "status": "create_denied", "cause": None,
        "holder": None, "contended": None, "after_exit": None, "holder_exit": None, "cleaned": True,
    }
    try:
        ops.prepare(lock)
    except OSError as exc:
        row["cause"] = _errno_name(exc)
        return _checked(row)
    try:
        _exercise(row, ops, lock, method, timeout)
    finally:
        row["cleaned"] = _cleaned(ops, lock)
    return _checked(row)


def _resolve_dirs(dirs: Sequence[Path]) -> list[Path]:
    if not 0 < len(dirs) <= MAX_DIRS:
        raise ValueError(f"expected 1 to {MAX_DIRS} directories, got {len(dirs)}")
    resolved: list[Path] = []
    for directory in dirs:
        absolute = directory.absolute()
        if not absolute.is_dir():
            raise ValueError(f"not a directory: {directory}")
        if absolute in resolved:
            raise ValueError(f"duplicate directory: {directory}")
        resolved.append(absolute)
    assert len(resolved) == len(dirs)
    return resolved


def build_report(
    dirs: Sequence[Path], method: str, timeout: float, ops: Ops = REAL_OPS
) -> dict[str, Any]:
    if method not in METHODS:
        raise ValueError(f"unknown lock method: {method}")
    rows = [probe_dir(directory, method, timeout, ops) for directory in _resolve_dirs(dirs)]
    findings = sum(row["status"] != "ok" or not row["cleaned"] for row in rows)
    assert 0 <= findings <= len(rows)
    return {
        "schema": SCHEMA,
        "method": method,
        "timeout": timeout,
        "dirs": rows,
        "finding_count": findings,
        "ok": findings == 0,
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Output lock probe: method={report['method']} dirs={len(report['dirs'])} "
        f"findings={report['finding_count']} {verdict}"
    ]
    for row in report["dirs"]:
        lines.append(
            f"{ascii(row['dir'])}: {row['status']} cause={row['cause'] or '-'} "
            f"holder={row['holder'] or '-'} contended={row['contended'] or '-'} "
            f"after_exit={row['after_exit'] or '-'} holder_exit={row['holder_exit']} "
            f"cleaned={row['cleaned']}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _execute(args: argparse.Namespace, ops: Ops) -> int:
    dirs = args.dirs or [Path.cwd()]
    return _emit(args, build_report(dirs, args.method, args.timeout, ops))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


class _FakeHolder:
    def __init__(self, path: Path, alive: bool) -> None:
        self.path = path
        self.alive = alive


class _FakeWorld:
    def __init__(self, faults: Mapping[Path, str], seed: int) -> None:
        assert all(fault in DST_EXPECTED for fault in faults.values())
        self.faults = dict(faults)
        self.rng = random.Random(seed)
        self.locks: set[Path] = set()
        self.released: set[Path] = set()
        self.live: list[_FakeHolder] = []
        self.spawned = 0
        self.attempts = 0

    def ops(self) -> Ops:
        return Ops(self.prepare, self.hold, self.alive, self.attempt, self.release, self.remove, self.token)

    def token(self) -> str:
        return f"{self.rng.getrandbits(64):016x}"

    def prepare(self, path: Path) -> None:
        if self.faults[path.parent] == "create_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        _create_lock(path)

    def hold(self, path: Path, method: str, timeout: float) -> tuple[str, object | None]:
        assert path.is_file() and method in METHODS and timeout > 0
        assert path not in self.locks and not self.live
        self.spawned += 1
        fault = self.faults[path.parent]
        if fault == "holder_enolck":
            return "error:ENOLCK", None
        if fault == "holder_timeout":
            return "timeout", None
        if fault not in ("no_enforce", "holder_crash"):
            self.locks.add(path)
        holder = _FakeHolder(path, fault != "holder_crash")
        self.live.append(holder)
        return "held", holder

    def alive(self, handle: object) -> bool:
        assert isinstance(handle, _FakeHolder) and handle in self.live
        return handle.alive

    def attempt(self, path: Path, method: str, timeout: float) -> str:
        assert path.is_file() and method in METHODS and timeout > 0
        self.attempts += 1
        fault = self.faults[path.parent]
        released = path in self.released
        if fault == "contender_error" and not released:
            return "error:EIO"
        if fault == "after_error" and released:
            return "error:EIO"
        return "busy" if path in self.locks else "acquired"

    def release(self, handle: object, timeout: float) -> int:
        assert isinstance(handle, _FakeHolder) and timeout > 0
        self.live.remove(handle)
        handle.alive = False
        self.released.add(handle.path)
        fault = self.faults[handle.path.parent]
        if fault != "stale_lock":
            self.locks.discard(handle.path)
        return -9 if fault == "release_hang" else 0

    def remove(self, path: Path) -> None:
        if self.faults[path.parent] == "cleanup_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        path.unlink(missing_ok=True)
        self.locks.discard(path)


def _dst_check(report: Mapping[str, Any], world: _FakeWorld) -> None:
    rows = report["dirs"]
    assert [Path(row["dir"]) for row in rows] == list(world.faults)
    assert not world.live and not world.locks
    held = 0
    for row in rows:
        directory = Path(row["dir"])
        fault = world.faults[directory]
        assert (row["status"], row["cause"]) == DST_EXPECTED[fault], (fault, row)
        assert row["cleaned"] == (fault != "cleanup_denied")
        exit_code = None if row["holder"] != "held" else -9 if fault == "release_hang" else 0
        assert row["holder_exit"] == exit_code, (fault, row)
        leftovers = sorted(directory.iterdir())
        assert len(leftovers) == int(fault == "cleanup_denied"), leftovers
        for leftover in leftovers:
            assert leftover.name == row["lock"] and leftover.name.startswith(LOCK_PREFIX)
            leftover.unlink()
        held += int(row["holder"] == "held")
    assert world.attempts == 2 * held
    assert world.spawned == sum(fault != "create_denied" for fault in world.faults.values())
    failed = sum(DST_EXPECTED[fault][0] != "ok" or fault == "cleanup_denied"
                 for fault in world.faults.values())
    assert report["finding_count"] == failed and report["ok"] == (failed == 0)


def _dst_seed(root: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        base = root / f"seed-{seed}" / f"step-{step}"
        faults: dict[Path, str] = {}
        for index in range(rng.randint(1, 3)):
            directory = base / f"dir-{index}"
            directory.mkdir(parents=True)
            faults[directory] = rng.choice(DST_FAULTS)
        method = rng.choice(METHODS)
        renders = []
        for _ in range(2):
            world = _FakeWorld(faults, seed * 1_000 + step)
            report = build_report(list(faults), method, 1.0, world.ops())
            _dst_check(report, world)
            renders.append(canon(report))
        assert renders[0] == renders[1]
        seen.update(faults.values())
    return seen


def _dst_real_faults(directory: Path) -> None:
    decoy = directory / f"{LOCK_PREFIX}decoy.lock"
    _create_lock(decoy)
    elsewhere = REAL_OPS._replace(hold=lambda _path, method, timeout: _spawn_holder(decoy, method, timeout))
    row = build_report((directory,), DEFAULT_METHOD, DEFAULT_TIMEOUT, elsewhere)["dirs"][0]
    assert (row["status"], row["cause"]) == ("no_contention", "lock_not_enforced"), row
    assert row["holder_exit"] == 0 and row["after_exit"] == "acquired"
    decoy.unlink()
    parked: list[object] = []

    def park(handle: object, _timeout: float) -> int:
        parked.append(handle)
        return 0

    try:
        lingering = REAL_OPS._replace(release=park)
        row = build_report((directory,), "lockf", DEFAULT_TIMEOUT, lingering)["dirs"][0]
        assert (row["status"], row["cause"]) == ("stale_after_exit", "lock_outlives_holder"), row
        assert row["contended"] == "busy" and len(parked) == 1 and _holder_alive(parked[0])
    finally:
        codes = [_stop(handle, DEFAULT_TIMEOUT) for handle in parked]
    assert codes == [0] and not any(directory.iterdir())


def _dst_real(root: Path) -> None:
    directory = root / "real"
    directory.mkdir()
    for method in METHODS:
        report = build_report((directory,), method, DEFAULT_TIMEOUT)
        row = report["dirs"][0]
        assert row["status"] == "ok" and row["cause"] is None, row
        assert row["holder"] == "held" and row["holder_exit"] == 0 and row["cleaned"]
        assert report["ok"] and not any(directory.iterdir())
    assert _try_lock(directory / "missing.lock", DEFAULT_METHOD, DEFAULT_TIMEOUT) == "error:ENOENT"
    outcome, handle = _spawn_holder(directory / "missing.lock", "lockf", DEFAULT_TIMEOUT)
    assert outcome == "error:ENOENT" and handle is None
    assert _parse(b"") == "crashed" and _parse(b"bogus\n") == "garbled"
    _dst_real_faults(directory)


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--method" in output and "--strict" in output and errors == ""
    real = str(root / "real")
    invalid = (
        ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "61"), ("--timeout", "x"),
        ("--method", "fcntl"), ("--dir", str(root / "missing")),
        ("--dir", real, "--dir", real), tuple(["--dir", real] * (MAX_DIRS + 1)),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.dirs is None and args.out is None and not args.strict and not args.json
    assert args.method == DEFAULT_METHOD and args.timeout == DEFAULT_TIMEOUT


def _dst_cli(root: Path) -> None:
    real = str(root / "real")
    code, output, errors = _capture(lambda: main(("--dir", real, "--json", "--method", "lockf")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    assert report["method"] == "lockf"
    target = root / "nested" / "probe.json"
    code, output, errors = _capture(lambda: main(("--dir", real, "--strict", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8").startswith("Output lock probe: method=flock")
    weak = root / "weak"
    weak.mkdir()
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        args = build_parser().parse_args(("--dir", str(weak), *flags))
        world = _FakeWorld({weak: "no_enforce"}, 99)
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops()))
        assert code == expected and errors == "" and "no_contention" in output
        assert "lock_not_enforced" in output and not any(weak.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-output-lock-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", seed))
        assert seen == set(DST_FAULTS), sorted(set(DST_FAULTS) - seen)
        _dst_real(scratch)
        _dst_usage(scratch)
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())

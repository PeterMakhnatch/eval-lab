from __future__ import annotations

import argparse
import errno
import io
import json
import math
import os
import random
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from typing import NamedTuple, NoReturn, TypedDict

from .rt_common import canon

SCHEMA = 1
ROUTES = ("file", "stdout", "stderr")
DEFAULT_DEVICE = "/dev/full"
DEFAULT_NAME = "summary.json"
DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 3600.0
MAX_ARGS = 4096
MAX_NAME = 255
PLACEHOLDERS = ("{evidence}", "{evidence_dir}")
CONTROL_PAYLOAD = b"repo-suites evidence probe\n"
CONTROL_BUFFER = 4096
STREAM_FLAGS = os.O_WRONLY | os.O_NOCTTY | os.O_CLOEXEC
MEASURED = ("failure_reported", "silent_success")
STATUSES = (*MEASURED, "control_failed", "launch_failed", "timeout", "baseline_failed",
            "evidence_not_written", "route_replaced")
DST_SEEDS = (3, 11, 42, 2024, 31337)
DST_STEPS = 24
DST_TIMEOUT = 7.5
DST_REAL_TIMEOUT = 30.0
DST_EXPECTED = {
    "honest": "failure_reported", "swallow_write": "silent_success", "swallow_flush": "silent_success",
    "idle": "evidence_not_written", "broken": "baseline_failed", "atomic": "route_replaced",
    "hang": "timeout", "late_hang": "timeout", "absent": "launch_failed",
}
DST_BEHAVIORS = tuple(sorted(DST_EXPECTED))
DST_DEVICE_FAULTS = ("ok", "ok", "ok", "ok", "ok", "discards", "eio", "missing")
DST_NAMES = (DEFAULT_NAME, "summary.json.tmp", "events.jsonl", "reward with space.json")
DST_EVIDENCE = b"evidence\n"
DST_HONEST = 'import sys\nwith open(sys.argv[1], "w") as stream:\n    stream.write("evidence\\n")\n'
DST_SWALLOW_FLUSH = ('import sys\nstream = open(sys.argv[1], "w")\nstream.write("evidence\\n")\n'
                     "try:\n    stream.close()\nexcept OSError:\n    pass\n")
DST_SWALLOW_WRITE = ("import os, sys\nfd = os.open(sys.argv[1], os.O_WRONLY)\n"
                     'try:\n    os.write(fd, b"evidence\\n")\nexcept OSError:\n    pass\n')
DST_ATOMIC = ('import os, sys\nwith open(sys.argv[1] + ".tmp", "w") as stream:\n'
              '    stream.write("evidence\\n")\nos.replace(sys.argv[1] + ".tmp", sys.argv[1])\n')
DST_PRINT = 'print("evidence")\n'
DST_PRINT_SWALLOW = 'import os\ntry:\n    print("evidence", flush=True)\nexcept OSError:\n    os._exit(0)\n'
DST_STDERR = 'import os\nos.write(2, b"evidence\\n")\n'
DST_HANG = "import time\ntime.sleep(30)\n"


class Attempt(TypedDict):
    stage: str
    errno: str | None


class Control(TypedDict):
    unbuffered: Attempt
    buffered: Attempt
    ok: bool


class Phase(TypedDict):
    status: str
    exit_code: int | None
    error: str | None
    route_intact: bool


class Report(TypedDict):
    schema: int
    route: str
    name: str
    device: str
    command: str
    control: Control
    baseline: Phase | None
    baseline_bytes: int | None
    fault: Phase | None
    status: str
    measured: bool
    ok: bool
    finding_count: int


class Outcome(NamedTuple):
    status: str
    exit_code: int | None
    error: str | None


class Ops(NamedTuple):
    attempt: Callable[[str, bytes, int], Attempt]
    spawn: Callable[[tuple[str, ...], str | None, str | None, float], Outcome]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be a number of seconds in (0, {MAX_TIMEOUT:g}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.runner_evidence_enospc",
        description="Run a runner command with a required evidence file routed to a writable "
        "sink, then to /dev/full, where a write or the final flush fails with ENOSPC. "
        "Flag the runner if it still exits 0.",
        epilog="The file route replaces {evidence} with a symbolic link to the device and "
        "{evidence_dir} with the directory of that link. The stdout and stderr routes open the "
        "device as that stream. The baseline run must exit 0 and write at least 1 byte. "
        "A runner that replaces the link with a temporary file and a rename is unmeasured: "
        "give the temporary file name with --name. The command runs 2 times. "
        "Exit codes: 0 report written, 1 with --strict when the run is flagged or unmeasured, "
        "2 usage or probe error.",
    )
    parser.add_argument("--route", choices=ROUTES, default=ROUTES[0],
                        help="how the runner reaches the evidence file (default: file)")
    parser.add_argument("--name", default=DEFAULT_NAME, metavar="FILENAME",
                        help=f"evidence file name for the file route (default: {DEFAULT_NAME})")
    parser.add_argument("--device", default=DEFAULT_DEVICE, metavar="PATH",
                        help=f"character device that refuses every write (default: {DEFAULT_DEVICE})")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"deadline for each run of the command (default: {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--strict", action="store_true", help="exit 1 when flagged or unmeasured")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    parser.add_argument("command", nargs="+", metavar="COMMAND",
                        help="runner command and its arguments; put it after --")
    return parser


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "UNKNOWN")


def _write_attempt(device: str, payload: bytes, buffering: int) -> Attempt:
    assert payload and (buffering == 0 or len(payload) < buffering)
    stage = "open"
    stream = None
    try:
        fd = os.open(device, STREAM_FLAGS | os.O_NONBLOCK)
        if not stat.S_ISCHR(os.fstat(fd).st_mode):
            os.close(fd)
            return {"stage": "device", "errno": None}
        stream = os.fdopen(fd, "wb", buffering=buffering)
        stage = "write"
        stream.write(payload)
        stage = "flush"
        stream.flush()
        stage = "close"
        stream.close()
    except OSError as exc:
        return {"stage": stage, "errno": _errno_name(exc)}
    finally:
        if stream is not None:
            with suppress(OSError):
                stream.close()
    return {"stage": "none", "errno": None}


def _spawn(argv: tuple[str, ...], stdout: str | None, stderr: str | None, timeout: float) -> Outcome:
    assert argv and 0 < timeout <= MAX_TIMEOUT
    with ExitStack() as stack:
        streams: list[int] = []
        for path in (stdout, stderr):
            streams.append(subprocess.DEVNULL if path is None else os.open(path, STREAM_FLAGS))
            if path is not None:
                stack.callback(os.close, streams[-1])
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=streams[0],
                                    stderr=streams[1], start_new_session=True)
        except OSError as exc:
            return Outcome("launch_failed", None, _errno_name(exc))
        with proc:
            try:
                return Outcome("exited", proc.wait(timeout=timeout), None)
            except subprocess.TimeoutExpired:
                return Outcome("timeout", None, None)
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)


REAL_OPS = Ops(_write_attempt, _spawn)


def _validate(command: Sequence[str], route: str, name: str, device: str, timeout: float) -> None:
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    if route not in ROUTES:
        raise ValueError(f"unknown route: {route}")
    if not 0 < len(command) <= MAX_ARGS or not command[0] or any("\x00" in arg for arg in command):
        raise ValueError(f"expected a runner command of 1..{MAX_ARGS} arguments without NUL")
    if not 0 < len(name) <= MAX_NAME or name in (".", "..") or "/" in name or "\x00" in name:
        raise ValueError(f"invalid evidence file name: {name!r}")
    if not os.path.isabs(device) or "\x00" in device:
        raise ValueError("--device must be an absolute path")
    used = any(token in arg for arg in command for token in PLACEHOLDERS)
    if route == "file" and not used:
        raise ValueError("the file route needs {evidence} or {evidence_dir} in the command")
    if route != "file" and used:
        raise ValueError(f"the {route} route does not replace {{evidence}} or {{evidence_dir}}")


def _control(device: str, ops: Ops) -> Control:
    unbuffered = ops.attempt(device, CONTROL_PAYLOAD, 0)
    buffered = ops.attempt(device, CONTROL_PAYLOAD, CONTROL_BUFFER)
    ok = (unbuffered["stage"], buffered["stage"]) == ("write", "flush") and (
        unbuffered["errno"] == buffered["errno"] == "ENOSPC"
    )
    return {"unbuffered": unbuffered, "buffered": buffered, "ok": ok}


def _run_phase(command: Sequence[str], route: str, name: str, target: str, directory: Path,
               timeout: float, ops: Ops) -> Phase:
    assert route in ROUTES and os.path.isabs(target) and directory.is_absolute()
    intact = True
    if route == "file":
        directory.mkdir()
        link = directory / name
        os.symlink(target, link)
        evidence, parent = PLACEHOLDERS
        argv = tuple(arg.replace(parent, str(directory)).replace(evidence, str(link)) for arg in command)
        outcome = ops.spawn(argv, None, None, timeout)
        intact = link.is_symlink() and os.readlink(link) == target
    elif route == "stdout":
        outcome = ops.spawn(tuple(command), target, None, timeout)
    else:
        outcome = ops.spawn(tuple(command), None, target, timeout)
    assert (outcome.status == "exited") == (outcome.exit_code is not None), outcome
    return {"status": outcome.status, "exit_code": outcome.exit_code, "error": outcome.error,
            "route_intact": intact}


def _blocked(phase: Phase, size: int | None) -> str | None:
    if phase["status"] != "exited":
        assert phase["status"] in ("launch_failed", "timeout"), phase
        return phase["status"]
    if not phase["route_intact"]:
        return "route_replaced"
    if size is None:
        return None
    assert size >= 0
    if phase["exit_code"] != 0:
        return "baseline_failed"
    return None if size else "evidence_not_written"


def build_report(
    command: Sequence[str], route: str = ROUTES[0], name: str = DEFAULT_NAME,
    device: str = DEFAULT_DEVICE, timeout: float = DEFAULT_TIMEOUT, ops: Ops = REAL_OPS,
    *, scratch: Path | None = None,
) -> Report:
    _validate(command, route, name, device, timeout)
    control = _control(device, ops)
    baseline: Phase | None = None
    fault: Phase | None = None
    size: int | None = None
    status = "control_failed"
    if control["ok"]:
        with tempfile.TemporaryDirectory(prefix="rs-evidence-enospc-", dir=scratch) as raw:
            base = Path(raw).resolve()
            sink = base / "sink"
            os.close(os.open(sink, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            baseline = _run_phase(command, route, name, str(sink), base / "baseline", timeout, ops)
            size = os.stat(sink).st_size
            status = _blocked(baseline, size)
            if status is None:
                fault = _run_phase(command, route, name, device, base / "fault", timeout, ops)
                silent = "silent_success" if fault["exit_code"] == 0 else "failure_reported"
                status = _blocked(fault, None) or silent
    measured = fault is not None and _blocked(fault, None) is None
    assert status in STATUSES and (status in MEASURED) == measured
    return {
        "schema": SCHEMA, "route": route, "name": name, "device": device, "command": command[0],
        "control": control, "baseline": baseline, "baseline_bytes": size, "fault": fault,
        "status": status, "measured": measured, "ok": status == "failure_reported",
        "finding_count": int(status == "silent_success"),
    }


def _text(report: Report) -> str:
    verdict = "PASS" if report["ok"] else "FLAG" if report["measured"] else "UNMEASURED"
    unbuffered, buffered = report["control"]["unbuffered"], report["control"]["buffered"]
    lines = [
        f"{verdict} {report['status']} route={report['route']} name={report['name']!r} "
        f"device={report['device']!r} command={report['command']!r}",
        f"control unbuffered={unbuffered['stage']}:{unbuffered['errno'] or '-'} "
        f"buffered={buffered['stage']}:{buffered['errno'] or '-'}",
    ]
    for label, phase in (("baseline", report["baseline"]), ("fault", report["fault"])):
        if phase is None:
            lines.append(f"{label} not_run")
            continue
        code = "-" if phase["exit_code"] is None else phase["exit_code"]
        error = f" ({phase['error']})" if phase["error"] else ""
        lines.append(f"{label} {phase['status']} exit_code={code} "
                     f"route_intact={phase['route_intact']}{error}")
    if report["baseline_bytes"] is not None:
        lines.append(f"baseline_bytes={report['baseline_bytes']}")
    return "\n".join(lines)


def _run(argv: Sequence[str] | None, ops: Ops) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.command, args.route, args.name, args.device, args.timeout, ops)
        text = canon(report) if args.json else _text(report)
        if args.out is None:
            print(text, flush=True)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    return _run(argv, REAL_OPS)


class _FakeWorld:
    def __init__(self, seed: int, device: str, name: str, device_fault: str) -> None:
        assert device_fault in DST_DEVICE_FAULTS
        self.rng = random.Random(seed)
        self.device, self.name, self.device_fault = device, name, device_fault
        self.spawns: list[bool] = []
        self.failures: list[str] = []

    def ops(self) -> Ops:
        return Ops(self.attempt, self.spawn)

    def attempt(self, device: str, payload: bytes, buffering: int) -> Attempt:
        assert device == self.device and payload and buffering in (0, CONTROL_BUFFER)
        if self.device_fault == "missing":
            return {"stage": "open", "errno": "ENOENT"}
        if self.device_fault == "discards":
            return {"stage": "none", "errno": None}
        code = "EIO" if self.device_fault == "eio" else "ENOSPC"
        return {"stage": "flush" if buffering else "write", "errno": code}

    def _target(self, argv: tuple[str, ...], stdout: str | None, stderr: str | None) -> str:
        stream = stdout or stderr
        if stream is not None:
            assert (stdout is None) != (stderr is None) and len(argv) == 1
            return stream
        assert len(argv) == 2 and "{" not in argv[1], argv
        return os.path.join(argv[1][6:], self.name) if argv[1].startswith("--dir=") else argv[1]

    def spawn(self, argv: tuple[str, ...], stdout: str | None, stderr: str | None, timeout: float) -> Outcome:
        assert timeout == DST_TIMEOUT and self.device_fault == "ok"
        behavior = argv[0]
        target = self._target(argv, stdout, stderr)
        linked = os.path.islink(target)
        full = self.device == (os.readlink(target) if linked else target)
        self.spawns.append(full)
        if behavior == "absent":
            return Outcome("launch_failed", None, "ENOENT")
        if behavior == "hang" or (behavior == "late_hang" and full):
            return Outcome("timeout", None, None)
        if behavior in ("idle", "broken"):
            return Outcome("exited", 2 * (behavior == "broken"), None)
        payload = self.rng.randbytes(self.rng.randint(1, 64))
        if behavior == "atomic" and linked:
            Path(target + ".tmp").write_bytes(payload)
            os.replace(target + ".tmp", target)
            return Outcome("exited", 0, None)
        if full:
            self.failures.append("write" if behavior == "swallow_write" else "flush")
            return Outcome("exited", int(not behavior.startswith("swallow")), None)
        with open(target, "ab") as stream:
            stream.write(payload)
        return Outcome("exited", 0, None)


def _dst_forbidden(*args: object) -> NoReturn:
    raise AssertionError(f"the device and the runner must stay untouched: {args!r}")


def _dst_cli(*args: str, ops: Ops = REAL_OPS) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = _run(args, ops)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_child(script: str, *args: str) -> tuple[str, ...]:
    return (sys.executable, "-I", "-S", "-c", script, *args)


def _dst_usage() -> None:
    code, text, errors = _dst_cli("--help")
    assert code == 0 and not errors
    flags = ("--route", "--name", "--device", "--timeout", "--strict", "--json", "--out")
    assert all(flag in text for flag in (*flags, *PLACEHOLDERS))
    runner = ("--", "runner", "{evidence}")
    usage = (
        (), ("--", "runner"), ("--route", "pipe", *runner), ("--route", "stdout", *runner),
        ("--route", "stderr", "--", "runner", "--dir={evidence_dir}"),
        ("--timeout", "0", *runner), ("--timeout", "nan", *runner), ("--timeout", "3601", *runner),
        ("--timeout", "inf", *runner), ("--timeout", "soon", *runner), ("--name", "", *runner),
        ("--name", "a/b", *runner), ("--name", "..", *runner),
        ("--name", "n" * (MAX_NAME + 1), *runner), ("--device", "dev/full", *runner),
        ("--", "", "{evidence}"), ("--", "runner", "{evidence}\x00"),
    )
    forbidden = Ops(_dst_forbidden, _dst_forbidden)
    for args in usage:
        code, text, errors = _dst_cli(*args, ops=forbidden)
        assert code == 2 and not text and "error:" in errors, args
    args = build_parser().parse_args(("--", "keys", "run", "--", "runner", "--out={evidence}"))
    assert args.command == ["keys", "run", "--", "runner", "--out={evidence}"]
    assert (args.route, args.name, args.device) == ("file", DEFAULT_NAME, DEFAULT_DEVICE)
    assert args.timeout == DEFAULT_TIMEOUT and args.out is None
    assert not args.strict and not args.json


def _dst_check(report: Report, world: _FakeWorld, behavior: str, route: str, fault: str) -> None:
    stream_atomic = behavior == "atomic" and route != "file"
    expected = "failure_reported" if stream_atomic else DST_EXPECTED[behavior]
    status = report["status"]
    assert status == ("control_failed" if fault != "ok" else expected), (behavior, route, fault, report)
    assert report["ok"] == (status == "failure_reported")
    assert report["measured"] == (status in MEASURED) == bool(world.failures)
    assert report["finding_count"] == int(status == "silent_success")
    assert report["control"]["ok"] == (fault == "ok")
    runs = 0 if fault != "ok" else 2 if status in MEASURED or behavior == "late_hang" else 1
    assert world.spawns == [False, True][:runs], (behavior, world.spawns)
    assert (report["baseline"] is not None, report["fault"] is not None) == (runs > 0, runs > 1)
    assert (report["baseline_bytes"] is None) == (runs == 0)
    assert runs < 2 or report["baseline_bytes"]
    if status == "silent_success":
        phase = report["fault"]
        assert phase is not None and phase["exit_code"] == 0 and phase["route_intact"]
        assert world.failures == ["write" if behavior == "swallow_write" else "flush"]
    verdict = "PASS" if report["ok"] else "FLAG" if report["measured"] else "UNMEASURED"
    assert _text(report).startswith(f"{verdict} {status} route={route} ")


def _dst_seed(fixture: Path, seed: int) -> set[tuple[str, str]]:
    rng = random.Random(seed)
    device = str(fixture / "simulated-full")
    seen: set[tuple[str, str]] = set()
    for step in range(DST_STEPS):
        behavior, route = rng.choice(DST_BEHAVIORS), rng.choice(ROUTES)
        fault, name = rng.choice(DST_DEVICE_FAULTS), rng.choice(DST_NAMES)
        argument = rng.choice(("{evidence}", "--dir={evidence_dir}"))
        command = (behavior, argument) if route == "file" else (behavior,)
        scratch = fixture / f"seed-{seed}-step-{step}"
        scratch.mkdir()
        renders = []
        for _ in range(2):
            world = _FakeWorld(seed * 1_000 + step, device, name, fault)
            report = build_report(command, route, name, device, DST_TIMEOUT, world.ops(),
                                  scratch=scratch)
            _dst_check(report, world, behavior, route, fault)
            assert not any(scratch.iterdir())
            renders.append(canon(report))
            seen.add((report["status"], behavior))
        assert renders[0] == renders[1]
    return seen


def _dst_flags(fixture: Path) -> None:
    device = str(fixture / "simulated-full")
    base = ("--device", device, "--timeout", str(DST_TIMEOUT))
    world = _FakeWorld(1, device, DEFAULT_NAME, "ok")
    command = ("--", "honest", "{evidence}")
    code, text, errors = _dst_cli(*base, "--json", "--strict", *command, ops=world.ops())
    report = json.loads(text)
    assert code == 0 and not errors and text == canon(report) + "\n"
    assert report["ok"] and report["status"] == "failure_reported" and report["schema"] == SCHEMA
    assert (report["command"], report["route"], report["name"]) == ("honest", "file", DEFAULT_NAME)
    for strict, expected in (((), 0), (("--strict",), 1)):
        world = _FakeWorld(2, device, DEFAULT_NAME, "ok")
        code, text, errors = _dst_cli(*base, *strict, "--route", "stdout", "--", "swallow_flush",
                                      ops=world.ops())
        assert code == expected and not errors
        assert text.startswith("FLAG silent_success route=stdout ") and "fault exited" in text
    out = fixture / "nested" / "report.json"
    world = _FakeWorld(3, device, DEFAULT_NAME, "discards")
    code, text, errors = _dst_cli(*base, "--json", "--strict", "--out", str(out), *command,
                                  ops=world.ops())
    assert code == 1 and not text and not errors
    written = out.read_text(encoding="utf-8")
    report = json.loads(written)
    assert written == canon(report) + "\n"
    assert report["status"] == "control_failed" and not report["measured"] and not world.spawns
    assert "baseline not_run" in _text(report) and "buffered=none:-" in _text(report)


def _dst_control(fixture: Path) -> None:
    ops = REAL_OPS._replace(spawn=_dst_forbidden)
    regular = fixture / "regular-device"
    regular.write_bytes(b"keep")
    cases = ((str(fixture / "absent-device"), ("open", "ENOENT")), (str(regular), ("device", None)),
             (os.devnull, ("none", None)))
    for device, expected in cases:
        report = build_report(("runner", "{evidence}"), device=device, ops=ops, scratch=fixture)
        control = report["control"]
        assert report["status"] == "control_failed" and not control["ok"]
        assert not report["measured"] and not report["ok"] and report["finding_count"] == 0
        assert report["baseline"] is None and report["fault"] is None
        for attempt in (control["unbuffered"], control["buffered"]):
            assert (attempt["stage"], attempt["errno"]) == expected, (device, attempt)
    assert regular.read_bytes() == b"keep"
    code, text, errors = _dst_cli("--device", os.devnull, "--strict", "--", "runner", "{evidence}", ops=ops)
    assert code == 1 and not errors and text.startswith("UNMEASURED control_failed ")


def _dst_real_spawn(fixture: Path) -> None:
    ops = REAL_OPS._replace(attempt=_FakeWorld(0, os.devnull, DEFAULT_NAME, "ok").attempt)
    scratch = fixture / "real-spawn"
    scratch.mkdir()
    name = "custom.json"
    cases = (
        ("file", _dst_child(DST_HONEST, "{evidence_dir}/" + name), 0, "silent_success", None),
        ("stdout", _dst_child(DST_PRINT), 0, "silent_success", None),
        ("file", _dst_child(DST_ATOMIC, "{evidence}"), 0, "route_replaced", None),
        ("file", (str(fixture / "absent-runner"), "{evidence}"), 0, "launch_failed", "ENOENT"),
        ("file", _dst_child(DST_HANG, "{evidence}"), 0.05, "timeout", None),
    )
    for route, command, timeout, expected, error in cases:
        report = build_report(command, route, name, os.devnull, timeout or DST_REAL_TIMEOUT, ops,
                              scratch=scratch)
        baseline = report["baseline"]
        assert report["status"] == expected and baseline is not None, report
        assert baseline["error"] == error and report["command"] == command[0]
        assert (report["fault"] is not None) == (expected == "silent_success")
        assert report["baseline_bytes"] == len(DST_EVIDENCE) * (expected == "silent_success")
        assert baseline["route_intact"] == (expected != "route_replaced")
        assert not any(scratch.iterdir())


def _dst_full_device(fixture: Path) -> None:
    scratch = fixture / "full-device"
    scratch.mkdir()
    cases = (
        ("file", DST_HONEST, "failure_reported"), ("file", DST_SWALLOW_FLUSH, "silent_success"),
        ("file", DST_SWALLOW_WRITE, "silent_success"), ("stdout", DST_PRINT, "failure_reported"),
        ("stdout", DST_PRINT_SWALLOW, "silent_success"), ("stderr", DST_STDERR, "failure_reported"),
    )
    for route, script, expected in cases:
        command = _dst_child(script, *(("{evidence}",) if route == "file" else ()))
        report = build_report(command, route, timeout=DST_REAL_TIMEOUT, scratch=scratch)
        baseline, fault = report["baseline"], report["fault"]
        assert report["status"] == expected and report["control"]["ok"], report
        assert baseline is not None and fault is not None and baseline["exit_code"] == 0
        assert report["baseline_bytes"] == len(DST_EVIDENCE)
        assert (fault["exit_code"] == 0) == (expected == "silent_success")
        assert baseline["route_intact"] and fault["route_intact"]
        assert not any(scratch.iterdir())
    code, text, errors = _dst_cli("--json", "--out", DEFAULT_DEVICE, "--",
                                  *_dst_child(DST_HONEST, "{evidence}"))
    assert code == 2 and not text and "No space left" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_usage()
    with tempfile.TemporaryDirectory(dir=root) as directory:
        fixture = Path(directory).resolve()
        seen: set[tuple[str, str]] = set()
        for seed in DST_SEEDS:
            seen |= _dst_seed(fixture, seed)
        assert {status for status, _ in seen} == set(STATUSES), seen
        assert seen >= {(status, behavior) for behavior, status in DST_EXPECTED.items()}, seen
        _dst_flags(fixture)
        _dst_control(fixture)
        _dst_real_spawn(fixture)
        if _control(DEFAULT_DEVICE, REAL_OPS)["ok"]:
            _dst_full_device(fixture)


if __name__ == "__main__":
    raise SystemExit(main())

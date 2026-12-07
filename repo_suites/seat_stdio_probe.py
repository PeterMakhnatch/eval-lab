from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import random
import re
import select
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon
from .seat_dns_probe import _seats as task_seats

SCHEMA = 1
MAX_SEATS = 64
MAX_OUTPUT = 4096
MAX_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 5.0
MIN_STDIN_BYTES = 256
MAX_STDIN_BYTES = 1 << 20
DEFAULT_STDIN_BYTES = 4096
MIN_EXIT_CODE = 3
MAX_EXIT_CODE = 123
DEFAULT_EXIT_CODE = 43
SEAT_PYTHON = "python3"
OUT_PREFIX = "SEAT-STDIO-OUT-"
ERR_PREFIX = "SEAT-STDIO-ERR-"
STREAMS = ("stdin", "stdout", "stderr")
ALL_BYTES = bytes(range(256))
TOKEN_RE = re.compile(r"[0-9a-f]{16}")
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
REPORT_RE = re.compile(rb"(SEAT-STDIO-OUT-[0-9a-f]{16}) tty=([01]{3}) bytes=([0-9]{1,8}) sha256=([0-9a-f]{64})")
STATUSES = (
    "ok", "launch_failed", "timeout", "no_report", "tty_attached", "stdin_corrupted",
    "streams_merged", "stderr_lost", "stdout_altered", "exit_status_lost",
)
UNREPORTED = ("launch_failed", "timeout", "no_report", "streams_merged")
CHILD_FLAGS = ("-I", "-S", "-c")
CHILD_ARGS = 9
CHILD_SOURCE = (
    "import hashlib, os, sys\n"
    "out, err, code, limit = sys.argv[1:5]\n"
    "data = sys.stdin.buffer.read(int(limit) + 1)\n"
    "tty = ''.join(str(int(os.isatty(fd))) for fd in (0, 1, 2))\n"
    "digest = hashlib.sha256(data).hexdigest()\n"
    "print(f'{out} tty={tty} bytes={len(data)} sha256={digest}', flush=True)\n"
    "print(err, file=sys.stderr, flush=True)\n"
    "sys.exit(int(code))\n"
)
DST_SEEDS = (1, 7, 42, 2024, 31337)
DST_STEPS = 24
DST_EXPECTED = {
    "none": ("ok", None), "stderr_noise": ("ok", None),
    "launch_enoent": ("launch_failed", "ENOENT"), "launch_denied": ("launch_failed", "EACCES"),
    "timeout": ("timeout", "no_exit_before_deadline"), "silent": ("no_report", "exit:127"),
    "swapped": ("streams_merged", "stdout_on_stderr"), "merged": ("streams_merged", "stderr_on_stdout"),
    "tty_stdin": ("tty_attached", "stdin"), "tty_all": ("tty_attached", "stdin+stdout+stderr"),
    "stdin_truncated": ("stdin_corrupted", "truncated"), "stdin_crlf": ("stdin_corrupted", "altered"),
    "stdin_extended": ("stdin_corrupted", "extended"),
    "stderr_dropped": ("stderr_lost", "stderr_marker_missing"),
    "stdout_crlf": ("stdout_altered", "crlf"), "stdout_banner": ("stdout_altered", "noise"),
    "exit_zero": ("exit_status_lost", "exit:0"), "exit_one": ("exit_status_lost", "exit:1"),
    "exit_signal": ("exit_status_lost", "signal:9"),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))
DST_LAUNCH_ERRNO = {"launch_enoent": errno.ENOENT, "launch_denied": errno.EACCES}
DST_TTY = {"tty_stdin": "100", "tty_all": "111"}
DST_EXIT = {"exit_zero": 0, "exit_one": 1, "exit_signal": -9, "silent": 127}
DST_STDIN: dict[str, Callable[[bytes], bytes]] = {
    "stdin_truncated": lambda data: data[:4],
    "stdin_crlf": lambda data: data.replace(b"\r", b"\n"),
    "stdin_extended": lambda data: data + b"\n",
    "tty_all": lambda data: data[:4],
}
DST_LOSE_EXIT = "sh -c '\"$@\"; exit 0' sh"
DST_REAL = (
    (DST_LOSE_EXIT, "exit_status_lost", "exit:0"),
    ("sh -c '\"$@\" 2>&1' sh", "streams_merged", "stderr_on_stdout"),
    ("sh -c '\"$@\" </dev/null' sh", "stdin_corrupted", "truncated"),
    ("sh -c 'LC_ALL=C tr \"\\r\" \"\\n\" | \"$@\"' sh", "stdin_corrupted", "altered"),
    ("sh -c 'exit 127' sh", "no_report", "exit:127"),
    ("/nonexistent/seat-stdio-launcher", "launch_failed", "ENOENT"),
)

Runner = Callable[[Sequence[str], bytes, float], tuple[int, bytes, bytes]]


class Seat(NamedTuple):
    name: str
    launcher: tuple[str, ...]


class Plan(NamedTuple):
    python: str
    exit_code: int
    payload: bytes
    digest: str
    timeout: float


class Seen(NamedTuple):
    tty: list[str]
    count: int
    digest: str


class Ops(NamedTuple):
    run: Runner
    token: Callable[[], str]


class Probe(TypedDict):
    seat: str
    launcher: list[str]
    status: str
    cause: str | None
    returncode: int | None
    tty: list[str] | None
    stdin_seen: int | None
    stdin_intact: bool | None
    stderr_clean: bool | None


LOCAL_SEAT = Seat("local", ())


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
        prog="python -m repo_suites.seat_stdio_probe",
        description="Launch a probe child the way a seat command runs, without a TTY. Feed it binary stdin and require its "
        "stdout marker, its stderr marker and its nonzero exit status to come back unchanged and on separate streams.",
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--task-dir", type=Path, help="generated task directory; probes each seat in task.toml through docker compose exec -T")
    parser.add_argument("--project", help="running Docker Compose project for --task-dir")
    parser.add_argument("--via", dest="vias", action="append", metavar="COMMAND", help="launcher placed before the child, split by shell quoting; it must pass arguments unchanged (repeatable; default: launch the child directly)")
    parser.add_argument("--python", help=f"child interpreter (default: this interpreter, or {SEAT_PYTHON} behind a launcher)")
    parser.add_argument("--exit-code", type=int, default=DEFAULT_EXIT_CODE, help=f"status the child must exit with, {MIN_EXIT_CODE}..{MAX_EXIT_CODE}, clear of shell, launcher and signal statuses (default: {DEFAULT_EXIT_CODE})")
    parser.add_argument("--stdin-bytes", type=int, default=DEFAULT_STDIN_BYTES, help=f"binary stdin size, {MIN_STDIN_BYTES}..{MAX_STDIN_BYTES}; every byte value occurs (default: {DEFAULT_STDIN_BYTES})")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds per seat, in (0, 60]")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any seat fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _payload(size: int) -> bytes:
    assert MIN_STDIN_BYTES <= size <= MAX_STDIN_BYTES
    data = (ALL_BYTES * (size // len(ALL_BYTES) + 1))[:size]
    assert len(data) == size and data.startswith(ALL_BYTES)
    return data


def _run_process(argv: Sequence[str], payload: bytes, timeout: float) -> tuple[int, bytes, bytes]:
    assert argv and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    done = subprocess.run(list(argv), input=payload, capture_output=True, timeout=timeout, check=False, start_new_session=True)
    return done.returncode, done.stdout[: MAX_OUTPUT + 1], done.stderr[: MAX_OUTPUT + 1]


REAL_OPS = Ops(_run_process, lambda: os.urandom(8).hex())


def _exit_text(code: int) -> str:
    return f"signal:{-code}" if code < 0 else f"exit:{code}"


def _report_line(marker: str, tty: str, count: int, digest: str) -> bytes:
    return f"{marker} tty={tty} bytes={count} sha256={digest}".encode("ascii")


def _lines(output: bytes) -> list[bytes]:
    assert len(output) <= MAX_OUTPUT + 1
    return [line.removesuffix(b"\r") for line in output.split(b"\n")]


def _parse_report(stdout: bytes, marker: bytes) -> Seen | None:
    for line in _lines(stdout):
        match = REPORT_RE.fullmatch(line)
        if match is not None and match[1] == marker:
            flags = match[2].decode("ascii")
            tty = [name for name, flag in zip(STREAMS, flags, strict=True) if flag == "1"]
            return Seen(tty, int(match[3]), match[4].decode("ascii"))
    return None


def _classify(plan: Plan, marks: tuple[str, str], done: tuple[int, bytes, bytes], seen: Seen | None) -> tuple[str, str | None]:
    code, stdout, stderr = done
    out, err = marks[0].encode("ascii"), marks[1].encode("ascii")
    if seen is None:
        if out in stderr:
            return "streams_merged", "stdout_on_stderr"
        return "no_report", _exit_text(code)
    sent = len(plan.payload)
    resized = "truncated" if seen.count < sent else "extended"
    clean = _report_line(marks[0], "000", sent, plan.digest)
    checks = (
        (bool(seen.tty), "tty_attached", "+".join(seen.tty)),
        ((seen.count, seen.digest) != (sent, plan.digest), "stdin_corrupted", "altered" if seen.count == sent else resized),
        (err in stdout, "streams_merged", "stderr_on_stdout"),
        (err not in _lines(stderr), "stderr_lost", "stderr_marker_missing"),
        (stdout != clean + b"\n", "stdout_altered", "crlf" if stdout == clean + b"\r\n" else "noise"),
        (code != plan.exit_code, "exit_status_lost", _exit_text(code)),
    )
    for failed, status, cause in checks:
        if failed:
            return status, cause
    return "ok", None


def _checked(row: Probe, plan: Plan) -> Probe:
    assert row["status"] in STATUSES
    assert (row["cause"] is None) == (row["status"] == "ok")
    launched = row["status"] not in ("launch_failed", "timeout")
    assert launched == (row["returncode"] is not None) == (row["stderr_clean"] is not None)
    reported = row["tty"] is not None
    assert reported == (row["stdin_seen"] is not None) == (row["stdin_intact"] is not None)
    assert reported or row["status"] in UNREPORTED
    if row["status"] == "ok":
        assert row["tty"] == [] and row["stdin_intact"] is True
        assert row["stdin_seen"] == len(plan.payload) and row["returncode"] == plan.exit_code
    return row


def probe_seat(seat: Seat, plan: Plan, ops: Ops) -> Probe:
    token = ops.token()
    assert TOKEN_RE.fullmatch(token), token
    marks = (OUT_PREFIX + token, ERR_PREFIX + token)
    child = (plan.python, *CHILD_FLAGS, CHILD_SOURCE, *marks, str(plan.exit_code), str(len(plan.payload)))
    assert len(child) == CHILD_ARGS
    row: Probe = {
        "seat": seat.name, "launcher": list(seat.launcher), "status": "launch_failed",
        "cause": None, "returncode": None, "tty": None, "stdin_seen": None,
        "stdin_intact": None, "stderr_clean": None,
    }
    try:
        done = ops.run([*seat.launcher, *child], plan.payload, plan.timeout)
    except subprocess.TimeoutExpired:
        row["status"], row["cause"] = "timeout", "no_exit_before_deadline"
        return _checked(row, plan)
    except OSError as exc:
        row["cause"] = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return _checked(row, plan)
    seen = _parse_report(done[1], marks[0].encode("ascii"))
    row["returncode"] = done[0]
    row["stderr_clean"] = done[2] == marks[1].encode("ascii") + b"\n"
    if seen is not None:
        row["tty"], row["stdin_seen"] = seen.tty, seen.count
        row["stdin_intact"] = (seen.count, seen.digest) == (len(plan.payload), plan.digest)
    row["status"], row["cause"] = _classify(plan, marks, done, seen)
    return _checked(row, plan)


def _via_seats(vias: Sequence[str]) -> list[Seat]:
    if not 0 < len(vias) <= MAX_SEATS:
        raise ValueError(f"expected 1 to {MAX_SEATS} launchers, got {len(vias)}")
    seats: list[Seat] = []
    for raw in vias:
        try:
            launcher = tuple(shlex.split(raw))
        except ValueError as exc:
            raise ValueError(f"cannot split launcher {raw!r}: {exc}") from exc
        if not launcher:
            raise ValueError("launcher must not be empty")
        seats.append(Seat(shlex.join(launcher), launcher))
    return seats


def _compose_seats(task_dir: Path, project: str) -> list[Seat]:
    if not PROJECT_RE.fullmatch(project):
        raise ValueError("expected a Docker Compose project name")
    names = task_seats(task_dir)
    compose = (task_dir / "environment" / "docker-compose.yaml").resolve(strict=True)
    prefix = ("docker", "compose", "--project-name", project, "-f", str(compose), "exec", "-T")
    return [Seat(name, (*prefix, name)) for name in names]


def _select_seats(task_dir: Path | None, project: str | None, vias: Sequence[str]) -> list[Seat]:
    if task_dir is None and project is None:
        return _via_seats(vias) if vias else [LOCAL_SEAT]
    if task_dir is None or project is None or vias:
        raise ValueError("--task-dir and --project go together and exclude --via")
    return _compose_seats(task_dir, project)


def build_report(
    seats: Sequence[Seat], python: str, exit_code: int = DEFAULT_EXIT_CODE,
    stdin_bytes: int = DEFAULT_STDIN_BYTES, timeout: float = DEFAULT_TIMEOUT, ops: Ops = REAL_OPS,
) -> dict[str, Any]:
    if not 0 < len(seats) <= MAX_SEATS:
        raise ValueError(f"expected 1 to {MAX_SEATS} seats, got {len(seats)}")
    if len({seat.launcher for seat in seats}) != len(seats):
        raise ValueError("duplicate seat launcher")
    if not python:
        raise ValueError("child interpreter must not be empty")
    if not MIN_EXIT_CODE <= exit_code <= MAX_EXIT_CODE:
        raise ValueError(f"exit code must be in {MIN_EXIT_CODE}..{MAX_EXIT_CODE}, got {exit_code}")
    if not MIN_STDIN_BYTES <= stdin_bytes <= MAX_STDIN_BYTES:
        raise ValueError(f"stdin size must be in {MIN_STDIN_BYTES}..{MAX_STDIN_BYTES}, got {stdin_bytes}")
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    payload = _payload(stdin_bytes)
    plan = Plan(python, exit_code, payload, hashlib.sha256(payload).hexdigest(), timeout)
    rows = [probe_seat(seat, plan, ops) for seat in seats]
    findings = sum(row["status"] != "ok" for row in rows)
    assert 0 <= findings <= len(rows) == len(seats)
    return {
        "schema": SCHEMA, "python": python, "exit_code": exit_code, "stdin_bytes": stdin_bytes,
        "stdin_sha256": plan.digest, "timeout": timeout, "seats": rows,
        "finding_count": findings, "ok": findings == 0,
    }


def _show(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, list):
        return ",".join(value) or "none"
    return str(value)


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Seat stdio probe: seats={len(report['seats'])} findings={report['finding_count']} "
        f"exit_code={report['exit_code']} stdin_bytes={report['stdin_bytes']} {verdict}"
    ]
    for row in report["seats"]:
        lines.append(
            f"{ascii(row['seat'])}: {row['status']} cause={_show(row['cause'])} "
            f"returncode={_show(row['returncode'])} tty={_show(row['tty'])} "
            f"stdin_seen={_show(row['stdin_seen'])} stdin_intact={_show(row['stdin_intact'])} "
            f"stderr_clean={_show(row['stderr_clean'])}"
        )
    return "\n".join(lines)


def _execute(args: argparse.Namespace, ops: Ops) -> int:
    seats = _select_seats(args.task_dir, args.project, args.vias or ())
    python = args.python
    if python is None:
        python = sys.executable if seats == [LOCAL_SEAT] else SEAT_PYTHON
    report = build_report(seats, python, args.exit_code, args.stdin_bytes, args.timeout, ops)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


class _FakeWorld:
    def __init__(self, faults: Mapping[tuple[str, ...], str], seed: int) -> None:
        assert all(fault in DST_EXPECTED for fault in faults.values())
        self.faults = dict(faults)
        self.rng = random.Random(seed)
        self.tokens: list[str] = []
        self.launches = 0
        self.ops = Ops(self.run, self.token)

    def token(self) -> str:
        value = f"{self.rng.getrandbits(64):016x}"
        self.tokens.append(value)
        return value

    def run(self, argv: Sequence[str], payload: bytes, timeout: float) -> tuple[int, bytes, bytes]:
        assert len(argv) > CHILD_ARGS and 0 < timeout <= MAX_TIMEOUT
        self.launches += 1
        fault = self.faults[tuple(argv[:-CHILD_ARGS])]
        python, *flags, out, err, code, limit = argv[-CHILD_ARGS:]
        assert python == SEAT_PYTHON and flags == [*CHILD_FLAGS, CHILD_SOURCE]
        assert (out, err) == (OUT_PREFIX + self.tokens[-1], ERR_PREFIX + self.tokens[-1])
        assert int(limit) == len(payload) and payload == _payload(len(payload))
        if fault in DST_LAUNCH_ERRNO:
            number = DST_LAUNCH_ERRNO[fault]
            raise OSError(number, os.strerror(number), argv[0])
        if fault == "timeout":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        return self._respond(fault, (out, err), int(code), payload)

    def _respond(self, fault: str, marks: tuple[str, str], code: int, payload: bytes) -> tuple[int, bytes, bytes]:
        data = DST_STDIN[fault](payload) if fault in DST_STDIN else payload
        data = data[: len(payload) + 1]
        digest = hashlib.sha256(data).hexdigest()
        line = _report_line(marks[0], DST_TTY.get(fault, "000"), len(data), digest)
        mark = marks[1].encode("ascii")
        streams = {
            "tty_all": (line + b"\r\n" + mark + b"\r\n", b""),
            "merged": (line + b"\n" + mark + b"\n", b""),
            "swapped": (b"", line + b"\n" + mark + b"\n"),
            "stderr_dropped": (line + b"\n", b""),
            "stdout_crlf": (line + b"\r\n", mark + b"\n"),
            "stdout_banner": (b"Last login: never\n" + line + b"\n", mark + b"\n"),
            "stderr_noise": (line + b"\n", b"warning: seat\n" + mark + b"\n"),
            "silent": (b"", b"sh: python3: not found\n"),
        }
        stdout, stderr = streams.get(fault, (line + b"\n", mark + b"\n"))
        return DST_EXIT.get(fault, code), stdout, stderr


def _dst_check(report: Mapping[str, Any], world: _FakeWorld) -> None:
    rows = report["seats"]
    assert [tuple(row["launcher"]) for row in rows] == list(world.faults)
    for row in rows:
        fault = world.faults[tuple(row["launcher"])]
        assert (row["status"], row["cause"]) == DST_EXPECTED[fault], (fault, row)
        assert row["stderr_clean"] is not True or fault != "stderr_noise"
        assert row["stderr_clean"] is True or fault != "none"
        if fault in DST_TTY:
            flags = zip(STREAMS, DST_TTY[fault], strict=True)
            assert row["tty"] == [name for name, flag in flags if flag == "1"]
    assert world.launches == len(rows) == len(set(world.tokens))
    failed = sum(DST_EXPECTED[fault][0] != "ok" for fault in world.faults.values())
    assert report["finding_count"] == failed and report["ok"] == (failed == 0)


def _dst_seed(seed: int) -> set[str]:
    rng = random.Random(seed)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        faults: dict[tuple[str, ...], str] = {
            ("seat-exec", f"seat-{index}"): rng.choice(DST_FAULTS) for index in range(rng.randint(1, 3))
        }
        seats = [Seat(launcher[1], launcher) for launcher in faults]
        size = rng.choice((MIN_STDIN_BYTES, 1000, DEFAULT_STDIN_BYTES))
        code = rng.randint(MIN_EXIT_CODE, MAX_EXIT_CODE)
        renders = []
        for _ in range(2):
            world = _FakeWorld(faults, seed * 1_000 + step)
            report = build_report(seats, SEAT_PYTHON, code, size, 1.0, world.ops)
            _dst_check(report, world)
            renders.append(canon(report))
        assert renders[0] == renders[1]
        seen.update(faults.values())
    return seen


def _dst_real() -> None:
    seats = [LOCAL_SEAT, *_via_seats([case[0] for case in DST_REAL])]
    report = build_report(seats, sys.executable)
    rows = report["seats"]
    assert rows[0] == {
        "seat": "local", "launcher": [], "status": "ok", "cause": None,
        "returncode": DEFAULT_EXIT_CODE, "tty": [], "stdin_seen": DEFAULT_STDIN_BYTES,
        "stdin_intact": True, "stderr_clean": True,
    }, rows[0]
    for row, case in zip(rows[1:], DST_REAL, strict=True):
        assert (row["status"], row["cause"]) == case[1:], row
    assert report["finding_count"] == len(DST_REAL) and not report["ok"]
    hung = _via_seats(["sh -c 'exec sleep 5' sh"])
    row = build_report(hung, sys.executable, timeout=0.05)["seats"][0]
    assert (row["status"], row["cause"]) == DST_EXPECTED["timeout"], row


def _dst_pty() -> None:
    try:
        master, slave = os.openpty()
    except OSError:
        return

    def run(argv: Sequence[str], payload: bytes, timeout: float) -> tuple[int, bytes, bytes]:
        done = subprocess.run(list(argv), input=payload, stdout=slave, stderr=slave, timeout=timeout, check=False, start_new_session=True)
        chunks: list[bytes] = []
        for _ in range(8):
            if not select.select([master], [], [], 0)[0]:
                break
            chunks.append(os.read(master, MAX_OUTPUT))
        return done.returncode, b"".join(chunks)[: MAX_OUTPUT + 1], b""

    try:
        report = build_report([LOCAL_SEAT], sys.executable, ops=REAL_OPS._replace(run=run))
    finally:
        os.close(slave)
        os.close(master)
    row = report["seats"][0]
    assert (row["status"], row["cause"]) == ("tty_attached", "stdout+stderr"), row
    assert row["tty"] == ["stdout", "stderr"] and row["stdin_intact"] is True
    assert row["returncode"] == DEFAULT_EXIT_CODE and row["stderr_clean"] is False


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(task: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--via", "--exit-code", "--strict", "--json", "--out"))
    compose = ("--task-dir", str(task), "--project")
    invalid = (
        ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "61"), ("--timeout", "x"),
        ("--exit-code", "0"), ("--exit-code", "2"), ("--exit-code", "124"), ("--exit-code", "x"),
        ("--stdin-bytes", "255"), ("--stdin-bytes", str(MAX_STDIN_BYTES + 1)),
        ("--python", ""), ("--via", ""), ("--via", "sh -c 'open"), ("--via", "sh", "--via", "sh"),
        tuple(part for index in range(MAX_SEATS + 1) for part in ("--via", f"exec-{index}")),
        compose[:2], ("--project", "proj"), (*compose, "proj", "--via", "sh"),
        (*compose, "Not A Project"), ("--task-dir", str(task / "missing"), "--project", "proj"),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.task_dir is None and args.project is None and args.vias is None
    assert args.python is None and args.out is None and not args.strict and not args.json
    assert (args.exit_code, args.stdin_bytes) == (DEFAULT_EXIT_CODE, DEFAULT_STDIN_BYTES)
    assert args.timeout == DEFAULT_TIMEOUT


def _dst_cli(root: Path, task: Path) -> None:
    code, output, errors = _capture(lambda: main(("--json",)))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert report["ok"] and report["python"] == sys.executable
    target = root / "nested" / "probe.json"
    sized = ("--exit-code", "77", "--stdin-bytes", "70000", "--strict", "--json")
    code, output, errors = _capture(lambda: main((*sized, "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    row = json.loads(written)["seats"][0]
    assert written == canon(json.loads(written)) + "\n"
    assert row["status"] == "ok" and row["returncode"] == 77 and row["stdin_seen"] == 70000
    lossy = ("--via", DST_LOSE_EXIT, "--python", sys.executable)
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        code, output, errors = _capture(lambda flags=flags: main((*lossy, *flags)))
        assert code == expected and errors == "", (flags, code, errors)
        assert "exit_status_lost" in output and "exit:0" in output
        assert output.startswith("Seat stdio probe") != ("--json" in flags)
    seats = _compose_seats(task, "proj")
    assert [seat.name for seat in seats] == ["alpha", "beta"]
    assert all(seat.launcher[-3:] == ("exec", "-T", seat.name) for seat in seats)
    args = build_parser().parse_args(("--task-dir", str(task), "--project", "proj", "--strict"))
    world = _FakeWorld({seats[0].launcher: "none", seats[1].launcher: "tty_all"}, 99)
    code, output, errors = _capture(lambda: _execute(args, world.ops))
    assert code == 1 and errors == "" and world.launches == 2
    assert "'alpha': ok cause=- " in output and "tty=none" in output
    assert "'beta': tty_attached cause=stdin+stdout+stderr " in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    for seed in DST_SEEDS:
        seen.update(_dst_seed(seed))
    assert seen == set(DST_FAULTS), sorted(set(DST_FAULTS) - seen)
    _dst_real()
    _dst_pty()
    with tempfile.TemporaryDirectory(prefix="rs-seat-stdio-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        task = scratch / "task"
        (task / "environment").mkdir(parents=True)
        (task / "task.toml").write_text("[agents.alpha]\n[agents.beta]\n", encoding="utf-8")
        (task / "environment" / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
        _dst_usage(task)
        _dst_cli(scratch, task)


if __name__ == "__main__":
    raise SystemExit(main())

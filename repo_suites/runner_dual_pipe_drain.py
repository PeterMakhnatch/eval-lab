from __future__ import annotations

import argparse
import array
import errno
import fcntl
import json
import math
import os
import random
import re
import select
import subprocess
import sys
import termios
import time
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA, STDOUT, STDERR = 1, "STDOUT", "STDERR"
DEFAULT_MARKER, DEFAULT_TIMEOUT, MAX_TIMEOUT = "RS-DRAIN-DONE", 1.0, 2.0
MAX_FILL, MAX_POLLS, POLL_SLICE = 1 << 16, 128, 0.02
STALL_HITS, MAX_CHUNKS, MAX_CAPTURE = 3, 32, MAX_FILL + 256
MARKER_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
ORDERS = ("stderr-first", "stdout-first")
STRATEGIES = ("sequential", "concurrent")
STRATEGY_CHOICES = (*STRATEGIES, "both")
FAULTS = ("none", "omit-stdout", "omit-stderr", "swap", "exit-3", "silent")
STATUSES = ("ok", "deadlock", "marker_missing", "streams_crossed", "timeout", "launch_failed", "exit_lost", "truncated")
_PAGE = os.sysconf("SC_PAGE_SIZE")
assert isinstance(_PAGE, int) and _PAGE >= 4096 and _PAGE % 4096 == 0
PAGE = _PAGE
MIN_PIPE, MAX_PIPE, DEFAULT_PIPE = PAGE, PAGE if PAGE > MAX_FILL else MAX_FILL, PAGE
assert MAX_POLLS * POLL_SLICE >= MAX_TIMEOUT and MAX_CHUNKS * 4096 >= MAX_CAPTURE
_SET_PIPE, _GET_PIPE, _FIONREAD = (getattr(fcntl, "F_SETPIPE_SZ", None), getattr(fcntl, "F_GETPIPE_SZ", None), getattr(termios, "FIONREAD", None))
assert isinstance(_SET_PIPE, int) and isinstance(_GET_PIPE, int) and isinstance(_FIONREAD, int)
CHILD_SOURCE = "import os, sys\norder, fill, out_mark, err_mark, fault = sys.argv[1:6]\npad = b\"E\" * int(fill)\nout = (out_mark + \"\\n\").encode(\"ascii\")\nerr = b\"\\n\" + (err_mark + \"\\n\").encode(\"ascii\")\ndef write_all(fd, data):\n    view = memoryview(data)\n    while view:\n        count = os.write(fd, view)\n        if count <= 0:\n            os._exit(3)\n        view = view[count:]\nif fault == \"silent\":\n    os._exit(0)\nif fault == \"swap\":\n    write_all(1, (err_mark + \"\\n\").encode(\"ascii\"))\n    os.close(1)\n    write_all(2, out)\n    os.close(2)\n    os._exit(0)\ndef emit_out():\n    if fault != \"omit-stdout\":\n        write_all(1, out)\n    os.close(1)\ndef emit_err():\n    if fault != \"omit-stderr\":\n        write_all(2, pad + err)\n    os.close(2)\nif order == \"stderr-first\":\n    emit_err()\n    emit_out()\nelse:\n    emit_out()\n    emit_err()\nos._exit(3 if fault == \"exit-3\" else 0)\n"
assert compile(CHILD_SOURCE, "<child>", "exec") and "os.write(" in CHILD_SOURCE


Capture = NamedTuple("Capture", [("stdout", bytes), ("stderr", bytes), ("stdout_eof", bool), ("stderr_eof", bool), ("alive", bool), ("stalled", bool), ("stderr_pending", int), ("truncated", bool), ("timed_out", bool), ("returncode", int | None)])  # noqa: UP014


def _span_int(raw: str, low: int, high: int, label: str) -> int:
    if not raw.isascii() or not raw.isdecimal():
        raise argparse.ArgumentTypeError(f"{label} must be an integer in {low}..{high}")
    value = int(raw)
    if not low <= value <= high:
        raise argparse.ArgumentTypeError(f"{label} must be an integer in {low}..{high}")
    return value


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 2]") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 2]")
    return value


def _pipe_size(raw: str) -> int:
    value = _span_int(raw, MIN_PIPE, MAX_PIPE, "pipe size")
    if value % PAGE != 0:
        raise argparse.ArgumentTypeError(f"pipe size must be a multiple of {PAGE}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.runner_dual_pipe_drain",
        description="Detect a runner deadlock. The child fills stderr before it closes stdout and writes a completion marker on each stream. A sequential stdout-then-stderr drain stalls when the stderr pipe fills. A concurrent drain recovers both markers.",
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--strategy", choices=STRATEGY_CHOICES, default="both")
    parser.add_argument("--order", choices=ORDERS, default="stderr-first")
    parser.add_argument("--fault", choices=FAULTS, default="none")
    parser.add_argument("--fill", type=lambda raw: _span_int(raw, 0, MAX_FILL, "fill"))
    parser.add_argument("--pipe-size", type=_pipe_size, default=DEFAULT_PIPE)
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT)
    parser.add_argument("--marker", type=lambda raw: raw if MARKER_RE.fullmatch(raw) else (_ for _ in ()).throw(argparse.ArgumentTypeError("marker must be 1..64 of [A-Za-z0-9._-]")), default=DEFAULT_MARKER)
    parser.add_argument("--python", help="child interpreter; default: this interpreter")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any arm is not ok")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def marker_line(stream: str, marker: str) -> bytes:
    assert stream in (STDOUT, STDERR) and MARKER_RE.fullmatch(marker)
    return f"{stream} {marker}".encode("ascii")


def stderr_extra(marker: str) -> int:
    return 2 + len(marker_line(STDERR, marker))


def will_stall(order: str, fill: int, pipe_size: int, marker: str) -> bool:
    assert order in ORDERS and 0 <= fill <= MAX_FILL
    return order == "stderr-first" and fill + stderr_extra(marker) > pipe_size


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _close(fd: int) -> None:
    if fd >= 0:
        with suppress(OSError):
            os.close(fd)


def _resize(fd: int, size: int) -> int:
    assert isinstance(_SET_PIPE, int) and isinstance(_GET_PIPE, int)
    fcntl.fcntl(fd, _SET_PIPE, size)
    actual = fcntl.fcntl(fd, _GET_PIPE)
    if not isinstance(actual, int):
        raise OSError(errno.EINVAL, "pipe capacity is not an integer")
    return actual


def _pipes(size: int) -> tuple[int, int, int, int, int]:
    out_r, out_w = os.pipe()
    err_r = err_w = -1
    try:
        err_r, err_w = os.pipe()
        actual, other = _resize(out_r, size), _resize(err_r, size)
        if actual != size or other != size:
            raise OSError(errno.EINVAL, f"pipe capacity {actual}/{other} != {size}")
        return out_r, out_w, err_r, err_w, actual
    except OSError:
        for fd in (out_r, out_w, err_r, err_w):
            _close(fd)
        raise


def _pending(fd: int) -> int:
    assert isinstance(_FIONREAD, int)
    holder = array.array("i", [0])
    fcntl.ioctl(fd, _FIONREAD, holder)
    pending = holder[0]
    assert 0 <= pending <= MAX_PIPE
    return pending


def _take(fd: int, buf: bytearray, limit: int) -> tuple[bool, bool]:
    room = limit - len(buf)
    if room <= 0:
        return True, _pending(fd) > 0
    for _ in range(4):
        try:
            chunk = os.read(fd, min(4096, room))
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            if exc.errno == errno.EAGAIN:
                return True, False
            raise
        assert len(chunk) <= room
        if chunk == b"":
            return False, False
        buf.extend(chunk)
        return (True, _pending(fd) > 0) if len(buf) >= limit else (True, False)
    raise OSError(errno.EINTR, "read interrupted")


def _consume(fd: int, buf: bytearray, limit: int) -> tuple[bool, bool]:
    truncated = False
    still = True
    for _ in range(MAX_CHUNKS):
        before = len(buf)
        still, hit = _take(fd, buf, limit)
        truncated = truncated or hit
        if not still or truncated or len(buf) == before:
            return still, truncated
    return True, True


def _wait(fds: Sequence[int], timeout: float) -> list[int]:
    assert fds and 0 <= timeout <= MAX_TIMEOUT
    ready, _, _ = select.select(list(fds), [], [], timeout)
    return [int(fd) for fd in ready]


def _reap(proc: subprocess.Popen[bytes]) -> int | None:
    if proc.poll() is None:
        with suppress(ProcessLookupError):
            proc.kill()
    try:
        return proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        return None


def _marked(data: bytes, marker: bytes) -> bool:
    assert marker
    return marker in data.split(b"\n")


def classify(capture: Capture, out_mark: bytes, err_mark: bytes) -> tuple[str, str | None]:
    if capture.truncated:
        return "truncated", "capture_limit"
    stalled = capture.stalled and capture.alive and not capture.stdout_eof and capture.stderr_pending > 0
    if stalled:
        return "deadlock", "stdout_stalled_stderr_full"
    if capture.timed_out and not (capture.stdout_eof and capture.stderr_eof):
        return "timeout", "deadline"
    out_hit, err_hit = _marked(capture.stdout, out_mark), _marked(capture.stderr, err_mark)
    swapped = _marked(capture.stderr, out_mark) and _marked(capture.stdout, err_mark)
    if swapped and not (out_hit and err_hit):
        return "streams_crossed", "markers_swapped"
    if not out_hit or not err_hit:
        if not out_hit and not err_hit:
            return "marker_missing", "both_markers_missing"
        missing = STDOUT.lower() if not out_hit else STDERR.lower()
        return "marker_missing", f"{missing}_marker_missing"
    code = capture.returncode
    if code == 0:
        return "ok", None
    if code is None:
        return "timeout", "no_exit"
    cause = f"signal:{-code}" if code < 0 else f"exit:{code}"
    return "exit_lost", cause


def _checked(arm: dict[str, Any]) -> dict[str, Any]:
    assert arm["strategy"] in STRATEGIES and arm["status"] in STATUSES
    assert arm["deadlock"] is (arm["status"] == "deadlock")
    assert (arm["cause"] is None) is (arm["status"] == "ok")
    assert arm["stdout_bytes"] >= 0 and arm["stderr_bytes"] >= 0 and arm["stderr_pending"] >= 0
    if arm["status"] == "ok":
        assert arm["stdout_marker"] and arm["stderr_marker"] and arm["returncode"] == 0
    if arm["status"] == "deadlock":
        assert arm["stderr_pending"] > 0 and not arm["stdout_marker"]
    return arm


def _arm(strategy: str, capture: Capture, out_mark: bytes, err_mark: bytes) -> dict[str, Any]:
    status, cause = classify(capture, out_mark, err_mark)
    return _checked({
        "strategy": strategy, "status": status, "cause": cause, "deadlock": status == "deadlock",
        "stdout_marker": _marked(capture.stdout, out_mark), "stderr_marker": _marked(capture.stderr, err_mark),
        "stdout_bytes": len(capture.stdout), "stderr_bytes": len(capture.stderr),
        "stderr_pending": capture.stderr_pending, "returncode": capture.returncode,
    })


def _child_argv(python: str, order: str, fill: int, marker: str, fault: str) -> tuple[str, ...]:
    assert python and order in ORDERS and fault in FAULTS and 0 <= fill <= MAX_FILL
    out_mark = marker_line(STDOUT, marker).decode("ascii")
    err_mark = marker_line(STDERR, marker).decode("ascii")
    argv = (python, "-I", "-S", "-c", CHILD_SOURCE, order, str(fill), out_mark, err_mark, fault)
    assert len(argv) == 10
    return argv


def _spawn(argv: Sequence[str], out_w: int, err_w: int) -> subprocess.Popen[bytes]:
    assert argv
    return subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=out_w, stderr=err_w,
        close_fds=True, start_new_session=True,
    )


def _finish(
    proc: subprocess.Popen[bytes], stdout: bytearray, stderr: bytearray, out_open: bool,
    err_open: bool, stalled: bool, pending: int, truncated: bool, timed_out: bool,
) -> Capture:
    alive = proc.poll() is None
    return Capture(
        bytes(stdout), bytes(stderr), not out_open, not err_open, alive, stalled,
        pending, truncated, timed_out, _reap(proc),
    )


def _drain_sequential(
    out_r: int, err_r: int, proc: subprocess.Popen[bytes], timeout: float, limit: int, pipe_size: int,
) -> Capture:
    stdout, stderr = bytearray(), bytearray()
    out_open = err_open = True
    truncated, hits, pending = False, 0, 0
    deadline, reading_out, saw_stall = time.monotonic() + timeout, True, False
    for _ in range(MAX_POLLS):
        if time.monotonic() >= deadline:
            break
        reading_out, out_open, err_open, truncated, hits, pending, stalled = _seq_step(
            out_r, err_r, proc, stdout, stderr, limit, pipe_size, deadline,
            reading_out, out_open, err_open, truncated, hits,
        )
        saw_stall = saw_stall or stalled
        if saw_stall or truncated or (not reading_out and not err_open):
            break
    if not saw_stall and proc.poll() is not None:
        if reading_out:
            out_open, hit = _consume(out_r, stdout, limit)
            truncated = truncated or hit
        if err_open and not truncated:
            err_open, hit = _consume(err_r, stderr, limit)
            truncated = truncated or hit
    if not saw_stall:
        pending = _pending(err_r) if err_open else 0
    timed_out = not saw_stall and not truncated and (out_open or err_open) and time.monotonic() >= deadline
    return _finish(proc, stdout, stderr, out_open, err_open, saw_stall, pending, truncated, timed_out)


def _seq_step(
    out_r: int, err_r: int, proc: subprocess.Popen[bytes], stdout: bytearray, stderr: bytearray,
    limit: int, pipe_size: int, deadline: float, reading_out: bool, out_open: bool, err_open: bool,
    truncated: bool, hits: int,
) -> tuple[bool, bool, bool, bool, int, int, bool]:
    if reading_out:
        out_open, hit = _consume(out_r, stdout, limit)
        truncated = truncated or hit
        if truncated or not out_open:
            return False, out_open, err_open, truncated, 0, _pending(err_r), False
        if _pending(out_r) > 0:
            return True, out_open, err_open, truncated, 0, _pending(err_r), False
        left = min(POLL_SLICE, max(0.0, deadline - time.monotonic()))
        if _wait([out_r], left):
            return True, out_open, err_open, truncated, 0, _pending(err_r), False
        pending = _pending(err_r)
        blocked = pending >= pipe_size and _pending(out_r) == 0 and proc.poll() is None
        hits = hits + 1 if blocked else 0
        stalled = hits >= STALL_HITS
        if proc.poll() is not None:
            out_open, hit = _consume(out_r, stdout, limit)
            truncated = truncated or hit
            return False, out_open, err_open, truncated, hits, pending, False
        return not stalled, out_open, err_open, truncated, hits, pending, stalled
    err_open, hit = _consume(err_r, stderr, limit)
    truncated = truncated or hit
    done = not err_open or truncated
    if not done and proc.poll() is not None and _pending(err_r) == 0:
        err_open, hit = _consume(err_r, stderr, limit)
        truncated = truncated or hit
        done = True
    if not done:
        left = min(POLL_SLICE, max(0.0, deadline - time.monotonic()))
        if not _wait([err_r], left) and proc.poll() is not None:
            done = True
    return False, out_open, err_open, truncated, hits, _pending(err_r), False


def _drain_concurrent(
    out_r: int, err_r: int, proc: subprocess.Popen[bytes], timeout: float, limit: int, pipe_size: int,
) -> Capture:
    del pipe_size
    stdout, stderr = bytearray(), bytearray()
    bufs = {out_r: stdout, err_r: stderr}
    closed: set[int] = set()
    truncated, deadline = False, time.monotonic() + timeout
    for _ in range(MAX_POLLS):
        if len(closed) == 2 or truncated or time.monotonic() >= deadline:
            break
        watch = [fd for fd in (out_r, err_r) if fd not in closed]
        ready = _wait(watch, min(POLL_SLICE, max(0.0, deadline - time.monotonic())))
        if not ready and proc.poll() is None:
            continue
        for fd in ready or watch:
            if fd in closed or (fd not in ready and proc.poll() is None and _pending(fd) == 0):
                continue
            still, hit = _consume(fd, bufs[fd], limit)
            truncated = truncated or hit
            if not still:
                closed.add(fd)
    if proc.poll() is not None and not truncated:
        for fd in (out_r, err_r):
            if fd in closed:
                continue
            still, hit = _consume(fd, bufs[fd], limit)
            truncated = truncated or hit
            if not still:
                closed.add(fd)
    out_open, err_open = out_r not in closed, err_r not in closed
    pending = _pending(err_r) if err_open else 0
    timed_out = not truncated and (out_open or err_open) and time.monotonic() >= deadline
    return _finish(proc, stdout, stderr, out_open, err_open, False, pending, truncated, timed_out)


def _probe_live(
    python: str, order: str, fill: int, pipe_size: int, timeout: float, marker: str,
    fault: str, strategy: str, limit: int = MAX_CAPTURE,
) -> dict[str, Any]:
    assert strategy in STRATEGIES and 1 <= limit <= MAX_CAPTURE
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    out_r, out_w, err_r, err_w, actual = _pipes(pipe_size)
    proc: subprocess.Popen[bytes] | None = None
    try:
        assert actual == pipe_size
        try:
            proc = _spawn(_child_argv(python, order, fill, marker, fault), out_w, err_w)
        except OSError as exc:
            cause = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
            return _checked({"strategy": strategy, "status": "launch_failed", "cause": cause, "deadlock": False, "stdout_marker": False, "stderr_marker": False, "stdout_bytes": 0, "stderr_bytes": 0, "stderr_pending": 0, "returncode": None})
        _close(out_w)
        _close(err_w)
        out_w = err_w = -1
        os.set_blocking(out_r, False)
        os.set_blocking(err_r, False)
        drain = _drain_sequential if strategy == "sequential" else _drain_concurrent
        capture = drain(out_r, err_r, proc, timeout, limit, pipe_size)
        return _arm(strategy, capture, marker_line(STDOUT, marker), marker_line(STDERR, marker))
    finally:
        if proc is not None:
            _reap(proc)
        for fd in (out_r, out_w, err_r, err_w):
            _close(fd)


def build_report(
    python: str, order: str, fill: int, pipe_size: int, timeout: float, marker: str,
    fault: str, strategies: Sequence[str],
) -> dict[str, Any]:
    _require(bool(python), "child interpreter must not be empty")
    _require(order in ORDERS, f"unknown order: {order}")
    _require(fault in FAULTS, f"unknown fault: {fault}")
    _require(MARKER_RE.fullmatch(marker) is not None, "invalid marker")
    _require(0 <= fill <= MAX_FILL, f"fill must be in 0..{MAX_FILL}")
    _require(MIN_PIPE <= pipe_size <= MAX_PIPE and pipe_size % PAGE == 0, "invalid pipe size")
    _require(math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT, "invalid timeout")
    _require(0 < len(strategies) <= len(STRATEGIES) and len(set(strategies)) == len(strategies), "bad strategies")
    arms = [_probe_live(python, order, fill, pipe_size, timeout, marker, fault, name) for name in strategies]
    findings = sum(arm["status"] != "ok" for arm in arms)
    detected = any(arm["deadlock"] for arm in arms)
    report: dict[str, Any] = {
        "schema": SCHEMA, "python": python, "order": order, "fill": fill, "pipe_size": pipe_size,
        "timeout": timeout, "marker": marker, "fault": fault,
        "stalls": will_stall(order, fill, pipe_size, marker), "arms": arms,
        "detected": detected, "finding_count": findings, "ok": findings == 0,
    }
    assert report["ok"] is (findings == 0) and report["detected"] is detected and len(arms) == len(strategies)
    return report


def format_text(report: dict[str, Any]) -> str:
    head = (
        f"Runner dual-pipe drain: order={report['order']} fault={report['fault']} fill={report['fill']} "
        f"pipe={report['pipe_size']} timeout={report['timeout']} marker={report['marker']} "
        f"stalls={int(report['stalls'])} detected={int(report['detected'])} "
        f"findings={report['finding_count']} {'PASS' if report['ok'] else 'FAIL'}"
    )
    rows = [
        f"{arm['strategy']}: {arm['status']} cause={arm['cause'] or '-'} "
        f"stdout_marker={int(arm['stdout_marker'])} stderr_marker={int(arm['stderr_marker'])} "
        f"bytes={arm['stdout_bytes']}/{arm['stderr_bytes']} pending={arm['stderr_pending']} "
        f"returncode={'-' if arm['returncode'] is None else arm['returncode']}"
        for arm in report["arms"]
    ]
    return "\n".join((head, *rows))


def _execute(args: argparse.Namespace) -> int:
    python = sys.executable if args.python is None else args.python
    fill = args.pipe_size if args.fill is None else args.fill
    names = STRATEGIES if args.strategy == "both" else (args.strategy,)
    report = build_report(
        python, args.order, fill, args.pipe_size, args.timeout, args.marker, args.fault, names,
    )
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
        return _execute(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _case(
    status: str, cause: str | None, stdout: bytes, stderr: bytes, out_eof: bool, err_eof: bool,
    alive: bool, stalled: bool, pending: int, truncated: bool, timed_out: bool, code: int | None,
) -> None:
    capture = Capture(stdout, stderr, out_eof, err_eof, alive, stalled, pending, truncated, timed_out, code)
    marks = (marker_line(STDOUT, DEFAULT_MARKER), marker_line(STDERR, DEFAULT_MARKER))
    assert classify(capture, *marks) == (status, cause)
    if not truncated:
        arm = _arm("sequential", capture, *marks)
        assert arm["status"] == status and arm["cause"] == cause


def _dst_classify() -> None:
    out, err = marker_line(STDOUT, DEFAULT_MARKER), marker_line(STDERR, DEFAULT_MARKER)
    pad = b"E" * 4 + b"\n" + err + b"\n"
    cases = (
        ("ok", None, out + b"\n", pad, True, True, False, False, 0, False, False, 0),
        ("deadlock", "stdout_stalled_stderr_full", b"", b"", False, False, True, True, PAGE, False, True, None),
        ("timeout", "deadline", b"", b"", False, False, True, False, 0, False, True, None),
        ("timeout", "no_exit", out + b"\n", pad, True, True, False, False, 0, False, False, None),
        ("marker_missing", "both_markers_missing", b"", b"", True, True, False, False, 0, False, False, 0),
        ("marker_missing", "stdout_marker_missing", b"\n", pad, True, True, False, False, 0, False, False, 0),
        ("marker_missing", "stderr_marker_missing", out + b"\n", b"\n", True, True, False, False, 0, False, False, 3),
        ("streams_crossed", "markers_swapped", err + b"\n", out + b"\n", True, True, False, False, 0, False, False, 0),
        ("exit_lost", "exit:3", out + b"\n", pad, True, True, False, False, 0, False, False, 3),
        ("exit_lost", "signal:9", out + b"\n", pad, True, True, False, False, 0, False, False, -9),
        ("truncated", "capture_limit", out + b"\n", pad, False, False, True, True, PAGE, True, True, None),
    )
    for seed in (1, 7, 42):
        order = list(range(len(cases)))
        random.Random(seed).shuffle(order)
        for index in order:
            _case(*cases[index])


def _live(order: str, fill: int, strategy: str, fault: str = "none") -> dict[str, Any]:
    report = build_report(sys.executable, order, fill, DEFAULT_PIPE, DEFAULT_TIMEOUT, DEFAULT_MARKER, fault, (strategy,))
    assert len(report["arms"]) == 1 and report["stalls"] is will_stall(order, fill, DEFAULT_PIPE, DEFAULT_MARKER)
    return report["arms"][0]


def _dst_live(root: Path) -> None:
    extra = stderr_extra(DEFAULT_MARKER)
    clear, stall = DEFAULT_PIPE - extra, DEFAULT_PIPE - extra + 1
    stalled, cleared = _live("stderr-first", stall, "sequential"), _live("stderr-first", clear, "sequential")
    assert stalled["status"] == "deadlock" and stalled["stderr_pending"] >= DEFAULT_PIPE and stalled["stdout_bytes"] == 0
    assert stalled["returncode"] is not None and stalled["returncode"] < 0 and cleared["status"] == "ok"
    assert cleared["stderr_bytes"] == clear + extra and cleared["returncode"] == 0
    both = build_report(sys.executable, "stderr-first", DEFAULT_PIPE, DEFAULT_PIPE, DEFAULT_TIMEOUT, DEFAULT_MARKER, "none", STRATEGIES)
    assert [arm["status"] for arm in both["arms"]] == ["deadlock", "ok"] and both["detected"] and not both["ok"]
    assert _live("stdout-first", DEFAULT_PIPE, "sequential")["stderr_bytes"] == DEFAULT_PIPE + extra
    rows = (
        ("stderr-first", 0, "sequential", "none", "ok", None), ("stderr-first", 0, "concurrent", "omit-stdout", "marker_missing", "stdout_marker_missing"),
        ("stderr-first", DEFAULT_PIPE, "sequential", "omit-stdout", "deadlock", "stdout_stalled_stderr_full"), ("stderr-first", DEFAULT_PIPE, "sequential", "omit-stderr", "marker_missing", "stderr_marker_missing"),
        ("stdout-first", 0, "concurrent", "swap", "streams_crossed", "markers_swapped"), ("stdout-first", 0, "concurrent", "exit-3", "exit_lost", "exit:3"),
        ("stderr-first", 0, "concurrent", "silent", "marker_missing", "both_markers_missing"),
    )
    for spec in rows:
        arm = _live(*spec[:4])
        assert (arm["status"], arm["cause"]) == spec[4:], spec
    absent = build_report(str(root / "no-such-python"), "stderr-first", 0, DEFAULT_PIPE, DEFAULT_TIMEOUT, DEFAULT_MARKER, "none", ("concurrent",))
    assert absent["arms"][0]["cause"] == "ENOENT"
    limited = _probe_live(sys.executable, "stdout-first", 0, DEFAULT_PIPE, DEFAULT_TIMEOUT, DEFAULT_MARKER, "none", "concurrent", 4)
    assert limited["cause"] == "capture_limit"


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--strategy"))
    invalid = (
        ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "inf"), ("--timeout", "3"), ("--timeout", "x"),
        ("--fill", "-1"), ("--fill", str(MAX_FILL + 1)), ("--fill", "x"), ("--pipe-size", "0"), ("--pipe-size", str(PAGE - 1)),
        ("--pipe-size", str(PAGE + 1)), ("--pipe-size", str(MAX_PIPE + PAGE)), ("--strategy", "side"), ("--order", "middle"),
        ("--fault", "nope"), ("--marker", ""), ("--marker", "has space"), ("--marker", "a/b"), ("--marker", "x" * 65), ("--python", ""), ("extra",),
    )
    for argv in invalid:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.strategy == "both" and args.fill is None and args.out is None and not args.strict and not args.json
    code, output, errors = _capture(())
    assert code == 0 and errors == "" and "sequential: deadlock" in output and "concurrent: ok" in output
    assert _capture(("--strict",))[0] == 1
    target = root / "nested" / "drain.json"
    code, output, errors = _capture(("--json", "--strategy", "concurrent", "--fill", "0", "--strict", "--out", str(target)))
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and errors == "" and written == canon(json.loads(written)) + "\n"
    body = json.loads(_capture(("--json", "--strategy", "sequential", "--order", "stdout-first"))[1])
    assert body["ok"] and not body["stalls"]
    code, output, errors = _capture(("--strict", "--fault", "silent", "--strategy", "concurrent", "--fill", "0"))
    assert code == 1 and "both_markers_missing" in output and errors == ""
    assert "ENOENT" in _capture(("--python", str(root / "missing-python"), "--strategy", "concurrent"))[1]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_classify()
    _dst_live(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())

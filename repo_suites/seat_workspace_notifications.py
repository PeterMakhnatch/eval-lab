from __future__ import annotations

import argparse
import io
import json
import os
import random
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from .rt_common import canon

_SEAT_SOURCE = r"""
import ctypes
import math
import os
import select
import stat
import struct
import sys
import time

IN_MOVED_TO = 0x00000080
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_UNMOUNT = 0x00002000
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
LOSS_MASK = IN_DELETE_SELF | IN_MOVE_SELF | IN_UNMOUNT | IN_Q_OVERFLOW | IN_IGNORED
EVENT_HEADER = struct.Struct("=iIII")


def setup_watch(workspace):
    libc = ctypes.CDLL(None, use_errno=True)
    init = libc.inotify_init1
    init.argtypes = [ctypes.c_int]
    init.restype = ctypes.c_int
    add = libc.inotify_add_watch
    add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    add.restype = ctypes.c_int
    path = os.fsencode(workspace)
    fd = init(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify_init1")
    wd = add(fd, path, IN_MOVED_TO | IN_DELETE_SELF | IN_MOVE_SELF | IN_ONLYDIR)
    if wd < 0:
        error = ctypes.get_errno()
        os.close(fd)
        raise OSError(error, "inotify_add_watch")
    return fd, wd


def wait_for_go(timeout):
    poller = select.poll()
    poller.register(0, select.POLLIN)
    events = poller.poll(math.ceil(max(5.0, timeout) * 1000))
    if not events or not events[0][1] & select.POLLIN or os.read(0, 1) != b"G":
        raise OSError("invalid or missing go frame")


def drain_events(fd, wd, name_nul):
    matched = False
    for _ in range(256):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return matched
        if not data:
            raise OSError("unexpected inotify EOF")
        offset = 0
        while offset < len(data):
            if len(data) - offset < EVENT_HEADER.size:
                raise OSError("truncated inotify header")
            event_wd, mask, _, name_len = EVENT_HEADER.unpack_from(data, offset)
            offset += EVENT_HEADER.size
            end = offset + name_len
            if end > len(data) or (name_len and data[end - 1] != 0):
                raise OSError("invalid inotify name")
            if mask & LOSS_MASK:
                raise OSError("inotify watch invalidated or events lost")
            if event_wd == wd and mask == IN_MOVED_TO and data.startswith(name_nul, offset, end):
                matched = True
            offset = end
    raise OSError("inotify queue did not drain")


def fixture_visible(path, expected):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        content = bytearray()
        while len(content) <= len(expected):
            chunk = os.read(fd, len(expected) + 1 - len(content))
            if not chunk:
                return content == expected
            content.extend(chunk)
        return False
    finally:
        os.close(fd)


def observe(fd, wd, path, expected, timeout):
    deadline = time.monotonic() + timeout
    name_nul = expected + b"\x00"
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    matched = False
    while time.monotonic() < deadline:
        matched = drain_events(fd, wd, name_nul) or matched
        if matched and fixture_visible(path, expected):
            drain_events(fd, wd, name_nul)
            return True, True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        wait = min(remaining, 0.025) if matched else remaining
        for _, flags in poller.poll(math.ceil(wait * 1000)):
            if flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                raise OSError("inotify poll failure")
    matched = drain_events(fd, wd, name_nul) or matched
    visible = fixture_visible(path, expected)
    matched = drain_events(fd, wd, name_nul) or matched
    return visible, matched


def main():
    try:
        workspace, basename, timeout_arg = sys.argv[1:]
        timeout = float(timeout_arg)
        expected = basename.encode("ascii")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid timeout")
        if not expected or basename in (".", "..") or "/" in basename or "\x00" in basename:
            raise ValueError("invalid basename")
        path = os.path.join(workspace, basename)
        fd, wd = setup_watch(workspace)
    except (OSError, ValueError, AttributeError, OverflowError):
        print("SETUP_FAILED", flush=True)
        return
    try:
        print("READY", flush=True)
        wait_for_go(timeout)
        visible, matched = observe(fd, wd, path, expected, timeout)
    except (OSError, ValueError, OverflowError):
        print("OBSERVE_FAILED", flush=True)
    else:
        print(f"RESULT {int(visible)} {int(matched)}", flush=True)
    finally:
        os.close(fd)


main()
"""

MAX_FRAME = 64
REPORT_GRACE = 1.0


class Report(TypedDict):
    schema: int
    host_workspace: str
    seat_workspace: str
    launch_mode: str
    status: str
    ok: bool
    armed: bool
    renamed: bool
    visible: bool | None
    event: bool | None


class ProtocolError(Exception):
    pass


def _timeout(raw: str) -> float:
    seconds = float(raw)
    if not 0 < seconds <= 60:
        raise argparse.ArgumentTypeError("timeout must be in (0, 60] seconds")
    return seconds


def _launcher(raw: str) -> tuple[str, ...]:
    if len(raw) > 4096:
        raise argparse.ArgumentTypeError("launcher exceeds 4096 characters")
    prefix = tuple(shlex.split(raw))
    if not prefix or not prefix[0] or len(prefix) > 128:
        raise argparse.ArgumentTypeError("expected a launcher with 1 to 128 arguments")
    return prefix


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_workspace_notifications",
        description="Arm an inotify watch inside a Linux seat, then rename a host fixture into the watched workspace.",
        epilog="Example: --host-workspace ./shared --seat-workspace /workspace --via 'docker exec -i my-seat' --strict",
    )
    parser.add_argument("--host-workspace", required=True, type=Path, help="existing writable host directory")
    parser.add_argument("--seat-workspace", help="path to the same directory inside the seat (default: absolute host path)")
    parser.add_argument("--via", type=_launcher, default=(), help="trusted launcher prefix; must forward stdin/stdout without a TTY (default: local child)")
    parser.add_argument("--timeout", type=_timeout, default=2.0, help="seconds per watch setup and observation phase, in (0, 60]")
    parser.add_argument("--json", action="store_true", help="print canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the seat reads the fixture and sees its move event")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _seat_command(via: tuple[str, ...], seat_workspace: str, basename: str, timeout: float) -> list[str]:
    python = "python3" if via else sys.executable
    return [*via, python, "-I", "-S", "-c", _SEAT_SOURCE, seat_workspace, basename, str(timeout)]


def _frame(fd: int, deadline: float) -> bytes:
    data = bytearray()
    with selectors.DefaultSelector() as ready:
        ready.register(fd, selectors.EVENT_READ)
        for _ in range(MAX_FRAME):
            left = deadline - time.monotonic()
            if left <= 0 or not ready.select(left):
                raise TimeoutError
            chunk = os.read(fd, MAX_FRAME - len(data))
            if not chunk:
                if data:
                    raise ProtocolError("partial frame")
                return b""
            data.extend(chunk)
            if b"\n" in chunk:
                if data.index(b"\n") != len(data) - 1:
                    raise ProtocolError("extra data after frame")
                return bytes(data)
            if len(data) == MAX_FRAME:
                break
    raise ProtocolError("oversized frame")


def _terminal(process: subprocess.Popen[bytes], fd: int, deadline: float) -> None:
    if _frame(fd, deadline) or process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
        raise ProtocolError("unclean worker exit")


def _observe(process: subprocess.Popen[bytes], fd: int, timeout: float, report: Report) -> str:
    assert report["armed"] and report["renamed"] and process.stdin is not None
    process.stdin.write(b"G")
    process.stdin.close()
    deadline = time.monotonic() + timeout + REPORT_GRACE
    frame = _frame(fd, deadline)
    _terminal(process, fd, deadline)
    if frame == b"OBSERVE_FAILED\n":
        return "observation_failed"
    if frame not in (b"RESULT 0 0\n", b"RESULT 0 1\n", b"RESULT 1 0\n", b"RESULT 1 1\n"):
        raise ProtocolError("invalid observation")
    _, visible, event = frame.split()
    report["visible"], report["event"] = visible == b"1", event == b"1"
    if not report["visible"]:
        return "file_not_visible"
    return "ok" if report["event"] else "visible_no_event"


def _exchange(process: subprocess.Popen[bytes], source: Path, target: Path, timeout: float, report: Report) -> str:
    assert process.stdout is not None and not report["armed"] and not report["renamed"]
    fd = process.stdout.fileno()
    deadline = time.monotonic() + timeout
    try:
        frame = _frame(fd, deadline)
        if frame == b"SETUP_FAILED\n":
            _terminal(process, fd, deadline)
            return "watch_setup_failed"
        if frame != b"READY\n":
            raise ProtocolError("expected watch readiness")
        report["armed"] = True
        try:
            if os.path.lexists(target):
                return "rename_failed"
            os.rename(source, target)
        except OSError:
            return "rename_failed"
        report["renamed"] = True
        return _observe(process, fd, timeout, report)
    except (TimeoutError, subprocess.TimeoutExpired):
        return "observation_timeout" if report["armed"] else "setup_timeout"
    except (OSError, ProtocolError):
        return "protocol_failed"


def _run(command: list[str], source: Path, target: Path, timeout: float, report: Report) -> str:
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True)
    except OSError:
        return "launch_failed"
    with process:
        try:
            return _exchange(process, source, target, timeout, report)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)


def _probe(host_workspace: Path, seat_workspace: str, via: tuple[str, ...], timeout: float) -> Report:
    assert 0 < timeout <= 60 and seat_workspace
    report: Report = {
        "schema": 1, "host_workspace": str(host_workspace), "seat_workspace": seat_workspace,
        "launch_mode": "launcher" if via else "local", "status": "", "ok": False,
        "armed": False, "renamed": False, "visible": None, "event": None,
    }
    with tempfile.TemporaryDirectory(prefix=".seat-notify-", dir=host_workspace) as temporary:
        stage = Path(temporary)
        source, target = stage / "pending", host_workspace / (stage.name + ".fixture")
        command = _seat_command(via, seat_workspace, target.name, timeout)
        source.write_bytes(target.name.encode("ascii"))
        source.chmod(0o644)
        with source.open("rb") as pending:
            try:
                report["status"] = _run(command, source, target, timeout, report)
            finally:
                if report["renamed"]:
                    with suppress(FileNotFoundError):
                        if os.path.samestat(os.fstat(pending.fileno()), target.lstat()):
                            target.unlink()
    report["ok"] = report["status"] == "ok"
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        host = args.host_workspace.resolve(strict=True)
        seat = str(host) if args.seat_workspace is None else args.seat_workspace
        if not host.is_dir() or not seat:
            raise ValueError("expected a host directory and a nonempty seat path")
        report = _probe(host, seat, args.via, args.timeout)
        if args.json:
            rendered = canon(report)
        else:
            rendered = (f"status={report['status']} armed={report['armed']} renamed={report['renamed']} "
                        f"visible={report['visible']} event={report['event']}")
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _dst_cli(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_expect(
    report: Mapping[str, object], status: str, armed: bool, renamed: bool,
    visible: bool | None = None, event: bool | None = None,
) -> None:
    assert report["status"] == status, report
    for key, expected in (("ok", status == "ok"), ("armed", armed), ("renamed", renamed),
                          ("visible", visible), ("event", event)):
        assert report[key] is expected, (key, expected, report)


def _dst_child_source(workspace: Path, seat_workspace: str, setup: bytes, result: bytes) -> str:
    return f'''
import sys
from pathlib import Path
assert sys.argv[1] == {seat_workspace!r}
name = sys.argv[2]
target = Path({str(workspace)!r}) / name
assert not target.exists()
sys.stdout.buffer.write({setup!r})
sys.stdout.buffer.flush()
if {setup!r} == b'READY\\n':
    marker = sys.stdin.buffer.read(1)
    if marker == b'G':
        assert target.read_bytes() == name.encode('ascii')
        if {result!r} == b'STALL':
            sys.stdin.buffer.read(1)
        else:
            sys.stdout.buffer.write({result!r})
            sys.stdout.buffer.flush()
'''


def _dst_case(
    workspace: Path, setup: bytes, result: bytes, status: str, armed: bool,
    renamed: bool, visible: bool | None = None, event: bool | None = None,
    fail_rename: bool = False,
) -> None:
    before = set(workspace.iterdir())
    names: list[str] = []
    attempts: list[str] = []

    def command(via: tuple[str, ...], seat: str, basename: str, timeout: float) -> list[str]:
        assert via == () and seat == str(workspace)
        assert not names
        names.append(basename)
        source = _dst_child_source(workspace, seat, setup, result)
        if setup == b'STALL':
            source = 'import sys; sys.stdin.buffer.read(1)'
        return [sys.executable, '-I', '-S', '-c', source, seat, basename, str(timeout)]

    real_rename = os.rename

    def rename(source, destination, *args, **kwargs):
        if names and Path(destination).name == names[0]:
            attempts.append(names[0])
            if fail_rename:
                raise OSError('injected rename failure')
        return real_rename(source, destination, *args, **kwargs)

    module = sys.modules[__name__]
    real_frame, real_read = _frame, os.read
    rng = random.Random(4903)

    def fragmented_read(fd: int, size: int) -> bytes:
        return real_read(fd, min(size, rng.randint(1, 8)))
    stall_at = 1 if setup == b'STALL' else 2 if result == b'STALL' else 0
    reads = 0

    def frame(fd: int, deadline: float):
        nonlocal reads
        reads += 1
        if reads == stall_at:
            raise TimeoutError('injected frame timeout')
        with patch.object(os, "read", fragmented_read):
            return real_frame(fd, deadline)

    with patch.object(module, '_seat_command', command), patch.object(os, 'rename', rename), \
            patch.object(module, '_frame', frame):
        report = _probe(workspace, str(workspace), (), 1.0)
    if stall_at:
        assert reads == stall_at
    _dst_expect(report, status, armed, renamed, visible, event)
    assert len(names) == 1
    assert attempts == (names if renamed or fail_rename else []), attempts
    assert set(workspace.iterdir()) == before


def _dst_faults(workspace: Path) -> None:
    ready = b'READY\n'
    for frame, status, visible, event in (
        (b'RESULT 1 1\n', 'ok', True, True),
        (b'RESULT 1 0\n', 'visible_no_event', True, False),
        (b'RESULT 0 0\n', 'file_not_visible', False, False),
        (b'RESULT 0 1\n', 'file_not_visible', False, True),
        (b'OBSERVE_FAILED\n', 'observation_failed', None, None),
        (b'RESULT 1 2\n', 'protocol_failed', None, None),
        (b'RESULT 1\n', 'protocol_failed', None, None),
        (b'RESULT 1 1', 'protocol_failed', None, None),
        (b'', 'protocol_failed', None, None),
        (b'STALL', 'observation_timeout', None, None),
    ):
        _dst_case(workspace, ready, frame, status, True, True, visible, event)
    for frame, status in (
        (b'SETUP_FAILED\n', 'watch_setup_failed'),
        (b'READY?\n', 'protocol_failed'),
        (b'READY', 'protocol_failed'),
        (b'', 'protocol_failed'),
        (b'STALL', 'setup_timeout'),
    ):
        _dst_case(workspace, frame, b'', status, False, False)
    _dst_case(workspace, ready, b'', 'rename_failed', True, False, fail_rename=True)
    before = set(workspace.iterdir())
    report = _probe(workspace, str(workspace), (str(workspace / 'absent-launcher'),), 1.0)
    _dst_expect(report, 'launch_failed', False, False)
    assert set(workspace.iterdir()) == before


def _dst_usage(workspace: Path) -> None:
    code, text, errors = _dst_cli('--help')
    assert code == 0 and not errors
    flags = ('--host-workspace', '--seat-workspace', '--via', '--timeout', '--json', '--strict', '--out')
    assert all(flag in text for flag in flags)
    code, text, errors = _dst_cli('--json')
    assert code == 2 and not text and 'error:' in errors
    base = ('--host-workspace', str(workspace))
    invalid = tuple(('--timeout', value) for value in ('0', '-1', '60.1', 'nan', 'inf', 'invalid'))
    for args in (*invalid, ('--via', "'unclosed")):
        code, text, errors = _dst_cli(*base, *args)
        assert code == 2 and not text and 'error:' in errors, (args, code, text, errors)


def _dst_cli_cases(workspace: Path, output: Path) -> None:
    calls: list[tuple[tuple[str, ...], str, float]] = []
    result = b'RESULT 1 1\n'

    def command(via: tuple[str, ...], seat: str, basename: str, timeout: float) -> list[str]:
        calls.append((via, seat, timeout))
        source = _dst_child_source(workspace, seat, b'READY\n', result)
        return [sys.executable, '-I', '-S', '-c', source, seat, basename, str(timeout)]

    before = set(workspace.iterdir())
    base = ('--host-workspace', str(workspace))
    with patch.object(sys.modules[__name__], '_seat_command', command):
        code, text, errors = _dst_cli(*base)
        assert code == 0 and not errors and text.strip()
        assert not text.lstrip().startswith('{')
        via, seat, timeout = calls.pop()
        assert via == () and seat == str(workspace) and 0 < timeout <= 60
        explicit = '/seat path with spaces'
        code, text, errors = _dst_cli(*base, '--seat-workspace', explicit,
                                      '--via', "launcher 'seat name' -i", '--timeout', '60',
                                      '--strict', '--json', '--out', str(output))
        assert code == 0 and not errors and output.read_text(encoding='utf-8') == text
        _dst_expect(json.loads(text), 'ok', True, True, True, True)
        assert calls.pop() == (('launcher', 'seat name', '-i'), explicit, 60)
        result = b'RESULT 1 0\n'
        for strict in (False, True):
            args = ('--strict',) if strict else ()
            code, text, errors = _dst_cli(*base, '--json', '--timeout', '0.75', *args)
            assert code == int(strict) and not errors
            _dst_expect(json.loads(text), 'visible_no_event', True, True, True, False)
            assert calls.pop() == ((), str(workspace), 0.75)
        assert not calls
    assert set(workspace.iterdir()) == before


def _dst_real(workspace: Path) -> None:
    before = set(workspace.iterdir())
    report = _probe(workspace, str(workspace), (), 1.0)
    _dst_expect(report, 'ok', True, True, True, True)
    report = _probe(workspace, str(workspace / "absent"), (), 1.0)
    _dst_expect(report, "watch_setup_failed", False, False)
    noise_source = workspace.parent / 'other-move-source'
    noise_target = workspace / 'other-move-target'
    noise_source.write_bytes(b'unrelated rename')
    real_rename = os.rename

    def publish(source, destination):
        real_rename(noise_source, noise_target)
        os.link(source, destination)
        os.unlink(source)

    try:
        with patch.object(os, 'rename', publish):
            report = _probe(workspace, str(workspace), (), 0.12)
        _dst_expect(report, 'visible_no_event', True, True, True, False)
        assert noise_target.read_bytes() == b'unrelated rename'
    finally:
        noise_source.unlink(missing_ok=True)
        noise_target.unlink(missing_ok=True)
    assert set(workspace.iterdir()) == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        fixture = Path(directory).resolve()
        workspace = fixture / 'workspace with spaces'
        workspace.mkdir()
        sentinel = workspace / 'unrelated'
        sentinel.write_bytes(b'unchanged')
        _dst_usage(workspace)
        _dst_faults(workspace)
        _dst_cli_cases(workspace, fixture / 'report.json')
        if sys.platform.startswith('linux'):
            _dst_real(workspace)
        assert set(workspace.iterdir()) == {sentinel}
        assert sentinel.read_bytes() == b'unchanged'


if __name__ == "__main__":
    raise SystemExit(main())

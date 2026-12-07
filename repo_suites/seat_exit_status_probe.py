from __future__ import annotations

import argparse
import errno
import io
import json
import os
import re
import secrets
import selectors
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from typing import TypedDict

from .rt_common import canon

EXIT_CODES = (0, 7, 42)
MODES = ("argv", "stdin")
MAX_OUTPUT = 16 * 1024
MAX_TIMEOUT = 60


class Case(TypedDict):
    mode: str
    expected: int
    observed: int | None
    started: bool
    status: str
    error: str | None


class Report(TypedDict):
    schema: int
    bridge: str
    ok: bool
    finding_count: int
    cases: list[Case]


def _timeout(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"expected 1..{MAX_TIMEOUT} seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_exit_status_probe",
        description="Check whether the seat shell bridge preserves exit codes 0, 7 and 42. "
        "A matching code counts only if the seat shell printed its start marker.",
    )
    parser.add_argument("--bridge", default="seat-sh", metavar="EXECUTABLE",
                        help="generated seat-sh executable (default: seat-sh on PATH)")
    parser.add_argument("--mode", choices=(*MODES, "both"), default="both",
                        help="pass the script as one argument, on stdin, or test both (default)")
    parser.add_argument("--timeout", type=_timeout, default=5, metavar="SECONDS",
                        help="deadline per invocation, 1..60 seconds (default: 5)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any probe fails")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _collect(
    proc: subprocess.Popen[bytes], deadline: float, output: bytearray, clock: Callable[[], float]
) -> tuple[str, int | None]:
    assert proc.stdout is not None and not output
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while len(output) <= MAX_OUTPUT:
            remaining = deadline - clock()
            if remaining <= 0 or not selector.select(remaining):
                return "timeout", None
            chunk = os.read(proc.stdout.fileno(), min(4096, MAX_OUTPUT + 1 - len(output)))
            if not chunk:
                break
            output.extend(chunk)
        else:
            return "output_limit", None
    try:
        return "exited", proc.wait(timeout=max(0, deadline - clock()))
    except subprocess.TimeoutExpired:
        return "timeout", None


def _probe(
    bridge: str, mode: str, expected: int, timeout: int, clock: Callable[[], float] = time.monotonic
) -> Case:
    assert bridge and mode in MODES and expected in EXIT_CODES and 1 <= timeout <= MAX_TIMEOUT
    marker = "RS_SEAT_START_" + secrets.token_hex(16)
    script = f"printf '%s\\n' '{marker}'; exit {expected}"
    argv = (bridge, script) if mode == "argv" else (bridge,)
    stdin = subprocess.DEVNULL if mode == "argv" else subprocess.PIPE
    row: Case = {"mode": mode, "expected": expected, "observed": None, "started": False,
                 "status": "launch_failed", "error": None}
    deadline = clock() + timeout
    try:
        proc = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)
    except OSError as exc:
        row["error"] = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return row
    output = bytearray()
    with proc:
        try:
            if proc.stdin is not None:
                with suppress(BrokenPipeError), proc.stdin:
                    proc.stdin.write((script + "\n").encode("ascii"))
            status, code = _collect(proc, deadline, output, clock)
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
    started = re.search(rb"(?m)^" + marker.encode("ascii") + rb"\r?\n", output) is not None
    if status == "exited":
        assert code is not None
        status = "ok" if expected == code else "exit_mismatch"
        if not started:
            status = "start_unconfirmed"
    row["started"], row["observed"], row["status"] = started, code, status
    assert (status == "ok") == (started and code == expected)
    return row


def build_report(bridge: str, mode: str, timeout: int) -> Report:
    if not bridge:
        raise ValueError("bridge executable must not be empty")
    assert mode in (*MODES, "both") and 1 <= timeout <= MAX_TIMEOUT
    modes = MODES if mode == "both" else (mode,)
    cases = [_probe(bridge, channel, code, timeout) for channel in modes for code in EXIT_CODES]
    findings = sum(row["status"] != "ok" for row in cases)
    assert 0 <= findings <= len(cases) == len(modes) * len(EXIT_CODES)
    return {"schema": 1, "bridge": bridge, "ok": findings == 0, "finding_count": findings, "cases": cases}


def _text(report: Report) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [f"{verdict} bridge={report['bridge']!r} findings={report['finding_count']}"]
    for row in report["cases"]:
        observed = "-" if row["observed"] is None else row["observed"]
        error = f" ({row['error']})" if row["error"] else ""
        lines.append(f"{row['mode']} expected={row['expected']} observed={observed} "
                     f"started={row['started']} {row['status']}{error}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.bridge, args.mode, args.timeout)
        text = canon(report) if args.json else _text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_cli(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_bridge(fixture: Path, name: str, body: str) -> Path:
    path = fixture / name
    path.write_text(
        '#!/bin/sh\nrun() {\n  if [ "$#" -gt 0 ]; then\n'
        '    sh -c "$*"\n  else\n    sh -s\n  fi\n}\n' + body + "\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


type Matrix = tuple[tuple[int | None, bool, str], ...]


def _dst_report(report: Report, bridge: Path, modes: tuple[str, ...], matrix: Matrix) -> None:
    expected = [(mode, code) for mode in modes for code in (0, 7, 42)]
    cases = report["cases"]
    assert report["schema"] == 1 and report["bridge"] == str(bridge)
    assert [(case["mode"], case["expected"]) for case in cases] == expected
    assert tuple((case["observed"], case["started"], case["status"]) for case in cases) == matrix
    count = sum(status != "ok" for _, _, status in matrix)
    assert report["finding_count"] == count and report["ok"] is (count == 0)


def _dst_faults(fixture: Path) -> None:
    modes = ("argv", "stdin")
    no_marker = "start_unconfirmed"
    mismatch = "exit_mismatch"
    faults: tuple[tuple[Path, Matrix], ...] = (
        (fixture / "absent", ((None, False, "launch_failed"),) * 6),
        (_dst_bridge(fixture, "without marker", '''
n=0
if [ -f "$0.count" ]; then read -r n < "$0.count"; fi
printf '%s\\n' "$((n+1))" > "$0.count"
case "$((n%3))" in 0) exit 0;; 1) exit 7;; 2) exit 42;; esac
'''), tuple((code, False, no_marker) for code in (0, 7, 42)) * 2),
        (_dst_bridge(fixture, "swallow", 'run "$@"; exit 0'),
         ((0, True, "ok"), (0, True, mismatch), (0, True, mismatch)) * 2),
        (_dst_bridge(fixture, "remap", 'run "$@"; exit 42'),
         ((42, True, mismatch), (42, True, mismatch), (42, True, "ok")) * 2),
        (_dst_bridge(fixture, "echo", '''
if [ "$#" -gt 0 ]; then printf '%s\\n' "$*"; else cat; fi
exit 0
'''), ((0, False, no_marker),) * 6),
        (_dst_bridge(fixture, "stale", '''
result=$(run "$@")
code=$?
if [ ! -f "$0.marker" ]; then printf '%s\\n' "$result" > "$0.marker"; fi
cat "$0.marker"
exit "$code"
'''), ((0, True, "ok"),) + tuple((code, False, no_marker) for code in (7, 42, 0, 7, 42))),
    )
    for index, (bridge, matrix) in enumerate(faults):
        strict = index % 2 == 0
        args = ("--strict",) if strict else ()
        code, text, errors = _dst_cli("--bridge", str(bridge), "--json", *args)
        assert code == int(strict) and not errors
        _dst_report(json.loads(text), bridge, modes, matrix)


def _dst_limits(fixture: Path) -> None:
    noisy = _dst_bridge(fixture, "noisy", f"""run "$@"; printf '%{MAX_OUTPUT + 1}s' x""")
    row = _probe(str(noisy), "argv", 7, 5)
    assert (row["status"], row["started"], row["observed"]) == ("output_limit", True, None)
    bridge = _dst_bridge(fixture, "deadline", 'run "$@"')
    for started, times in ((False, (0, 10)), (True, (0, 0, 10))):
        row = _probe(str(bridge), "stdin", 42, 5, iter(times).__next__)
        assert (row["status"], row["started"], row["observed"]) == ("timeout", started, None)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, text, errors = _dst_cli("--help")
    assert code == 0 and not errors
    assert all(flag in text for flag in ("--bridge", "--mode", "--timeout", "--strict", "--json", "--out"))
    for args in (("--mode", "invalid"), ("--timeout", "0"), ("--timeout", "61"), ("--timeout", "1.5")):
        code, text, errors = _dst_cli(*args)
        assert code == 2 and not text and "error:" in errors
    with tempfile.TemporaryDirectory(dir=root) as directory:
        fixture = Path(directory).resolve()
        bridge = _dst_bridge(fixture, "seat sh", '''printf '%s\\n' "$#" >> "$0.calls"; run "$@"''')
        calls = fixture / "seat sh.calls"
        matrix = tuple((code, True, "ok") for code in (0, 7, 42))
        base = ("--bridge", str(bridge), "--strict")
        for mode, modes, expected in (("argv", ("argv",), matrix), ("stdin", ("stdin",), matrix),
                                      ("both", ("argv", "stdin"), matrix * 2)):
            args = () if mode == "both" else ("--mode", mode)
            code, text, errors = _dst_cli(*base, *args, "--json", "--timeout", "1")
            assert code == 0 and not errors
            _dst_report(json.loads(text), bridge, modes, expected)
            assert calls.read_text(encoding="utf-8").splitlines() == [
                "1" if name == "argv" else "0" for name in modes for _ in range(3)
            ]
            calls.unlink()
        out = fixture / "nested" / "report.json"
        code, text, errors = _dst_cli(*base, "--json", "--out", str(out))
        assert code == 0 and not text and not errors
        written = out.read_text(encoding="utf-8")
        report = json.loads(written)
        assert written == canon(report) + "\n"
        _dst_report(report, bridge, ("argv", "stdin"), matrix * 2)
        code, text, errors = _dst_cli(*base, "--mode", "stdin")
        assert code == 0 and not errors and "PASS" in text and "expected=42 observed=42" in text
        _dst_faults(fixture)
        _dst_limits(fixture)


if __name__ == "__main__":
    raise SystemExit(main())

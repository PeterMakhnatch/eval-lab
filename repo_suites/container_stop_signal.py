from __future__ import annotations

import argparse
import errno
import io
import json
import math
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from .rt_common import canon

SCHEMA = 1
FORMS = ("exec", "shell")
WORKLOADS = ("handle", "linger", "ignore", "default")
OUTCOMES = (
    "clean_exit", "grace_kill", "unhandled_exit", "exited_early", "start_timeout", "launch_failed",
)
DEFAULT_SHELL = "/bin/sh"
DEFAULT_GRACE = 10.0
DEFAULT_START_TIMEOUT = 5.0
MAX_SECONDS = 60.0
POLL_SECONDS = 0.005
MAX_POLLS = 20_000
MAX_EVIDENCE = 4096
KILL_EXIT = 128 + signal.SIGKILL
LIFETIME_MARGIN = 5.0
TICK_SECONDS = 0.05
WORKLOAD_NAME = "workload.py"
_WORKLOAD = """\
import os
import signal
import sys
import time

fd = os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
mode = sys.argv[2]


def on_term(signum, frame):
    os.write(fd, b"term\\n")
    if mode == "handle":
        raise SystemExit(0)


if mode in ("handle", "linger"):
    signal.signal(signal.SIGTERM, on_term)
elif mode == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.write(fd, b"ready %d\\n" % os.getpid())
for _ in range(int(sys.argv[3])):
    time.sleep(float(sys.argv[4]))
"""

type Clock = Callable[[], float]


@dataclass(frozen=True)
class Plan:
    shell: str = DEFAULT_SHELL
    shell_exec: bool = False
    workload: str = "handle"
    grace: float = DEFAULT_GRACE
    start_timeout: float = DEFAULT_START_TIMEOUT


class Row(TypedDict):
    form: str
    outcome: str
    sigterm_received: bool
    workload_ready: bool
    workload_is_entrypoint: bool
    exit_code: int | None
    stop_seconds: float | None
    error: str | None


class Report(TypedDict):
    schema: int
    shell: str
    shell_exec: bool
    workload: str
    grace_seconds: float
    ok: bool
    finding_count: int
    stops: list[Row]


def _seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected seconds above 0 and at most {MAX_SECONDS:g}") from exc
    if not 0 < value <= MAX_SECONDS:
        raise argparse.ArgumentTypeError(f"expected seconds above 0 and at most {MAX_SECONDS:g}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.container_stop_signal",
        description="Stop one workload behind an exec-form and a shell-form entrypoint the way a "
        "container stop does: SIGTERM to the entrypoint process only, then SIGKILL after the grace "
        "period. The entrypoint runs as a local process under the container PID 1 rule: a SIGTERM "
        "without a handler is dropped. The report says whether the workload received SIGTERM and "
        "separates a grace-period kill (exit 137) from a clean signal-handled exit.",
    )
    parser.add_argument("--form", choices=(*FORMS, "both"), default="both",
                        help="entrypoint form to stop (default: both)")
    parser.add_argument("--shell", default=DEFAULT_SHELL, metavar="EXECUTABLE",
                        help=f"shell of the shell-form entrypoint (default: {DEFAULT_SHELL})")
    parser.add_argument("--shell-exec", action="store_true",
                        help="put exec in front of the shell-form command")
    parser.add_argument("--workload", choices=WORKLOADS, default="handle",
                        help="SIGTERM behavior of the workload: handle exits 0, linger records the "
                        "signal and stays, ignore sets SIG_IGN, default installs nothing (default: handle)")
    parser.add_argument("--grace", type=_seconds, default=DEFAULT_GRACE, metavar="SECONDS",
                        help=f"grace period before SIGKILL (default: {DEFAULT_GRACE:g})")
    parser.add_argument("--start-timeout", type=_seconds, default=DEFAULT_START_TIMEOUT,
                        metavar="SECONDS",
                        help=f"deadline for the workload to start (default: {DEFAULT_START_TIMEOUT:g})")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 unless every stop is a clean signal-handled exit")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _pid1_signal_rule() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


def _events_path(workdir: Path, form: str) -> Path:
    assert form in FORMS
    return workdir / f"{form}.events"


def _prepare(workdir: Path) -> None:
    assert workdir.is_dir()
    (workdir / WORKLOAD_NAME).write_text(_WORKLOAD, encoding="utf-8")


def _entrypoint(form: str, plan: Plan, workdir: Path) -> list[str]:
    assert form in FORMS and plan.workload in WORKLOADS
    ticks = math.ceil((plan.start_timeout + plan.grace + LIFETIME_MARGIN) / TICK_SECONDS)
    assert 0 < ticks <= MAX_POLLS
    workload = [
        sys.executable, "-I", "-S", str(workdir / WORKLOAD_NAME), str(_events_path(workdir, form)),
        plan.workload, str(ticks), str(TICK_SECONDS),
    ]
    if form == "exec":
        return workload
    command = shlex.join(workload)
    return [plan.shell, "-c", "exec " + command if plan.shell_exec else command]


def _evidence(events: Path) -> tuple[int | None, bool]:
    try:
        with events.open("rb") as handle:
            lines = handle.read(MAX_EVIDENCE).split(b"\n")[:-1]
    except FileNotFoundError:
        return None, False
    ready = [line[6:] for line in lines if line.startswith(b"ready ")]
    pid = int(ready[0]) if ready and ready[0].isdigit() else None
    return pid, b"term" in lines


def _await_ready(proc: subprocess.Popen[bytes], events: Path, deadline: float, clock: Clock) -> str:
    for _ in range(MAX_POLLS):
        expired = clock() >= deadline
        if proc.poll() is not None:
            return "exited"
        if _evidence(events)[0] is not None:
            return "ready"
        if expired:
            return "timeout"
        time.sleep(POLL_SECONDS)
    return "timeout"


def _stop(proc: subprocess.Popen[bytes], grace: float, clock: Clock) -> tuple[bool, float]:
    assert 0 < grace <= MAX_SECONDS
    started = clock()
    proc.send_signal(signal.SIGTERM)
    for _ in range(MAX_POLLS):
        expired = clock() - started >= grace
        if proc.poll() is not None or expired:
            break
        time.sleep(POLL_SECONDS)
    sent_kill = proc.returncode is None
    if sent_kill:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    elapsed = clock() - started
    assert elapsed >= 0
    return sent_kill, elapsed


def _outcome(state: str, returncode: int, sent_kill: bool, sigterm_received: bool) -> str:
    assert state in ("ready", "exited", "timeout")
    if state != "ready":
        return "exited_early" if state == "exited" else "start_timeout"
    if sent_kill and returncode == -signal.SIGKILL:
        return "grace_kill"
    return "clean_exit" if sigterm_received else "unhandled_exit"


def _probe(form: str, plan: Plan, workdir: Path, clock: Clock = time.monotonic) -> Row:
    events = _events_path(workdir, form)
    assert not events.exists(), events
    argv = _entrypoint(form, plan, workdir)
    row: Row = {"form": form, "outcome": "launch_failed", "sigterm_received": False,
                "workload_ready": False, "workload_is_entrypoint": False, "exit_code": None,
                "stop_seconds": None, "error": None}
    deadline = clock() + plan.start_timeout
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                preexec_fn=_pid1_signal_rule)
    except OSError as exc:
        row["error"] = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return row
    stop: tuple[bool, float | None] = (False, None)
    with proc:
        try:
            state = _await_ready(proc, events, deadline, clock)
            if state == "ready":
                stop = _stop(proc, plan.grace, clock)
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
    returncode = proc.returncode
    assert returncode is not None
    pid, sigterm_received = _evidence(events)
    row["outcome"] = _outcome(state, returncode, stop[0], sigterm_received)
    row["sigterm_received"], row["workload_ready"] = sigterm_received, pid is not None
    row["workload_is_entrypoint"] = pid == proc.pid
    if state != "timeout":
        row["exit_code"] = returncode if returncode >= 0 else 128 - returncode
    row["stop_seconds"] = None if stop[1] is None else round(stop[1], 3)
    assert row["outcome"] in OUTCOMES
    assert row["outcome"] != "grace_kill" or row["exit_code"] == KILL_EXIT
    assert row["outcome"] != "clean_exit" or (sigterm_received and not stop[0])
    return row


def build_report(
    plan: Plan, forms: Sequence[str] = FORMS, *, root: Path | None = None,
    clock: Clock = time.monotonic,
) -> Report:
    if not plan.shell:
        raise ValueError("shell executable must not be empty")
    assert plan.workload in WORKLOADS
    assert 0 < plan.grace <= MAX_SECONDS and 0 < plan.start_timeout <= MAX_SECONDS
    assert 0 < len(forms) <= len(FORMS) and len(set(forms)) == len(forms)
    with tempfile.TemporaryDirectory(prefix="rs-stop-signal-", dir=root) as raw:
        workdir = Path(raw)
        _prepare(workdir)
        stops = [_probe(form, plan, workdir, clock) for form in forms]
    findings = sum(row["outcome"] != "clean_exit" for row in stops)
    assert 0 <= findings <= len(stops) == len(forms)
    return {"schema": SCHEMA, "shell": plan.shell, "shell_exec": plan.shell_exec,
            "workload": plan.workload, "grace_seconds": plan.grace, "ok": findings == 0,
            "finding_count": findings, "stops": stops}


def _text(report: Report) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [f"{verdict} shell={report['shell']!r} shell_exec={report['shell_exec']} "
             f"workload={report['workload']} grace={report['grace_seconds']:g}s "
             f"findings={report['finding_count']}"]
    for row in report["stops"]:
        code = "-" if row["exit_code"] is None else row["exit_code"]
        seconds = "-" if row["stop_seconds"] is None else f"{row['stop_seconds']:.3f}s"
        error = f" ({row['error']})" if row["error"] else ""
        lines.append(f"{row['form']} {row['outcome']}{error} sigterm_received={row['sigterm_received']} "
                     f"exit={code} workload_is_entrypoint={row['workload_is_entrypoint']} stop={seconds}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    plan = Plan(args.shell, args.shell_exec, args.workload, args.grace, args.start_timeout)
    forms = FORMS if args.form == "both" else (args.form,)
    try:
        report = build_report(plan, forms)
        text = canon(report) if args.json else _text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


SIM_STEP = 1000.0
type Observed = tuple[str, bool, bool, bool, int | None, float | None]


def _dst_cli(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_shell(fixture: Path, name: str, body: str) -> str:
    path = fixture / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _dst_clock(events: Path, token: bytes | None) -> Clock:
    now = [0.0]

    def clock() -> float:
        if token is None or (events.is_file() and token in events.read_bytes()):
            now[0] += SIM_STEP
        return now[0]

    return clock


def _dst_observed(row: Row) -> Observed:
    return (row["outcome"], row["sigterm_received"], row["workload_ready"],
            row["workload_is_entrypoint"], row["exit_code"], row["stop_seconds"])


def _dst_simulated(fixture: Path) -> None:
    forking = _dst_shell(fixture, "forking shell", '/bin/sh -c "$2"\nexit "$?"')
    stalled = _dst_shell(fixture, "stalled shell", "exec sleep 30")
    waited = 2 * SIM_STEP
    cases: tuple[tuple[str, Plan, bytes | None, Observed], ...] = (
        ("exec", Plan(workload="ignore"), b"ready ", ("grace_kill", False, True, True, 137, waited)),
        ("exec", Plan(workload="default"), b"ready ", ("grace_kill", False, True, True, 137, waited)),
        ("exec", Plan(workload="linger"), b"term\n", ("grace_kill", True, True, True, 137, waited)),
        ("shell", Plan(shell=forking), b"ready ", ("grace_kill", False, True, False, 137, waited)),
        ("shell", Plan(shell=stalled), None, ("start_timeout", False, False, False, None, None)),
    )
    for index, (form, plan, token, expected) in enumerate(cases):
        rows = []
        for replay in range(2):
            workdir = fixture / f"sim {index} {replay}"
            workdir.mkdir()
            _prepare(workdir)
            rows.append(_probe(form, plan, workdir, _dst_clock(_events_path(workdir, form), token)))
        assert _dst_observed(rows[0]) == expected, (form, plan, rows[0])
        assert canon(rows[0]) == canon(rows[1]) and rows[0]["error"] is None


def _dst_clean(fixture: Path) -> None:
    code, text, errors = _dst_cli("--shell-exec", "--json", "--strict", "--grace", "30")
    assert code == 0 and not errors
    report = json.loads(text)
    assert text == canon(report) + "\n"
    assert report["schema"] == SCHEMA and report["ok"] and report["finding_count"] == 0
    assert report["shell"] == DEFAULT_SHELL and report["shell_exec"] is True
    assert report["workload"] == "handle" and report["grace_seconds"] == 30.0
    assert [row["form"] for row in report["stops"]] == list(FORMS)
    for row in report["stops"]:
        assert _dst_observed(row)[:5] == ("clean_exit", True, True, True, 0), row
        assert 0 <= row["stop_seconds"] < 30 and row["error"] is None
    out = fixture / "nested" / "report.json"
    code, text, errors = _dst_cli("--form", "exec", "--json", "--strict", "--out", str(out))
    assert code == 0 and not text and not errors
    written = out.read_text(encoding="utf-8")
    report = json.loads(written)
    assert written == canon(report) + "\n" and report["ok"] and len(report["stops"]) == 1
    code, text, errors = _dst_cli("--form", "exec", "--strict")
    assert code == 0 and not errors and text.startswith("PASS shell='/bin/sh'")
    assert "exec clean_exit sigterm_received=True exit=0 workload_is_entrypoint=True" in text


def _dst_faults(fixture: Path) -> None:
    quitting = _dst_shell(fixture, "quitting shell", "exit 3")
    base = ("--form", "shell", "--shell", quitting)
    code, text, errors = _dst_cli(*base, "--json", "--strict")
    assert code == 1 and not errors
    report = json.loads(text)
    assert not report["ok"] and report["finding_count"] == 1 and report["shell"] == quitting
    assert _dst_observed(report["stops"][0]) == ("exited_early", False, False, False, 3, None)
    code, text, errors = _dst_cli(*base)
    assert code == 0 and not errors and text.startswith("FAIL ")
    assert "shell exited_early sigterm_received=False exit=3" in text
    missing = str(fixture / "absent shell")
    for strict in (False, True):
        args = ("--strict",) if strict else ()
        code, text, errors = _dst_cli("--shell", missing, "--json", "--workload", "ignore",
                                      "--form", "shell", *args)
        assert code == int(strict) and not errors
        row = json.loads(text)["stops"][0]
        assert _dst_observed(row) == ("launch_failed", False, False, False, None, None)
        assert row["error"] == "ENOENT"
    code, text, errors = _dst_cli("--shell", missing, "--form", "shell")
    assert code == 0 and "shell launch_failed (ENOENT)" in text and "exit=- " in text
    unhandled = _outcome("ready", 0, False, False)
    assert unhandled == "unhandled_exit" == _outcome("ready", -signal.SIGKILL, False, False)
    assert _outcome("ready", 0, True, True) == "clean_exit"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, text, errors = _dst_cli("--help")
    assert code == 0 and not errors
    flags = ("--form", "--shell", "--shell-exec", "--workload", "--grace", "--start-timeout",
             "--json", "--strict", "--out")
    assert all(flag in text for flag in flags)
    usage = (("--form", "invalid"), ("--workload", "invalid"), ("--shell", ""), ("--grace", "0"),
             ("--grace", "nan"), ("--grace", "61"), ("--grace", "x"), ("--start-timeout", "-1"),
             ("--start-timeout", "inf"))
    for args in usage:
        code, text, errors = _dst_cli(*args)
        assert code == 2 and not text and "error:" in errors, args
    args = build_parser().parse_args(())
    assert (args.form, args.shell, args.workload) == ("both", DEFAULT_SHELL, "handle")
    assert (args.grace, args.start_timeout) == (DEFAULT_GRACE, DEFAULT_START_TIMEOUT)
    assert not (args.shell_exec or args.json or args.strict) and args.out is None
    with tempfile.TemporaryDirectory(prefix="stop signal ", dir=root) as directory:
        fixture = Path(directory).resolve()
        _dst_simulated(fixture)
        _dst_clean(fixture)
        _dst_faults(fixture)


if __name__ == "__main__":
    raise SystemExit(main())

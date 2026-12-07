from __future__ import annotations

import argparse
import json
import math
import os
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 3600.0
MAX_ARGS = 256
MAX_FAILURES = 64
MAX_ROWS = 4096
MAX_RECORD_BYTES = 256 * 1024
MAX_TEXT = 512
DST_SEEDS = (31, 9437, 20261207)
CONCEALED = "concealed-thread-failure"
UNVERIFIED = "unverified-zero-exit"
TIMEOUT = "unmeasured-timeout"
_NONE = type(None)
FAILURE_FIELDS: tuple[tuple[str, tuple[type, ...]], ...] = (
    ("daemon", (bool, _NONE)),
    ("file", (str, _NONE)),
    ("index", (int,)),
    ("line", (int, _NONE)),
    ("message", (str,)),
    ("thread", (str, _NONE)),
    ("type", (str,)),
)
Launch = Callable[[Sequence[str], Path | None, float, Path | None], int | None]

BOOTSTRAP = """\
import atexit, json, os, runpy, sys, threading, traceback
_record, _limit, _kind, _target = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
_fd = os.open(_record, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
_lock = threading.Lock()
_seen = [0]
_previous = threading.excepthook
def _emit(row):
    os.write(_fd, (json.dumps(row, sort_keys=True) + chr(10)).encode("ascii"))
def _text(value):
    try:
        return str(value)[:512]
    except Exception:
        return "<unprintable>"
def _note(args):
    kind = args.exc_type
    if issubclass(kind, SystemExit) and getattr(args.exc_value, "code", None) in (None, 0):
        return
    with _lock:
        _seen[0] += 1
        index = _seen[0]
    if index > _limit:
        return
    frames = traceback.extract_tb(args.exc_traceback, limit=-1) if args.exc_traceback else []
    thread = args.thread
    name = kind.__qualname__
    if kind.__module__ != "builtins":
        name = kind.__module__ + "." + name
    _emit({
        "event": "thread-exception", "index": index, "type": _text(name),
        "message": "" if args.exc_value is None else _text(args.exc_value),
        "thread": None if thread is None else _text(thread.name),
        "daemon": None if thread is None else bool(thread.daemon),
        "file": _text(frames[0].filename) if frames else None,
        "line": frames[0].lineno if frames else None,
    })
def _hook(args):
    try:
        _note(args)
    finally:
        _previous(args)
def _finish():
    _emit({"event": "exit", "hook_intact": threading.excepthook is _hook, "seen": _seen[0]})
atexit.register(_finish)
threading.excepthook = _hook
_emit({"event": "start"})
sys.argv[:] = sys.argv[4:]
if _kind == "module":
    runpy.run_module(_target, run_name="__main__", alter_sys=True)
else:
    if not getattr(sys.flags, "safe_path", False):
        sys.path[0] = os.path.dirname(os.path.realpath(_target))
    runpy.run_path(_target, run_name="__main__")
"""


@dataclass(frozen=True)
class Recording:
    started: bool
    finished: bool
    hook_intact: bool
    seen: int
    malformed: int
    failures: tuple[dict[str, Any], ...]


def _timeout(raw: str) -> float:
    message = f"must be a finite number above 0 and at most {MAX_TIMEOUT:g}"
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_thread_failure",
        description="Run a Python verifier with a threading.excepthook recorder and flag "
        "a zero exit that conceals a failed thread.",
        epilog="Executes the verifier: use it only with trusted verifier code. The report's "
        "exit_code holds the verifier status; this command exits 0 unless --strict finds a "
        "problem, and 2 on a usage error. A thread that raises SystemExit with code None or 0 "
        "is not a failure. A hook that the verifier installs itself (pytest does) keeps its "
        "exceptions from the recorder; a hook still replaced at exit makes a zero exit "
        "unverified. A timeout kills the verifier process, not the processes it started.",
    )
    parser.add_argument("target", help="verifier script path, or module name with --module")
    parser.add_argument("args", nargs="*", help="verifier arguments; put them after --")
    parser.add_argument("--module", action="store_true", help="run target like python -m target")
    parser.add_argument("--python", default=sys.executable, help="interpreter that runs the verifier")
    parser.add_argument("--cwd", type=Path, help="working directory of the verifier")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds before the verifier is killed")
    parser.add_argument("--log", type=Path, help="write verifier stdout and stderr here; the default discards them")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a concealed thread failure, an unverified zero exit or a timeout")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _clean(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return value.encode("utf-8", "backslashreplace").decode("utf-8")[:MAX_TEXT]


def _parse_row(raw: bytes) -> tuple[str, dict[str, Any]] | None:
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict):
        return None
    event = row.pop("event", None)
    if event == "start" and not row:
        return "start", {}
    if event == "exit":
        valid = (
            row.keys() == {"hook_intact", "seen"} and type(row["hook_intact"]) is bool
            and type(row["seen"]) is int and row["seen"] >= 0
        )
        return ("exit", row) if valid else None
    names = {name for name, _ in FAILURE_FIELDS}
    if event == "thread-exception" and row.keys() == names and all(
        type(row[name]) in kinds for name, kinds in FAILURE_FIELDS
    ):
        return "failure", {name: _clean(row[name]) for name, _ in FAILURE_FIELDS}
    return None


def _read_recording(path: Path) -> Recording:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        data = b""
    lines = data[:MAX_RECORD_BYTES].split(b"\n")
    tail = lines.pop()
    malformed = int(len(data) > MAX_RECORD_BYTES or bool(tail)) + max(0, len(lines) - MAX_ROWS)
    started = False
    exits: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for raw in lines[:MAX_ROWS]:
        parsed = _parse_row(raw)
        if parsed is None:
            malformed += 1
        elif parsed[0] == "start":
            started = True
        elif parsed[0] == "exit":
            exits.append(parsed[1])
        else:
            failures.append(parsed[1])
    seen = max([len(failures), *(row["seen"] for row in exits)])
    intact = bool(exits) and all(row["hook_intact"] for row in exits)
    return Recording(started, bool(exits), intact, seen, malformed, tuple(failures[:MAX_FAILURES]))


def _gap(recording: Recording) -> str | None:
    if not recording.started:
        return "the recorder did not start"
    if recording.malformed:
        return f"{recording.malformed} record row(s) were malformed or truncated"
    if not recording.finished:
        return "the interpreter ended without the recorder's exit row"
    if not recording.hook_intact:
        return "threading.excepthook was replaced before exit"
    return None


def build_report(
    target: str, module: bool, arguments: Sequence[str], exit_code: int | None, recording: Recording
) -> dict[str, Any]:
    assert exit_code is None or type(exit_code) is int
    assert len(recording.failures) <= MAX_FAILURES and recording.seen >= len(recording.failures)
    findings: list[dict[str, str]] = []
    gap = _gap(recording)
    if exit_code is None:
        findings.append({"code": TIMEOUT, "detail": "the verifier did not exit before the timeout"})
    if exit_code == 0 and recording.seen:
        detail = f"exit status 0 conceals {recording.seen} uncaught thread exception(s)"
        findings.append({"code": CONCEALED, "detail": detail})
    if exit_code == 0 and gap is not None:
        findings.append({"code": UNVERIFIED, "detail": gap})
    return {
        "schema": SCHEMA,
        "target": target,
        "module": module,
        "args": list(arguments),
        "exit_code": exit_code,
        "recorder": {
            "started": recording.started,
            "finished": recording.finished,
            "hook_intact": recording.hook_intact,
            "malformed_rows": recording.malformed,
        },
        "thread_failure_count": recording.seen,
        "thread_failures": list(recording.failures),
        "findings": findings,
        "ok": not findings,
    }


def _launch(argv: Sequence[str], cwd: Path | None, timeout: float, log: Path | None) -> int | None:
    with open(os.devnull if log is None else log, "wb") as sink:
        try:
            done = subprocess.run(
                list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=sink,
                stderr=subprocess.STDOUT, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return None
    return done.returncode


def _script(cwd: Path | None, target: str) -> Path:
    return (cwd or Path()) / target


def run_verifier(
    target: str,
    arguments: Sequence[str] = (),
    *,
    module: bool = False,
    python: str = sys.executable,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    log: Path | None = None,
    launch: Launch = _launch,
) -> dict[str, Any]:
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    if not target or not python:
        raise ValueError("the verifier target and the interpreter must not be empty")
    if len(arguments) > MAX_ARGS:
        raise ValueError(f"expected at most {MAX_ARGS} verifier arguments")
    if cwd is not None and not cwd.is_dir():
        raise ValueError(f"not a directory: {cwd}")
    if not module and not _script(cwd, target).is_file():
        raise ValueError(f"not a regular verifier script: {target}")
    kind = "module" if module else "script"
    with tempfile.TemporaryDirectory(prefix="rs-thread-failure-") as temporary:
        record = Path(temporary) / "threads.jsonl"
        argv = [python, "-c", BOOTSTRAP, str(record), str(MAX_FAILURES), kind, target, *arguments]
        exit_code = launch(argv, cwd, timeout, log)
        recording = _read_recording(record)
    return build_report(target, module, arguments, exit_code, recording)


def format_text(report: Mapping[str, Any]) -> str:
    code = "timeout" if report["exit_code"] is None else report["exit_code"]
    lines = [
        f"target={report['target']} module={report['module']} exit_code={code} "
        f"thread_failures={report['thread_failure_count']} ok={report['ok']}"
    ]
    for row in report["thread_failures"]:
        lines.append(
            f"thread={row['thread']} type={row['type']} file={row['file']} "
            f"line={row['line']} message={row['message']!r}"
        )
    for finding in report["findings"]:
        lines.append(f"finding={finding['code']} detail={finding['detail']}")
    return "\n".join(lines)


def _execute(args: argparse.Namespace, launch: Launch) -> int:
    outputs = [path.resolve() for path in (args.out, args.log) if path is not None]
    if len(set(outputs)) != len(outputs):
        raise ValueError("--out and --log must name different files")
    if not args.module and _script(args.cwd, args.target).resolve() in outputs:
        raise ValueError("--out and --log must not overwrite the verifier script")
    if args.log is not None:
        args.log.parent.mkdir(parents=True, exist_ok=True)
    report = run_verifier(
        args.target, args.args, module=args.module, python=args.python, cwd=args.cwd,
        timeout=args.timeout, log=args.log, launch=launch,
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
        return _execute(args, _launch)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


_DST_PEER = 'MESSAGE = "ledger mismatch"\n'
_DST_WORKER = """\
import sys
import threading

from rs_thread_dst_peer import MESSAGE


def work():
    if sys.argv[2] == "raise":
        raise ValueError(MESSAGE)


checker = threading.Thread(target=work, name="checker")
checker.start()
checker.join()
sys.exit(int(sys.argv[1]))
"""
_DST_LATE = """\
import json
import sys
import threading
from pathlib import Path


def late():
    threading.main_thread().join()
    raise RuntimeError("late")


for code in (0, 2):
    worker = threading.Thread(target=sys.exit, args=(code,), name=f"exit-{code}")
    worker.start()
    worker.join()
threading.Thread(target=late, name="late").start()
Path("argv.json").write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
"""
_DST_REPLACED = """\
import threading

threading.excepthook = lambda args: None
worker = threading.Thread(target=lambda: 1 // 0)
worker.start()
worker.join()
"""
_DST_SLEEP = "import time\n\ntime.sleep(30)\n"


@dataclass(frozen=True)
class _Case:
    name: str
    payload: bytes | None
    exit_code: int | None
    codes: tuple[str, ...]
    count: int


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _row(event: str, **fields: Any) -> bytes:
    return (canon({"event": event, **fields}) + "\n").encode("utf-8")


def _failure_row(index: int) -> bytes:
    return _row(
        "thread-exception", daemon=False, file="/tests/verify.py", index=index, line=7,
        message="boom", thread=f"checker-{index}", type="ValueError",
    )


def _exit_row(seen: int = 0, intact: bool = True) -> bytes:
    return _row("exit", hook_intact=intact, seen=seen)


def _fake_launch(payload: bytes | None, exit_code: int | None) -> Launch:
    def launch(argv: Sequence[str], cwd: Path | None, timeout: float, log: Path | None) -> int | None:
        assert list(argv[1:3]) == ["-c", BOOTSTRAP] and argv[4] == str(MAX_FAILURES)
        assert argv[5] in ("script", "module") and 0 < timeout <= MAX_TIMEOUT
        assert cwd is None and log is None
        if payload is not None:
            Path(argv[3]).write_bytes(payload)
        return exit_code

    return launch


def _dst_cases(rng: random.Random) -> list[_Case]:
    start, failure = _row("start"), _failure_row(1)
    nonzero = rng.randrange(1, 126)
    torn = _exit_row(1)[: rng.randrange(1, len(_exit_row(1)))]
    full = b"".join(_failure_row(index) for index in range(1, MAX_FAILURES + 1))
    cases = [
        _Case("clean", start + _exit_row(), 0, (), 0),
        _Case("concealed", start + failure + _exit_row(1), 0, (CONCEALED,), 1),
        _Case("honest", start + failure + _exit_row(1), nonzero, (), 1),
        _Case("signal", start + failure, -9, (), 1),
        _Case("lost-detail", start + _exit_row(2), 0, (CONCEALED,), 2),
        _Case("overflow", start + full + _exit_row(MAX_FAILURES + 6), 0, (CONCEALED,), MAX_FAILURES + 6),
        _Case("no-exit-row", start, 0, (UNVERIFIED,), 0),
        _Case("torn-tail", start + failure + torn, 0, (CONCEALED, UNVERIFIED), 1),
        _Case("no-record", None, 0, (UNVERIFIED,), 0),
        _Case("garbage", start + b"{not json\n\xff\n[]\n" + _exit_row(), 0, (UNVERIFIED,), 0),
        _Case("wrong-type", start + _row("thread-exception", index="1") + _exit_row(), 0, (UNVERIFIED,), 0),
        _Case("hook-replaced", start + _exit_row(intact=False), 0, (UNVERIFIED,), 0),
        _Case("oversize", start + _exit_row() + b"x" * MAX_RECORD_BYTES, 0, (UNVERIFIED,), 0),
        _Case("timeout", start + failure, None, (TIMEOUT,), 1),
        _Case("failed-unrecorded", None, nonzero, (), 0),
    ]
    rng.shuffle(cases)
    return cases


def _dst_faults(script: Path, seed: int) -> str:
    cases = _dst_cases(random.Random(seed))
    assert 0 < len(cases) <= 32
    reports: list[dict[str, Any]] = []
    for case in cases:
        launch = _fake_launch(case.payload, case.exit_code)
        report = run_verifier(str(script), ("--seed", str(seed)), launch=launch)
        codes = tuple(finding["code"] for finding in report["findings"])
        assert codes == case.codes, (seed, case.name, report)
        assert report["thread_failure_count"] == case.count, (seed, case.name, report)
        assert report["exit_code"] == case.exit_code and report["ok"] == (not codes)
        assert len(report["thread_failures"]) <= min(case.count, MAX_FAILURES)
        assert (CONCEALED in codes) == (case.exit_code == 0 and case.count > 0)
        assert case.exit_code in (0, None) or not codes
        assert json.loads(canon(report)) == report
        reports.append(report)
    return canon(reports)


def _dst_real(base: Path) -> None:
    worker = base / "worker.py"
    honest = run_verifier(str(worker), ("3", "raise"))
    assert honest["exit_code"] == 3 and honest["ok"] and honest["thread_failure_count"] == 1
    assert honest["recorder"] == {"started": True, "finished": True, "hook_intact": True, "malformed_rows": 0}
    assert honest["thread_failures"] == [{
        "daemon": False, "file": str(worker), "index": 1, "line": 9,
        "message": "ledger mismatch", "thread": "checker", "type": "ValueError",
    }]
    late = run_verifier("rs_thread_dst_late", ("--token", "x"), module=True, cwd=base)
    assert late["exit_code"] == 0 and late["thread_failure_count"] == 2, late
    assert [finding["code"] for finding in late["findings"]] == [CONCEALED]
    assert [(row["thread"], row["type"], row["message"]) for row in late["thread_failures"]] == [
        ("exit-2", "SystemExit", "2"), ("late", "RuntimeError", "late"),
    ]
    assert json.loads((base / "argv.json").read_text(encoding="utf-8")) == ["--token", "x"]
    replaced = run_verifier("replaced.py", cwd=base)
    assert replaced["exit_code"] == 0 and replaced["thread_failure_count"] == 0
    assert [finding["code"] for finding in replaced["findings"]] == [UNVERIFIED]
    assert not replaced["recorder"]["hook_intact"] and replaced["recorder"]["finished"]
    slow = run_verifier(str(base / "sleep.py"), timeout=0.05)
    assert slow["exit_code"] is None and not slow["ok"]
    assert [finding["code"] for finding in slow["findings"]] == [TIMEOUT]


def _dst_cli(base: Path) -> None:
    worker = str(base / "worker.py")
    out, log = base / "reports" / "threads.json", base / "logs" / "verifier.log"
    flags = ("--json", "--strict", "--out", str(out), "--log", str(log))
    assert _capture(lambda: main((*flags, worker, "0", "raise"))) == (1, "", "")
    text = out.read_text(encoding="utf-8")
    report = json.loads(text)
    assert text == canon(report) + "\n" and not report["ok"] and report["args"] == ["0", "raise"]
    assert [finding["code"] for finding in report["findings"]] == [CONCEALED]
    logged = log.read_text(encoding="utf-8")
    assert "Exception in thread checker" in logged and "ledger mismatch" in logged
    code, output, errors = _capture(lambda: main(("--json", worker, "0", "raise")))
    assert (code, output, errors) == (0, text, "")
    code, output, errors = _capture(lambda: main(("--strict", worker, "--", "0", "pass")))
    assert (code, errors) == (0, "")
    assert output == f"target={worker} module=False exit_code=0 thread_failures=0 ok=True\n"
    args = build_parser().parse_args(("--strict", worker))
    payload = _row("start") + _failure_row(1) + _exit_row(1)
    code, output, errors = _capture(lambda: _execute(args, _fake_launch(payload, 0)))
    lines = output.splitlines()
    assert code == 1 and errors == "" and len(lines) == 3
    assert lines[0] == f"target={worker} module=False exit_code=0 thread_failures=1 ok=False"
    assert lines[1] == "thread=checker-1 type=ValueError file=/tests/verify.py line=7 message='boom'"
    assert lines[2] == f"finding={CONCEALED} detail=exit status 0 conceals 1 uncaught thread exception(s)"
    code, output, errors = _capture(lambda: _execute(args, _fake_launch(_row("start"), None)))
    assert code == 1 and errors == "" and "exit_code=timeout" in output and f"finding={TIMEOUT}" in output


def _dst_usage(base: Path) -> None:
    worker = str(base / "worker.py")
    same = str(base / "same.txt")
    rejected: list[tuple[str, ...]] = [
        (),
        (str(base / "missing.py"),),
        ("--cwd", str(base / "missing"), worker),
        ("--python", str(base / "missing-python"), worker),
        ("--out", same, "--log", same, worker),
        ("--out", worker, worker),
        ("--log", worker, worker),
        (worker, *("x" for _ in range(MAX_ARGS + 1))),
    ]
    rejected.extend(("--timeout", value, worker) for value in ("0", "-1", "nan", "inf", "3601", "soon"))
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, (argv, code, output, errors)
    assert (base / "worker.py").read_text(encoding="utf-8") == _DST_WORKER
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--module", "--timeout", "--log"))
    args = build_parser().parse_args(("verify.py",))
    assert args.target == "verify.py" and args.args == [] and not args.module
    assert args.python == sys.executable and args.cwd is None and args.log is None
    assert args.timeout == DEFAULT_TIMEOUT and args.out is None
    assert not args.json and not args.strict


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    compile(BOOTSTRAP, "<verifier-thread-failure-bootstrap>", "exec")
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        sources = (
            ("worker.py", _DST_WORKER), ("rs_thread_dst_peer.py", _DST_PEER),
            ("rs_thread_dst_late.py", _DST_LATE), ("replaced.py", _DST_REPLACED),
            ("sleep.py", _DST_SLEEP),
        )
        for name, source in sources:
            (base / name).write_text(source, encoding="utf-8")
        for seed in DST_SEEDS:
            assert _dst_faults(base / "worker.py", seed) == _dst_faults(base / "worker.py", seed)
        _dst_real(base)
        _dst_cli(base)
        _dst_usage(base)


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
import importlib
import json
import multiprocessing
import os
import pickle
import random
import re
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from io import StringIO
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from multiprocessing.reduction import ForkingPickler
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
START_METHOD = "spawn"
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 600.0
EXIT_GRACE_SECONDS = 5.0
MAX_PATHS = 16
MAX_ARGS = 16
MAX_ATTR_DEPTH = 8
MAX_MESSAGES = 4
MAX_DETAIL = 400
EXIT_FIXTURE_FAILED = 1
EXIT_UNMEASURED = 3
PASSED = "passed"
FIXTURE_FAILED = "fixture_failed"
SERIALIZATION_FAILED = "serialization_failed"
IMPORT_FAILED = "import_failed"
TIMEOUT = "timeout"
CRASHED = "crashed"
STATUS_PHASES: dict[str, tuple[str, ...]] = {
    PASSED: ("run",),
    FIXTURE_FAILED: ("run",),
    SERIALIZATION_FAILED: ("serialize",),
    IMPORT_FAILED: ("resolve", "load"),
    TIMEOUT: ("load", "run"),
    CRASHED: ("start", "load", "run"),
}
MEASURED = frozenset({PASSED, FIXTURE_FAILED})
LOADED = "loaded"
IMPORT_ERROR = "import_error"
VERDICTS = {"passed": PASSED, "failed": FIXTURE_FAILED}
KINDS = frozenset({LOADED, IMPORT_ERROR, *VERDICTS})
TEXT_FIELDS = ("target", "start_method", "status", "phase", "spawn_ready", "fixture_passed", "worker_exitcode")
DST_SEEDS = (17, 4099, 20261207)
_TARGET = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_ADDRESS = re.compile(r" at 0x[0-9A-Fa-f]+")


@dataclass(frozen=True)
class WorkerSpec:
    target: str
    paths: tuple[str, ...]
    args: tuple[Any, ...]
    timeout: float


@dataclass(frozen=True)
class Observation:
    messages: tuple[Any, ...]
    exitcode: int | None
    timed_out: bool
    start_error: str


@dataclass(frozen=True)
class Finding:
    status: str
    phase: str
    detail: str
    exitcode: int | None = None


Launch = Callable[[bytes, str, float], Observation]


def _json_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise argparse.ArgumentTypeError("must be a JSON value") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_spawn_readiness",
        description="Run a Python verifier worker in a multiprocessing spawn child and tell a "
        "target that does not serialize or import apart from a fixture that fails.",
        epilog="Imports the target in this process and runs it in a child: use it only with "
        "trusted verifier code. passed and fixture_failed mean the worker ran under spawn: the "
        "target passes unless it raises, returns False or a nonzero int, or exits nonzero. "
        "serialization_failed means the parent could not pickle the target. import_failed means "
        "the target did not import in the parent (phase resolve) or in the spawned child (phase "
        "load). timeout and crashed mean that no verdict arrived. This command exits 0 unless "
        "--strict is set; with --strict it exits 1 on a failed fixture and 3 when the worker is "
        "not spawn ready (unmeasured). A usage error exits 2. Worker stdout goes to stderr. "
        "A timeout kills the process group of the worker.",
    )
    parser.add_argument("--target", required=True, metavar="MODULE:QUALNAME", help="importable worker callable")
    parser.add_argument("--path", action="append", default=[], metavar="DIR", help="directory to put first on sys.path; repeatable")
    parser.add_argument("--arg", action="append", default=[], type=_json_value, metavar="JSON", help="positional worker argument as JSON; repeatable")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds before the worker is killed")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a failed fixture and 3 on a worker that is not spawn ready")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def make_spec(target: str, paths: Sequence[str] = (), args: Sequence[Any] = (), timeout: float = DEFAULT_TIMEOUT) -> WorkerSpec:
    if _TARGET.fullmatch(target) is None or target.count(".", target.index(":")) >= MAX_ATTR_DEPTH:
        raise ValueError(f"expected MODULE:QUALNAME with at most {MAX_ATTR_DEPTH} attributes, got {target!r}")
    if len(paths) > MAX_PATHS or len(args) > MAX_ARGS:
        raise ValueError(f"expected at most {MAX_PATHS} paths and {MAX_ARGS} worker arguments")
    for entry in paths:
        if not Path(entry).is_dir():
            raise ValueError(f"not a directory: {entry}")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"the timeout must be above 0 and at most {MAX_TIMEOUT:g} seconds")
    try:
        canon(list(args))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("worker arguments must be JSON values") from exc
    return WorkerSpec(target, tuple(str(entry) for entry in paths), tuple(args), timeout)


def _describe(exc: BaseException) -> str:
    try:
        text = f"{type(exc).__name__}: {exc}"
    except Exception:
        text = type(exc).__name__
    return _ADDRESS.sub("", " ".join(text.split()))[:MAX_DETAIL]


def _verdict(result: object) -> tuple[str, str]:
    if result is None or isinstance(result, bool):
        return ("failed" if result is False else "passed"), f"returned {result}"
    if isinstance(result, int):
        shown = str(int(result)) if abs(result) < 1 << 31 else "a large int"
        return ("passed" if result == 0 else "failed"), f"returned {shown}"
    return "passed", f"returned {type(result).__name__}"


def _run_target(target: Callable[..., object], args: Sequence[Any]) -> tuple[str, str]:
    try:
        result = target(*args)
    except SystemExit as exc:
        clean = exc.code is None or (isinstance(exc.code, int) and exc.code == 0)
        return ("passed" if clean else "failed"), _describe(exc)
    except BaseException as exc:
        return "failed", _describe(exc)
    return _verdict(result)


def _worker_entry(sender: Connection, payload: bytes, args_json: str) -> None:
    sys.dont_write_bytecode = True
    with suppress(OSError):
        os.setsid()
    with suppress(OSError):
        os.dup2(2, 1)
    try:
        target = pickle.loads(payload)
    except BaseException as exc:
        sender.send((IMPORT_ERROR, _describe(exc)))
        return
    sender.send((LOADED, ""))
    sender.send(_run_target(target, json.loads(args_json)))


def _message(raw: Any) -> tuple[str, str] | None:
    if type(raw) is not tuple or len(raw) != 2 or not all(type(part) is str for part in raw):
        return None
    return (raw[0], raw[1][:MAX_DETAIL]) if raw[0] in KINDS else None


def _collect(receiver: Connection, timeout: float) -> tuple[tuple[Any, ...], bool]:
    deadline = time.monotonic() + timeout
    messages: list[Any] = []
    for _ in range(MAX_MESSAGES):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not receiver.poll(remaining):
            return tuple(messages), True
        try:
            raw = receiver.recv()
        except (EOFError, OSError, pickle.UnpicklingError):
            break
        messages.append(raw)
        message = _message(raw)
        if message is None or message[0] != LOADED:
            break
    return tuple(messages), False


def _stop(process: BaseProcess) -> None:
    if process.is_alive():
        pid = process.pid
        assert pid is not None and pid > 1
        with suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
        process.kill()
    process.join(EXIT_GRACE_SECONDS)


def spawn_launch(payload: bytes, args_json: str, timeout: float) -> Observation:
    assert payload and 0 < timeout <= MAX_TIMEOUT
    context = multiprocessing.get_context(START_METHOD)
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_worker_entry, args=(sender, payload, args_json))
    with receiver:
        try:
            with sender:
                process.start()
        except OSError as exc:
            return Observation((), None, False, _describe(exc))
        try:
            messages, timed_out = _collect(receiver, timeout)
            if not timed_out:
                process.join(EXIT_GRACE_SECONDS)
        finally:
            _stop(process)
    return Observation(messages, process.exitcode, timed_out, "")


def classify(observation: Observation) -> Finding:
    code = observation.exitcode
    if observation.start_error:
        return Finding(CRASHED, "start", observation.start_error[:MAX_DETAIL])
    loaded = False
    for raw in observation.messages[:MAX_MESSAGES]:
        phase = "run" if loaded else "load"
        message = _message(raw)
        if message is None:
            return Finding(CRASHED, phase, "the worker sent a malformed message", code)
        kind, detail = message
        if kind == LOADED and not loaded:
            loaded = True
        elif kind == IMPORT_ERROR and not loaded:
            return Finding(IMPORT_FAILED, "load", detail, code)
        elif kind in VERDICTS and loaded:
            return Finding(VERDICTS[kind], "run", detail, code)
        else:
            return Finding(CRASHED, phase, f"the worker sent {kind} out of order", code)
    phase = "run" if loaded else "load"
    if observation.timed_out:
        return Finding(TIMEOUT, phase, "the worker gave no verdict before the timeout", code)
    return Finding(CRASHED, phase, f"the worker ended without a verdict (exit code {code})", code)


@contextmanager
def _import_scope(paths: Sequence[str]) -> Iterator[None]:
    assert len(paths) <= MAX_PATHS
    roots = tuple(Path(entry).resolve() for entry in paths)
    saved_path, saved_modules = list(sys.path), set(sys.modules)
    saved_bytecode = sys.dont_write_bytecode
    sys.path[:0] = [str(root) for root in roots]
    sys.dont_write_bytecode = True
    importlib.invalidate_caches()
    try:
        yield
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_bytecode
        for name in sorted(set(sys.modules) - saved_modules):
            origin = getattr(sys.modules.get(name), "__file__", None)
            if isinstance(origin, str) and any(Path(origin).resolve().is_relative_to(root) for root in roots):
                del sys.modules[name]
        importlib.invalidate_caches()


def _examine(spec: WorkerSpec, launch: Launch) -> Finding:
    module, _, qualname = spec.target.partition(":")
    try:
        with redirect_stdout(sys.stderr):
            target: Any = importlib.import_module(module)
            for name in qualname.split(".")[:MAX_ATTR_DEPTH]:
                target = getattr(target, name)
    except (Exception, SystemExit) as exc:
        return Finding(IMPORT_FAILED, "resolve", _describe(exc))
    if not callable(target):
        raise ValueError(f"target is not callable: {spec.target}")
    try:
        payload = bytes(ForkingPickler.dumps(target))
    except Exception as exc:
        return Finding(SERIALIZATION_FAILED, "serialize", _describe(exc))
    observation = launch(payload, canon(list(spec.args)), spec.timeout)
    assert isinstance(observation, Observation)
    return classify(observation)


def build_report(spec: WorkerSpec, finding: Finding) -> dict[str, Any]:
    assert finding.phase in STATUS_PHASES[finding.status], finding
    assert finding.exitcode is None or type(finding.exitcode) is int
    ready = finding.status in MEASURED
    return {
        "schema": SCHEMA,
        "start_method": START_METHOD,
        "target": spec.target,
        "paths": list(spec.paths),
        "args": list(spec.args),
        "timeout_seconds": spec.timeout,
        "status": finding.status,
        "phase": finding.phase,
        "spawn_ready": ready,
        "fixture_passed": finding.status == PASSED if ready else None,
        "worker_exitcode": finding.exitcode,
        "detail": finding.detail,
    }


def probe(spec: WorkerSpec, launch: Launch = spawn_launch) -> dict[str, Any]:
    assert isinstance(spec, WorkerSpec)
    with _import_scope(spec.paths):
        finding = _examine(spec, launch)
    return build_report(spec, finding)


def exit_code(report: Mapping[str, Any], strict: bool) -> int:
    if not strict or report["status"] == PASSED:
        return 0
    return EXIT_FIXTURE_FAILED if report["spawn_ready"] else EXIT_UNMEASURED


def format_text(report: Mapping[str, Any]) -> str:
    head = " ".join(f"{key}={report[key]}" for key in TEXT_FIELDS)
    return f"{head}\ndetail={report['detail']}"


def _execute(args: argparse.Namespace, launch: Launch) -> int:
    spec = make_spec(args.target, args.path, args.arg, args.timeout)
    report = probe(spec, launch)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return exit_code(report, args.strict)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, spawn_launch)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


_DST_WORKER = """\
import threading

def check(expected, actual):
    assert expected == actual, "ledger mismatch"
    return 0

def _retry(function):
    def attempt(*args):
        return function(*args)
    return attempt

class Suite:
    def __init__(self):
        self.lock = threading.Lock()
    def run(self):
        return 0
    @staticmethod
    def static():
        return True

inline = lambda: 0
wrapped = _retry(check)
bound = Suite().run
LIMIT = 3
"""
_DST_ONCE = """\
import os

os.close(os.open(__file__ + ".lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY))

def check():
    return 0
"""
_DST_MOVED = """\
import sys

def check():
    return 0

check.__module__ = "rs_spawn_dst_alias"
sys.modules["rs_spawn_dst_alias"] = sys.modules[__name__]
"""
_DST_BROKEN = "raise SystemExit(4)\n"
_DST_CHECK = "rs_spawn_dst_worker:check"


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _fake_launch(observation: Observation) -> Launch:
    def launch(payload: bytes, args_json: str, timeout: float) -> Observation:
        assert pickle.loads(payload) is json.dumps and json.loads(args_json) == [[1, 2]]
        assert 0 < timeout <= MAX_TIMEOUT
        return observation

    return launch


def _forbidden(payload: bytes, args_json: str, timeout: float) -> Observation:
    raise AssertionError("the worker must not start")


def _dst_probe(spec: WorkerSpec, launch: Launch = spawn_launch) -> dict[str, Any]:
    saved_path, saved_bytecode = list(sys.path), sys.dont_write_bytecode
    report = probe(spec, launch)
    assert sys.path == saved_path and sys.dont_write_bytecode == saved_bytecode
    assert not any(name.startswith("rs_spawn_dst_") for name in sys.modules)
    assert json.loads(canon(report)) == report
    assert report["phase"] in STATUS_PHASES[report["status"]]
    assert report["spawn_ready"] == (report["status"] in MEASURED) == (report["fixture_passed"] is not None)
    assert report["fixture_passed"] in (None, report["status"] == PASSED)
    assert exit_code(report, False) == 0
    assert exit_code(report, True) == {PASSED: 0, FIXTURE_FAILED: 1}.get(report["status"], 3)
    return report


def _dst_cases(rng: random.Random) -> list[tuple[str, Observation, str, str]]:
    loaded, verdict = (LOADED, ""), ("passed", "returned 0")
    code, cut = rng.randrange(1, 126), rng.randrange(0, 2)
    garbage = rng.choice((7, None, ["passed", "x"], ("passed",), ("passed", 3), ("done", ""), (LOADED, "", "")))
    failed = ("failed", "AssertionError: ledger mismatch")
    missing = (IMPORT_ERROR, "ModuleNotFoundError: No module named 'verify'")
    cases = [
        ("passed", Observation((loaded, verdict), 0, False, ""), PASSED, "run"),
        ("passed-dirty-exit", Observation((loaded, verdict), code, False, ""), PASSED, "run"),
        ("fixture-failed", Observation((loaded, failed), 0, False, ""), FIXTURE_FAILED, "run"),
        ("child-import", Observation((missing,), 0, False, ""), IMPORT_FAILED, "load"),
        ("start-error", Observation((), None, False, "OSError: [Errno 11] try again"), CRASHED, "start"),
        ("bootstrap-crash", Observation((), code, False, ""), CRASHED, "load"),
        ("killed-in-run", Observation((loaded,), -9, False, ""), CRASHED, "run"),
        ("truncated", Observation((loaded, verdict)[:cut], code, False, ""), CRASHED, ("load", "run")[cut]),
        ("timeout-load", Observation((), -9, True, ""), TIMEOUT, "load"),
        ("timeout-run", Observation((loaded,), -9, True, ""), TIMEOUT, "run"),
        ("verdict-before-load", Observation((verdict,), 0, False, ""), CRASHED, "load"),
        ("import-error-after-load", Observation((loaded, missing), 0, False, ""), CRASHED, "run"),
        ("loaded-twice", Observation((loaded, loaded, verdict), 0, False, ""), CRASHED, "run"),
        ("garbage", Observation((loaded, garbage), 0, False, ""), CRASHED, "run"),
        ("garbage-first", Observation((garbage, loaded, verdict), 0, False, ""), CRASHED, "load"),
    ]
    rng.shuffle(cases)
    return cases


def _dst_faults(seed: int) -> str:
    cases = _dst_cases(random.Random(seed))
    assert 0 < len(cases) <= 32
    spec = make_spec("json:dumps", (), ([1, 2],))
    reports: list[dict[str, Any]] = []
    for name, observation, status, phase in cases:
        report = _dst_probe(spec, _fake_launch(observation))
        assert (report["status"], report["phase"]) == (status, phase), (seed, name, report)
        assert report["worker_exitcode"] == observation.exitcode, (seed, name, report)
        clean = observation.messages[:2] == ((LOADED, ""), ("passed", "returned 0"))
        assert (report["status"] == PASSED) == clean, (seed, name, report)
        reports.append(report)
    return canon(reports)


def _dst_parent(base: Path) -> None:
    paths = (str(base),)
    for name in ("inline", "wrapped", "bound"):
        spec = make_spec(f"rs_spawn_dst_worker:{name}", paths)
        report = _dst_probe(spec, _forbidden)
        assert (report["status"], report["phase"]) == (SERIALIZATION_FAILED, "serialize"), report
        assert report["detail"] and " at 0x" not in report["detail"], report
        assert report["worker_exitcode"] is None
        assert canon(report) == canon(_dst_probe(spec, _forbidden))
    unresolved = {"worker:missing": "AttributeError", "absent:check": "ModuleNotFoundError", "broken:check": "SystemExit: 4"}
    for target, prefix in unresolved.items():
        report = _dst_probe(make_spec(f"rs_spawn_dst_{target}", paths), _forbidden)
        assert (report["status"], report["phase"]) == (IMPORT_FAILED, "resolve"), report
        assert report["detail"].startswith(prefix), report
    returned = [_run_target(lambda item: item, [value])[0] for value in (None, True, 0, {"a": 1}, False, 7, -1)]
    exits = [_run_target(sys.exit, [value])[0] for value in (None, 0, 2, "stop")]
    with _import_scope(paths):
        module = importlib.import_module("rs_spawn_dst_worker")
        raised = _run_target(module.check, [1, 2])
        static = _run_target(module.Suite.static, [])
    assert returned == ["passed"] * 4 + ["failed"] * 3 and static == ("passed", "returned True")
    assert exits == ["passed", "passed", "failed", "failed"]
    assert raised == ("failed", "AssertionError: ledger mismatch")
    assert _verdict(1 << 5000) == ("failed", "returned a large int")
    assert "rs_spawn_dst_worker" not in sys.modules


def _dst_real(base: Path) -> None:
    paths = (str(base),)
    passed = _dst_probe(make_spec("rs_spawn_dst_worker:Suite.static", paths))
    assert (passed["status"], passed["phase"], passed["detail"]) == (PASSED, "run", "returned True")
    assert passed["worker_exitcode"] == 0 and passed["fixture_passed"] is True
    once = _dst_probe(make_spec("rs_spawn_dst_once:check", paths))
    assert (once["status"], once["phase"]) == (IMPORT_FAILED, "load"), once
    assert once["detail"].startswith("FileExistsError") and once["fixture_passed"] is None
    moved = _dst_probe(make_spec("rs_spawn_dst_moved:check", paths))
    assert (moved["status"], moved["phase"]) == (IMPORT_FAILED, "load"), moved
    assert moved["detail"] == "ModuleNotFoundError: No module named 'rs_spawn_dst_alias'"
    slow = _dst_probe(make_spec("time:sleep", paths, (60,), 0.05))
    assert slow["status"] == TIMEOUT and slow["phase"] in ("load", "run"), slow
    assert slow["worker_exitcode"] == -signal.SIGKILL and not slow["spawn_ready"]


def _dst_cli(base: Path) -> None:
    out = base / "reports" / "spawn.json"
    common = ("--path", str(base), "--target", _DST_CHECK, "--arg", "3")
    flags = (*common, "--arg", "3", "--json", "--strict", "--out", str(out))
    assert _capture(lambda: main(flags)) == (0, "", "")
    text = out.read_text(encoding="utf-8")
    report = json.loads(text)
    assert text == canon(report) + "\n" and report["status"] == PASSED and report["args"] == [3, 3]
    assert report["paths"] == [str(base)] and report["timeout_seconds"] == DEFAULT_TIMEOUT
    code, output, errors = _capture(lambda: main((*common, "--arg=-4", "--strict")))
    assert (code, errors) == (EXIT_FIXTURE_FAILED, ""), (code, output, errors)
    assert output == (
        f"target={_DST_CHECK} start_method=spawn status=fixture_failed phase=run "
        "spawn_ready=True fixture_passed=False worker_exitcode=0\n"
        "detail=AssertionError: ledger mismatch\n"
    )
    args = build_parser().parse_args(("--target", "json:dumps", "--arg", "[1, 2]", "--strict"))
    lost = _fake_launch(Observation((), 1, False, ""))
    code, output, errors = _capture(lambda: _execute(args, lost))
    assert code == EXIT_UNMEASURED and errors == "" and "status=crashed phase=load" in output
    assert output.endswith("detail=the worker ended without a verdict (exit code 1)\n")
    args.strict = False
    assert _capture(lambda: _execute(args, lost))[0] == 0


def _dst_usage(base: Path) -> None:
    ok = ("--path", str(base), "--target", _DST_CHECK)
    rejected: list[tuple[str, ...]] = [
        (),
        ("--target",),
        ("--target", "rs_spawn_dst_worker"),
        ("--target", "rs_spawn_dst_worker:check:again"),
        ("--target", "rs_spawn_dst_worker:" + ".".join("a" * (MAX_ATTR_DEPTH + 1))),
        ("--path", str(base / "missing"), "--target", _DST_CHECK),
        ("--path", str(base), "--target", "rs_spawn_dst_worker:LIMIT"),
        (*ok, "--arg", "{bad"),
        (*ok, "--arg", "NaN"),
        (*ok, *(part for _ in range(MAX_ARGS + 1) for part in ("--arg", "1"))),
        (*(part for _ in range(MAX_PATHS + 1) for part in ("--path", str(base))), "--target", _DST_CHECK),
    ]
    rejected.extend((*ok, "--timeout", value) for value in ("0", "-1", "nan", "inf", "601", "soon"))
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, (argv, code, output, errors)
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--target", "--path", "--arg", "--timeout"))
    args = build_parser().parse_args(("--target", "verify:run"))
    assert (args.target, args.path, args.arg, args.out) == ("verify:run", [], [], None)
    assert args.timeout == DEFAULT_TIMEOUT and not args.json and not args.strict


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    sources = {"worker": _DST_WORKER, "once": _DST_ONCE, "moved": _DST_MOVED, "broken": _DST_BROKEN}
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        for name, source in sources.items():
            (base / f"rs_spawn_dst_{name}.py").write_text(source, encoding="utf-8")
        for seed in DST_SEEDS:
            assert _dst_faults(seed) == _dst_faults(seed)
        for scenario in (_dst_parent, _dst_real, _dst_cli, _dst_usage):
            scenario(base)
        assert not (base / "__pycache__").exists()


if __name__ == "__main__":
    raise SystemExit(main())

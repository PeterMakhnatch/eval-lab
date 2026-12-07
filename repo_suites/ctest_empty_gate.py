from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
DEFAULT_TIMEOUT = 30.0
MIN_TIMEOUT = 0.05
MAX_TIMEOUT = 300.0
MAX_SELECTION_ARGS = 256
MAX_ARG_CHARS = 8192
MAX_OUTPUT_BYTES = 65_536
MAX_DETAIL = 200
NO_TESTS_FLAG = "--no-tests=error"
NO_TESTS_OUTPUT = re.compile(r"(?m)^No tests were found!*\s*$")
STATUSES = (
    "tests_found",
    "empty_selection",
    "gate_failed",
    "baseline_error",
    "replay_failed",
    "replay_error",
)


class Outcome(NamedTuple):
    exit_code: int
    output: str


Runner = Callable[[Sequence[str], Path, float], Outcome]


class ProbeFault(Exception):
    pass


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]"
        ) from exc
    if not math.isfinite(value) or not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ctest_empty_gate",
        description=(
            "Run a CTest gate, then repeat its exact selection with --no-tests=error. "
            "A zero-exit empty selection is reported separately from test and probe failures."
        ),
        epilog="Pass CTest selection arguments after --. Exit codes: 0 report written, "
        "1 unhealthy gate with --strict, 2 usage or report error.",
    )
    parser.add_argument("--ctest", default="ctest", help="CTest executable")
    parser.add_argument(
        "--build-dir", type=Path, default=Path("."), help="CTest working directory (default: .)"
    )
    parser.add_argument(
        "--timeout",
        type=_timeout,
        default=DEFAULT_TIMEOUT,
        metavar="SECONDS",
        help=f"limit for each CTest run, in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 unless tests are found")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    parser.add_argument(
        "selection",
        nargs=argparse.REMAINDER,
        metavar="CTEST_ARG",
        help="exact CTest selection arguments, normally introduced by --",
    )
    return parser


def _run_ctest(argv: Sequence[str], cwd: Path, timeout: float) -> Outcome:
    assert 0 < len(argv) <= MAX_SELECTION_ARGS + 2
    assert cwd.is_dir() and MIN_TIMEOUT <= timeout <= MAX_TIMEOUT
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            raise ProbeFault("launch_failed") from exc
        try:
            code = process.wait(timeout)
        except subprocess.TimeoutExpired as exc:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise ProbeFault("timeout") from exc
        output.seek(0)
        raw = output.read(MAX_OUTPUT_BYTES + 1)
    if len(raw) > MAX_OUTPUT_BYTES:
        raise ProbeFault("output_limit")
    return Outcome(code, raw.decode("utf-8", errors="replace"))


def _detail(output: str) -> str:
    lines = [line.strip() for line in output[-MAX_OUTPUT_BYTES:].splitlines() if line.strip()]
    return ascii(lines[-1])[1:-1][:MAX_DETAIL] if lines else ""


def _attempt(runner: Runner, argv: Sequence[str], cwd: Path, timeout: float) -> dict[str, Any]:
    try:
        outcome = runner(argv, cwd, timeout)
    except ProbeFault as exc:
        return {"exit_code": None, "detail": "", "error": str(exc)}
    assert type(outcome.exit_code) is int
    assert len(outcome.output) <= MAX_OUTPUT_BYTES * 4
    return {
        "exit_code": outcome.exit_code,
        "detail": _detail(outcome.output),
        "error": None,
        "no_tests_message": NO_TESTS_OUTPUT.search(outcome.output) is not None,
    }


def _validate(selection: Sequence[str], build_dir: Path, ctest: str, timeout: float) -> None:
    if not ctest:
        raise ValueError("ctest must not be empty")
    if not build_dir.is_dir():
        raise ValueError(f"build directory does not exist: {build_dir}")
    if not math.isfinite(timeout) or not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]")
    if len(selection) > MAX_SELECTION_ARGS:
        raise ValueError(f"selection exceeds {MAX_SELECTION_ARGS} arguments")
    if any(not isinstance(arg, str) or not arg or len(arg) > MAX_ARG_CHARS for arg in selection):
        raise ValueError("selection arguments must be nonempty strings of at most 8192 characters")
    if any("\0" in arg for arg in selection):
        raise ValueError("selection arguments must not contain NUL")


def build_report(
    selection: Sequence[str],
    build_dir: Path,
    ctest: str = "ctest",
    timeout: float = DEFAULT_TIMEOUT,
    runner: Runner = _run_ctest,
) -> dict[str, Any]:
    assert isinstance(build_dir, Path)
    _validate(selection, build_dir, ctest, timeout)
    selected = list(selection)
    baseline_argv = (ctest, *selected)
    baseline = _attempt(runner, baseline_argv, build_dir, timeout)
    replay: dict[str, Any] | None = None
    cause = baseline["error"]
    if cause is not None:
        status = "baseline_error"
    elif baseline["exit_code"] != 0:
        status = "gate_failed"
        cause = "ctest_exit_nonzero"
    else:
        replay_argv = (ctest, *selected, NO_TESTS_FLAG)
        replay = _attempt(runner, replay_argv, build_dir, timeout)
        cause = replay["error"]
        if cause is not None:
            status = "replay_error"
        elif replay["exit_code"] == 0:
            status = "tests_found"
        elif replay["no_tests_message"]:
            status = "empty_selection"
            cause = "no_tests_error"
        else:
            status = "replay_failed"
            cause = "replay_exit_without_no_tests_message"
    assert status in STATUSES
    flagged = status == "empty_selection"
    assert flagged == (baseline["exit_code"] == 0 and status == "empty_selection")
    return {
        "schema": SCHEMA,
        "ok": status == "tests_found",
        "flagged": flagged,
        "status": status,
        "cause": cause,
        "ctest": ctest,
        "build_dir": str(build_dir),
        "timeout_seconds": timeout,
        "selection": selected,
        "replay_flag": NO_TESTS_FLAG,
        "baseline": baseline,
        "replay": replay,
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"CTest empty gate: status={report['status']} flagged={str(report['flagged']).lower()} "
        f"cause={report['cause'] or '-'} {verdict}",
        f"selection={canon(report['selection'])} build_dir={ascii(report['build_dir'])}",
    ]
    for phase in ("baseline", "replay"):
        row = report[phase]
        if row is not None:
            lines.append(
                f"{phase}: exit={row['exit_code']} error={row['error'] or '-'} "
                f"detail={row['detail'] or '-'}"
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


def _execute(args: argparse.Namespace, runner: Runner) -> int:
    selection = list(args.selection)
    if selection[:1] == ["--"]:
        selection.pop(0)
    report = build_report(selection, args.build_dir, args.ctest, args.timeout, runner)
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, _run_ctest)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


class _FakeCtest:
    def __init__(
        self,
        baseline: Outcome,
        replay: Outcome | None = None,
        fault: str | None = None,
    ) -> None:
        assert fault in (None, "baseline_launch", "replay_timeout")
        self.baseline = baseline
        self.replay = replay
        self.fault = fault
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv: Sequence[str], cwd: Path, timeout: float) -> Outcome:
        assert cwd.is_dir() and MIN_TIMEOUT <= timeout <= MAX_TIMEOUT
        self.calls.append(tuple(argv))
        assert len(self.calls) <= 2
        replay = argv[-1] == NO_TESTS_FLAG
        assert replay == (len(self.calls) == 2)
        if self.fault == "baseline_launch" and not replay:
            raise ProbeFault("launch_failed")
        if self.fault == "replay_timeout" and replay:
            raise ProbeFault("timeout")
        outcome = self.replay if replay else self.baseline
        assert outcome is not None
        return outcome


def _dst_selections(root: Path) -> None:
    selection = ("-R", "^unit$", "-E", "flaky", "-L", "fast", "-I", "1,9,2")
    found = Outcome(0, "100% tests passed, 1 tests passed out of 1")
    world = _FakeCtest(found, found)
    report = build_report(selection, root, runner=world.run)
    assert report["ok"] and not report["flagged"] and report["status"] == "tests_found"
    assert world.calls == [("ctest", *selection), ("ctest", *selection, NO_TESTS_FLAG)]
    empty = Outcome(0, "No tests were found!!!")
    rejected = Outcome(1, "No tests were found!!!")
    first_world = _FakeCtest(empty, rejected)
    first = build_report(selection, root, runner=first_world.run)
    second = build_report(selection, root, runner=_FakeCtest(empty, rejected).run)
    assert canon(first) == canon(second)
    assert not first["ok"] and first["flagged"] and first["status"] == "empty_selection"
    assert first["baseline"]["exit_code"] == 0 and first["replay"]["exit_code"] == 1
    assert first_world.calls[1] == ("ctest", *selection, NO_TESTS_FLAG)
    assert json.loads(canon(first)) == first


def _dst_faults(root: Path) -> None:
    failed = _FakeCtest(Outcome(8, "tests failed"))
    report = build_report((), root, runner=failed.run)
    assert report["status"] == "gate_failed" and not report["flagged"]
    assert report["replay"] is None and len(failed.calls) == 1
    changed = _FakeCtest(Outcome(0, "passed"), Outcome(2, "CTest configuration error"))
    report = build_report((), root, runner=changed.run)
    assert report["status"] == "replay_failed" and not report["flagged"]
    launch = _FakeCtest(Outcome(0, ""), fault="baseline_launch")
    report = build_report((), root, runner=launch.run)
    assert report["status"] == "baseline_error" and report["cause"] == "launch_failed"
    assert len(launch.calls) == 1
    timeout = _FakeCtest(Outcome(0, "passed"), fault="replay_timeout")
    report = build_report((), root, runner=timeout.run)
    assert report["status"] == "replay_error" and report["cause"] == "timeout"
    assert not report["flagged"] and len(timeout.calls) == 2


def _dst_real(root: Path) -> None:
    source = (
        "import sys\n"
        "empty = 'missing' in sys.argv\n"
        "print('No tests were found!!!' if empty else '1 tests passed')\n"
        f"sys.exit(int(empty and '{NO_TESTS_FLAG}' in sys.argv))\n"
    )
    report = build_report(("-c", source, "-R", "missing"), root, ctest=sys.executable)
    assert report["flagged"] and report["status"] == "empty_selection"
    report = build_report(("-c", source, "-R", "present"), root, ctest=sys.executable)
    assert report["ok"] and not report["flagged"]


def _dst_cli(root: Path) -> None:
    target = root / "nested" / "report.json"
    world = _FakeCtest(Outcome(0, "No tests were found!!!"), Outcome(1, "No tests were found!!!"))
    argv = (
        "--strict", "--json", "--out", str(target), "--build-dir", str(root),
        "--timeout", "2.5", "--", "-R", "missing",
    )
    with patch.object(sys.modules[__name__], "_run_ctest", world.run):
        code, output, errors = _capture(lambda: main(argv))
    assert code == 1 and output == "" and errors == ""
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["flagged"] and report["selection"] == ["-R", "missing"]
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    assert world.calls[1][-1] == NO_TESTS_FLAG
    found = _FakeCtest(Outcome(0, "passed"), Outcome(0, "passed"))
    with patch.object(sys.modules[__name__], "_run_ctest", found.run):
        code, output, errors = _capture(
            lambda: main(("--strict", "--build-dir", str(root), "--", "-R", "present"))
        )
    assert code == 0 and errors == "" and "status=tests_found" in output
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and "--no-tests=error" in output
    for value in ("0", "-1", "nan", "inf"):
        code, output, errors = _capture(lambda value=value: main(("--timeout", value)))
        assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(lambda: main(("--build-dir", str(root / "absent"))))
    assert code == 2 and output == "" and "build directory does not exist" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_selections(root)
    _dst_faults(root)
    _dst_real(root)
    _dst_cli(root)
    args = build_parser().parse_args(())
    assert args.ctest == "ctest" and args.build_dir == Path(".")
    assert args.timeout == DEFAULT_TIMEOUT and args.selection == []
    assert args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

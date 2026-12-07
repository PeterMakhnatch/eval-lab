from __future__ import annotations

import argparse
import json
import math
import os
import random
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
DEFAULT_COMPILER = "cc"
DEFAULT_FLAGS = ("-fsanitize=signed-integer-overflow",)
DEFAULT_TIMEOUT = 2.0
MAX_TIMEOUT = 10.0
MAX_FLAGS = 32
MAX_FLAG_CHARS = 256
MAX_OUTPUT_BYTES = 64 * 1024
MAX_OUTPUT_LINES = 128
MAX_DIAGNOSTIC_CHARS = 1024
SOURCE_NAME = "ubsan_canary.c"
BINARY_NAME = "ubsan_canary"
ZERO_EXIT = "ubsan-diagnostic-zero-exit"
NOT_DIAGNOSED = "signed-overflow-not-diagnosed"
RECOVERY = (
    "add -fno-sanitize-recover=signed-integer-overflow to the verifier flags "
    "or set UBSAN_OPTIONS=halt_on_error=1 for the gate"
)
CANARY_SOURCE = """int main(void) {
    volatile int value = 2147483647;
    volatile int overflowed = value + 1;
    return overflowed == 0;
}
"""
DIAGNOSTIC = (
    "ubsan_canary.c:3:32: runtime error: signed integer overflow: "
    "2147483647 + 1 cannot be represented in type 'int'"
)
DST_SEED = 20261207
Runner = Callable[..., subprocess.CompletedProcess[bytes]]
Response = subprocess.CompletedProcess[bytes] | Exception


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 10]") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 10]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_ubsan_recovery",
        description="Compile and run a signed-overflow canary with the verifier's sanitizer flags.",
        epilog=(
            "A UBSan signed-overflow diagnostic with gate exit status zero is a finding. "
            "Ambient UBSAN_OPTIONS is removed unless --ubsan-options is supplied. "
            "Exit codes: 0 report written, 1 finding with --strict, 2 usage or probe error."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--compiler", default=DEFAULT_COMPILER, help="C compiler executable (default: cc)")
    parser.add_argument(
        "--flag",
        dest="flags",
        action="append",
        metavar="FLAG",
        help="verifier compiler flag; repeat for each flag (default: -fsanitize=signed-integer-overflow)",
    )
    parser.add_argument(
        "--ubsan-options",
        help="set UBSAN_OPTIONS for the canary gate instead of removing the ambient value",
    )
    parser.add_argument(
        "--timeout",
        type=_timeout,
        default=DEFAULT_TIMEOUT,
        help="seconds allowed for each compiler and gate process (default: 2)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a recovery finding")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _checked_flags(flags: Sequence[str] | None) -> tuple[str, ...]:
    selected = DEFAULT_FLAGS if flags is None else tuple(flags)
    if not 0 < len(selected) <= MAX_FLAGS:
        raise ValueError(f"expected 1 to {MAX_FLAGS} compiler flags")
    for flag in selected:
        if not flag or len(flag) > MAX_FLAG_CHARS or "\0" in flag:
            raise ValueError("compiler flags must be nonempty and at most 256 characters")
    return selected


def _environment(ubsan_options: str | None) -> dict[str, str]:
    if ubsan_options is not None and (len(ubsan_options) > 1024 or "\0" in ubsan_options):
        raise ValueError("UBSAN_OPTIONS must be at most 1024 characters and contain no NUL")
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env.pop("UBSAN_OPTIONS", None)
    if ubsan_options is not None:
        env["UBSAN_OPTIONS"] = ubsan_options
    return env


def _invoke(
    runner: Runner,
    argv: Sequence[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    stage: str,
) -> subprocess.CompletedProcess[bytes]:
    try:
        done = runner(
            list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{stage} timed out after {timeout} seconds") from exc
    except OSError as exc:
        raise ValueError(f"could not start {stage}: {exc.strerror or exc}") from exc
    assert type(done.returncode) is int
    assert isinstance(done.stdout, bytes) and isinstance(done.stderr, bytes)
    return done


def _error_output(done: subprocess.CompletedProcess[bytes]) -> str:
    for data in (done.stderr, done.stdout):
        text = data[:MAX_OUTPUT_BYTES].decode("utf-8", "replace").strip()
        if text:
            return " ".join(text.split())[:MAX_DIAGNOSTIC_CHARS]
    return "no compiler output"


def _signed_overflow_diagnostic(done: subprocess.CompletedProcess[bytes]) -> str | None:
    for data in (done.stderr, done.stdout):
        text = data[:MAX_OUTPUT_BYTES].decode("utf-8", "replace")
        lines = text.splitlines()
        for line in lines[:MAX_OUTPUT_LINES]:
            if "runtime error:" in line and "signed integer overflow" in line:
                return line.strip()[:MAX_DIAGNOSTIC_CHARS]
    return None


def _probe(
    workspace: Path,
    compiler: str,
    flags: tuple[str, ...],
    ubsan_options: str | None,
    timeout: float,
    runner: Runner,
) -> dict[str, Any]:
    (workspace / SOURCE_NAME).write_text(CANARY_SOURCE, encoding="ascii", newline="\n")
    env = _environment(ubsan_options)
    compile_argv = [compiler, "-std=c99", "-O0", *flags, SOURCE_NAME, "-o", BINARY_NAME]
    compiled = _invoke(runner, compile_argv, workspace, env, timeout, "canary compilation")
    if compiled.returncode != 0:
        detail = _error_output(compiled)
        raise ValueError(f"canary compilation exited {compiled.returncode}: {detail}")
    gate_argv = [f"./{BINARY_NAME}"]
    gate = _invoke(runner, gate_argv, workspace, env, timeout, "canary gate")
    diagnostic = _signed_overflow_diagnostic(gate)
    finding = None
    if diagnostic is None:
        finding = NOT_DIAGNOSED
    elif gate.returncode == 0:
        finding = ZERO_EXIT
    report = {
        "schema": SCHEMA,
        "compiler": compiler,
        "sanitizer_flags": list(flags),
        "ubsan_options": ubsan_options,
        "compile_exit_status": compiled.returncode,
        "gate_exit_status": gate.returncode,
        "ubsan_signed_overflow": diagnostic is not None,
        "diagnostic": diagnostic,
        "finding": finding,
        "recovery": RECOVERY if finding == ZERO_EXIT else None,
        "ok": finding is None,
    }
    assert report["ok"] == (diagnostic is not None and gate.returncode != 0)
    assert (finding == ZERO_EXIT) == (diagnostic is not None and gate.returncode == 0)
    return report


def build_report(
    compiler: str = DEFAULT_COMPILER,
    flags: Sequence[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    ubsan_options: str | None = None,
    *,
    root: Path | None = None,
    runner: Runner | None = None,
) -> dict[str, Any]:
    if not compiler or len(compiler) > MAX_FLAG_CHARS or "\0" in compiler:
        raise ValueError("compiler must be nonempty and at most 256 characters")
    if not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be a finite number in (0, {MAX_TIMEOUT:g}]")
    selected = _checked_flags(flags)
    if root is not None:
        assert isinstance(root, Path)
        if not root.is_dir():
            raise ValueError(f"probe parent is not a directory: {root}")
    selected_runner = subprocess.run if runner is None else runner
    with tempfile.TemporaryDirectory(prefix="rs-ubsan-recovery-", dir=root) as raw:
        report = _probe(Path(raw), compiler, selected, ubsan_options, timeout, selected_runner)
    assert report["schema"] == SCHEMA and report["compile_exit_status"] == 0
    return report


def format_text(report: dict[str, Any]) -> str:
    status = report["gate_exit_status"]
    if report["ok"]:
        lines = [f"PASS: UBSan signed-overflow diagnostic terminates the gate (exit status {status})."]
    elif report["finding"] == ZERO_EXIT:
        lines = [f"FAIL: UBSan reported signed integer overflow but the gate exited {status}."]
    else:
        lines = [f"FAIL: signed-overflow canary produced no UBSan diagnostic (gate exit status {status})."]
    if report["diagnostic"] is not None:
        lines.append(f"Diagnostic: {report['diagnostic']}")
    if report["recovery"] is not None:
        lines.append(f"Recovery: {report['recovery']}.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.compiler, args.flags, args.timeout, args.ubsan_options)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _done(status: int, diagnostic: str = "", stream: str = "stderr") -> subprocess.CompletedProcess[bytes]:
    assert stream in ("stdout", "stderr")
    data = (diagnostic + "\n").encode("utf-8") if diagnostic else b""
    return subprocess.CompletedProcess(
        [], status, stdout=data if stream == "stdout" else b"", stderr=data if stream == "stderr" else b""
    )


def _fake_runner(responses: Sequence[Response], calls: list[tuple[list[str], dict[str, Any]]]) -> Runner:
    assert 0 < len(responses) <= 2

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        index = len(calls)
        assert index < len(responses)
        calls.append((list(argv), dict(kwargs)))
        response = responses[index]
        if isinstance(response, Exception):
            raise response
        return response

    return run


def _simulated_report(root: Path, responses: Sequence[Response], **kwargs: Any) -> dict[str, Any]:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    report = build_report(root=root, runner=_fake_runner(responses, calls), **kwargs)
    assert len(calls) == len(responses) == 2
    compile_argv, compile_kwargs = calls[0]
    gate_argv, gate_kwargs = calls[1]
    assert compile_argv[:3] == [kwargs.get("compiler", DEFAULT_COMPILER), "-std=c99", "-O0"]
    assert compile_argv[-3:] == [SOURCE_NAME, "-o", BINARY_NAME]
    assert gate_argv == [f"./{BINARY_NAME}"]
    assert compile_kwargs["cwd"] == gate_kwargs["cwd"]
    assert compile_kwargs["timeout"] == gate_kwargs["timeout"] == kwargs.get("timeout", DEFAULT_TIMEOUT)
    assert compile_kwargs["env"]["LC_ALL"] == "C"
    return report


def _expect_probe_error(root: Path, responses: Sequence[Response], expected: str) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    try:
        build_report(root=root, runner=_fake_runner(responses, calls))
    except ValueError as exc:
        assert expected in str(exc), str(exc)
    else:
        raise AssertionError(f"expected probe error containing {expected}")
    assert len(calls) <= len(responses)


def _dst_happy_paths(root: Path) -> None:
    first = _simulated_report(root, [_done(0), _done(1, DIAGNOSTIC)])
    second = _simulated_report(root, [_done(0), _done(-6, DIAGNOSTIC, "stdout")])
    assert first["ok"] and second["ok"]
    assert first["finding"] is second["finding"] is None
    assert first["gate_exit_status"] == 1 and second["gate_exit_status"] == -6
    assert first["diagnostic"] == second["diagnostic"] == DIAGNOSTIC
    assert canon(first) == canon(_simulated_report(root, [_done(0), _done(1, DIAGNOSTIC)]))
    custom = _simulated_report(
        root,
        [_done(0), _done(1, DIAGNOSTIC)],
        compiler="clang",
        flags=("-fsanitize=undefined", "-fno-sanitize-recover=signed-integer-overflow"),
        ubsan_options="print_stacktrace=1:halt_on_error=1",
        timeout=1.5,
    )
    assert custom["compiler"] == "clang" and len(custom["sanitizer_flags"]) == 2
    assert custom["ubsan_options"] == "print_stacktrace=1:halt_on_error=1"


def _dst_findings(root: Path) -> None:
    recovered = _simulated_report(root, [_done(0), _done(0, DIAGNOSTIC)])
    assert not recovered["ok"] and recovered["finding"] == ZERO_EXIT
    assert recovered["ubsan_signed_overflow"] and recovered["recovery"] == RECOVERY
    silent = _simulated_report(root, [_done(0), _done(0)])
    assert not silent["ok"] and silent["finding"] == NOT_DIAGNOSED
    assert not silent["ubsan_signed_overflow"] and silent["recovery"] is None
    abnormal = _simulated_report(root, [_done(0), _done(1)])
    assert abnormal["finding"] == NOT_DIAGNOSED and abnormal["gate_exit_status"] == 1
    assert "Recovery:" in format_text(recovered)
    assert "no UBSan diagnostic" in format_text(silent)


def _dst_faults(root: Path) -> None:
    faults: list[tuple[list[Response], str]] = [
        ([_done(1, "compiler: unsupported sanitizer flag")], "canary compilation exited 1"),
        ([subprocess.TimeoutExpired("cc", 2.0)], "canary compilation timed out"),
        ([FileNotFoundError(2, "not found")], "could not start canary compilation"),
        ([_done(0), subprocess.TimeoutExpired(BINARY_NAME, 2.0)], "canary gate timed out"),
        ([_done(0), PermissionError(13, "denied")], "could not start canary gate"),
    ]
    random.Random(DST_SEED).shuffle(faults)
    for responses, expected in faults:
        _expect_probe_error(root, responses, expected)


def _dst_invoke(argv: Sequence[str], responses: Sequence[Response] = ()) -> tuple[int, str, str]:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    stdout, stderr = StringIO(), StringIO()
    runner = _fake_runner(responses, calls) if responses else None
    with patch.object(subprocess, "run", side_effect=runner), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    assert len(calls) <= len(responses)
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(root: Path) -> None:
    code, output, errors = _dst_invoke(("--help",))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--flag", "--compiler"))
    healthy = [_done(0), _done(1, DIAGNOSTIC)]
    code, output, errors = _dst_invoke(("--json", "--strict"), healthy)
    assert code == 0 and not errors and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["ok"]
    finding = [_done(0), _done(0, DIAGNOSTIC)]
    code, output, errors = _dst_invoke(("--strict",), finding)
    assert code == 1 and not errors and output.startswith("FAIL:") and "Recovery:" in output
    code, output, errors = _dst_invoke((), finding)
    assert code == 0 and not errors and output.startswith("FAIL:")
    target = root / "nested" / "ubsan.json"
    code, output, errors = _dst_invoke(("--json", "--strict", "--out", str(target)), finding)
    assert code == 1 and not output and not errors
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    assert not json.loads(target.read_text(encoding="utf-8"))["ok"]
    for invalid in (("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "inf"),
                    ("--compiler", ""), ("--flag="), ("--flag",)):
        code, output, errors = _dst_invoke(invalid)
        assert code == 2 and not output and "error:" in errors
    code, output, errors = _dst_invoke((), [_done(1, "bad sanitizer")])
    assert code == 2 and not output and "canary compilation exited 1" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_happy_paths(root)
    _dst_findings(root)
    _dst_faults(root)
    _dst_cli(root)
    args = build_parser().parse_args(())
    assert args.compiler == DEFAULT_COMPILER and args.flags is None
    assert args.timeout == DEFAULT_TIMEOUT and args.ubsan_options is None
    assert args.out is None and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())

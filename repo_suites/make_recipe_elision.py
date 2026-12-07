from __future__ import annotations

import argparse
import json
import math
import os
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
TARGET = "rs-elision.out"
DEFAULT_MARKER = "rs-recipe-ran"
DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 30.0
MAX_FLAGS = 4096
MAX_MARKER = 64
MAX_PROBE_BYTES = 128
MAX_OUTPUT_BYTES = 65_536
MODES = ("execute", "dry-run", "touch", "question")
ELIDED = frozenset(("dry-run", "touch", "question"))
_MARKER_HEAD = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
_MARKER_CHARS = _MARKER_HEAD | frozenset("._:-")
Runner = Callable[[Sequence[str], Path, Mapping[str, str]], tuple[int, str]]


class ProbeFault(Exception):
    def __init__(self, subject: str, reason: str) -> None:
        assert subject and reason and reason == reason.lower()
        super().__init__(f"{subject}: {reason}")
        self.subject = subject
        self.reason = reason


def _marker_ok(value: str) -> bool:
    return (
        0 < len(value) <= MAX_MARKER
        and value[0] in _MARKER_HEAD
        and all(char in _MARKER_CHARS for char in value)
    )


def _flags_ok(value: str) -> bool:
    return isinstance(value, str) and len(value) <= MAX_FLAGS and not any(
        char in value for char in ("\n", "\r", "\0")
    )


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be above 0 and at most {MAX_TIMEOUT:g} seconds")
    return value


def _marker_arg(raw: str) -> str:
    if not _marker_ok(raw):
        raise argparse.ArgumentTypeError(
            "must be 1 to 64 characters of [A-Za-z0-9._:-] and start alphanumeric"
        )
    return raw


def _flags_arg(raw: str) -> str:
    if not _flags_ok(raw):
        raise argparse.ArgumentTypeError(
            f"must be at most {MAX_FLAGS} characters without newlines or NULs"
        )
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.make_recipe_elision",
        description=(
            "Detect inherited GNU Make dry-run, touch, and question modes. A child make receives "
            "MAKEFLAGS and GNUMAKEFLAGS and builds a disposable target whose recipe writes a marker. "
            "The target contents prove whether the recipe ran; the flag text is not parsed."
        ),
    )
    parser.add_argument(
        "--makeflags", type=_flags_arg, default=None,
        help="MAKEFLAGS to inherit; default is this process environment",
    )
    parser.add_argument(
        "--gnumakeflags", type=_flags_arg, default=None,
        help="GNUMAKEFLAGS to inherit; default is this process environment",
    )
    parser.add_argument("--make", default="make", help="GNU make executable")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds for the make call")
    parser.add_argument("--marker", type=_marker_arg, default=DEFAULT_MARKER, help="text the recipe writes")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument(
        "--strict", action="store_true",
        help="exit 1 unless the disposable target proves the recipe ran",
    )
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _makefile(marker: str) -> str:
    assert _marker_ok(marker)
    text = TARGET + ":\n\tprintf '%s\\n' '" + marker + "' > $@\n"
    recipe = text.split("\n")[1]
    assert recipe.startswith("\t") and not recipe.startswith("\t+")
    assert "$(MAKE)" not in text and "${MAKE}" not in text and "\n+" not in text
    return text


def _child_env(cwd: Path, env: Mapping[str, str]) -> dict[str, str]:
    assert "MAKEFLAGS" in env and "GNUMAKEFLAGS" in env
    path = env.get("PATH") or os.environ.get("PATH", os.defpath)
    assert path
    return {
        "PATH": path,
        "LC_ALL": "C",
        "HOME": str(cwd),
        "MAKEFLAGS": env["MAKEFLAGS"],
        "GNUMAKEFLAGS": env["GNUMAKEFLAGS"],
    }


def make_runner(make: str = "make", timeout: float = DEFAULT_TIMEOUT) -> Runner:
    assert make and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    executable = str(Path(make).resolve()) if os.sep in make else make
    label = Path(make).name

    def run(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
        with tempfile.TemporaryFile() as output:
            try:
                process = subprocess.Popen(
                    [executable, *args], cwd=cwd, env=_child_env(cwd, env), stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.DEVNULL, start_new_session=True,
                )
            except OSError as exc:
                raise ProbeFault(label, "make_not_runnable") from exc
            try:
                code = process.wait(timeout)
            except subprocess.TimeoutExpired as exc:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise ProbeFault(label, "make_timeout") from exc
            output.seek(0)
            raw = output.read(MAX_OUTPUT_BYTES + 1)
        if len(raw) > MAX_OUTPUT_BYTES:
            raise ProbeFault(label, "make_output_limit")
        return code, raw.decode("utf-8", errors="replace")

    return run


def _read_target(path: Path, marker: str) -> tuple[bool, bool]:
    if not os.path.lexists(path):
        return False, False
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PROBE_BYTES:
        reason = "probe_output_limit" if info.st_size > MAX_PROBE_BYTES else "probe_path_unsafe"
        raise ProbeFault(path.name, reason)
    data = path.read_bytes()
    assert len(data) <= MAX_PROBE_BYTES
    return True, data == (marker + "\n").encode()


def _classify(exists: bool, match: bool, code: int) -> tuple[str, str | None]:
    assert isinstance(code, int)
    if match and code == 0:
        return "execute", None
    if match:
        return "execute", "recipe_failed"
    if exists and code == 0:
        return "touch", None
    if exists:
        return "unknown", "probe_unclassified"
    if code == 0:
        return "dry-run", None
    if code == 1:
        return "question", None
    return "unknown", "make_failed"


def _observe(
    runner: Runner, directory: Path, makeflags: str, gnumakeflags: str, marker: str,
) -> dict[str, Any]:
    makefile = directory / "Makefile"
    target = directory / TARGET
    makefile.write_text(_makefile(marker), encoding="utf-8")
    assert not os.path.lexists(target)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "MAKEFLAGS": makeflags,
        "GNUMAKEFLAGS": gnumakeflags,
    }
    code, _output = runner((TARGET,), directory, env)
    exists, match = _read_target(target, marker)
    mode, reason = _classify(exists, match, code)
    return {
        "mode": mode, "reason": reason, "exit_code": code,
        "target_exists": exists, "contents_match": match,
    }


def _report(
    makeflags: str, gnumakeflags: str, marker: str, observed: Mapping[str, Any],
    errors: list[dict[str, str]],
) -> dict[str, Any]:
    mode = str(observed["mode"])
    assert mode in (*MODES, "unknown") and len(errors) <= 4
    match = bool(observed["contents_match"])
    exists = bool(observed["target_exists"])
    if mode == "execute":
        assert match
    if mode == "touch":
        assert exists and not match
    if mode in ("dry-run", "question"):
        assert not exists
    report = {
        "schema": SCHEMA,
        "ok": mode == "execute" and not errors,
        "mode": mode,
        "elided": mode in ELIDED,
        "recipe_ran": match,
        "inherited": bool(makeflags.strip() or gnumakeflags.strip()),
        "makeflags": makeflags,
        "gnumakeflags": gnumakeflags,
        "exit_code": observed["exit_code"],
        "target_exists": exists,
        "contents_match": match,
        "marker": marker,
        "errors": errors,
    }
    assert report["recipe_ran"] is report["contents_match"]
    assert report["elided"] is (report["mode"] in ELIDED)
    assert report["ok"] is (report["mode"] == "execute" and not errors)
    return report


def build_report(
    makeflags: str,
    gnumakeflags: str,
    runner: Runner,
    *,
    marker: str = DEFAULT_MARKER,
    scratch: Path | None = None,
) -> dict[str, Any]:
    assert isinstance(makeflags, str) and isinstance(gnumakeflags, str)
    if not _flags_ok(makeflags) or not _flags_ok(gnumakeflags):
        raise ValueError("unsupported make flags")
    if not _marker_ok(marker):
        raise ValueError(f"unsupported marker: {marker!a}")
    if scratch is not None and not scratch.is_dir():
        raise ValueError(f"scratch is not a directory: {scratch}")
    observed: dict[str, Any] = {
        "mode": "unknown", "reason": None, "exit_code": None,
        "target_exists": False, "contents_match": False,
    }
    errors: list[dict[str, str]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="rs-elision-", dir=scratch) as raw:
            observed = _observe(runner, Path(raw), makeflags, gnumakeflags, marker)
    except ProbeFault as fault:
        errors.append({"subject": fault.subject, "reason": fault.reason})
    if observed["reason"]:
        errors.append({"subject": TARGET, "reason": str(observed["reason"])})
    errors.sort(key=lambda item: (item["subject"], item["reason"]))
    return _report(makeflags, gnumakeflags, marker, observed, errors)


def format_text(report: Mapping[str, Any]) -> str:
    flags = (
        f"schema={report['schema']} ok={str(report['ok']).lower()} mode={report['mode']} "
        f"elided={str(report['elided']).lower()} recipe_ran={str(report['recipe_ran']).lower()} "
        f"inherited={str(report['inherited']).lower()} exit_code={report['exit_code']} "
        f"target_exists={str(report['target_exists']).lower()} "
        f"contents_match={str(report['contents_match']).lower()}"
    )
    lines = [
        flags,
        f"makeflags={report['makeflags']!r} gnumakeflags={report['gnumakeflags']!r} marker={report['marker']}",
    ]
    lines.extend(f"INCOMPLETE {item['subject']!a}: {item['reason']}" for item in report["errors"])
    return "\n".join(lines)


def _resolved_flags(args: argparse.Namespace) -> tuple[str, str]:
    makeflags = args.makeflags if args.makeflags is not None else os.environ.get("MAKEFLAGS", "")
    gnumakeflags = args.gnumakeflags if args.gnumakeflags is not None else os.environ.get("GNUMAKEFLAGS", "")
    if not _flags_ok(makeflags) or not _flags_ok(gnumakeflags):
        raise ValueError("inherited make flags are too long or contain a newline")
    return makeflags, gnumakeflags


def main(
    argv: Sequence[str] | None = None, *, runner: Runner | None = None, scratch: Path | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        makeflags, gnumakeflags = _resolved_flags(args)
        report = build_report(
            makeflags, gnumakeflags, runner or make_runner(args.make, args.timeout),
            marker=args.marker, scratch=scratch,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    text = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_capture(argv: Sequence[str], **options: Any) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv, **options)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_recording(outcome: str, marker: str, seen: list[tuple[tuple[str, ...], str, str]]) -> Runner:
    assert outcome in MODES and len(seen) <= 16

    def run(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
        assert len(seen) < 16
        assert args == (TARGET,) and "-n" not in args and "-t" not in args and "-q" not in args
        seen.append((tuple(args), env["MAKEFLAGS"], env["GNUMAKEFLAGS"]))
        assert (cwd / "Makefile").read_text(encoding="utf-8") == _makefile(marker)
        assert not os.path.lexists(cwd / TARGET)
        if outcome == "execute":
            (cwd / TARGET).write_text(marker + "\n", encoding="utf-8")
            return 0, ""
        if outcome == "touch":
            (cwd / TARGET).write_bytes(b"")
            return 0, ""
        if outcome == "dry-run":
            return 0, "printf\n"
        assert outcome == "question"
        return 1, ""

    return run


def _dst_modes(scratch: Path) -> None:
    seen: list[tuple[tuple[str, ...], str, str]] = []
    cases = (
        ("execute", "", ""), ("dry-run", "n", ""), ("touch", "t", ""), ("question", "", "--question"),
    )
    for outcome, flags, gnu in cases:
        runner = _dst_recording(outcome, DEFAULT_MARKER, seen)
        first = build_report(flags, gnu, runner, scratch=scratch)
        second = build_report(flags, gnu, runner, scratch=scratch)
        assert canon(first) == canon(second)
        assert first["mode"] == outcome and first["recipe_ran"] is (outcome == "execute")
        assert first["ok"] is (outcome == "execute") and first["elided"] is (outcome != "execute")
        assert first["inherited"] is bool(flags or gnu) and not first["errors"]
        assert seen[-1] == ((TARGET,), flags, gnu)
    marked = build_report(
        "", "", _dst_recording("execute", "probe-token-7", seen), marker="probe-token-7", scratch=scratch,
    )
    assert marked["ok"] and marked["marker"] == "probe-token-7" and marked["contents_match"]
    assert len(seen) == 9 and not any(scratch.iterdir())


def _dst_broken(kind: str) -> Runner:
    def run(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
        assert args == (TARGET,) and "MAKEFLAGS" in env
        target = cwd / TARGET
        if kind == "symlink":
            target.symlink_to(cwd / "Makefile")
            return 0, ""
        if kind == "huge":
            target.write_bytes(b"x" * (MAX_PROBE_BYTES + 1))
            return 0, ""
        if kind == "partial":
            target.write_text("nope\n", encoding="utf-8")
            return 1, ""
        if kind == "failed-recipe":
            target.write_text(DEFAULT_MARKER + "\n", encoding="utf-8")
            return 2, ""
        if kind == "fault":
            raise ProbeFault("make", "make_timeout")
        assert kind == "crash"
        return 2, ""

    return run


def _dst_faults(scratch: Path) -> None:
    cases = (
        ("symlink", "probe_path_unsafe", "unknown", False),
        ("huge", "probe_output_limit", "unknown", False),
        ("partial", "probe_unclassified", "unknown", False),
        ("failed-recipe", "recipe_failed", "execute", True),
        ("fault", "make_timeout", "unknown", False),
        ("crash", "make_failed", "unknown", False),
    )
    for kind, reason, mode, ran in cases:
        report = build_report("n", "", _dst_broken(kind), scratch=scratch)
        assert report["mode"] == mode and report["recipe_ran"] is ran and not report["ok"]
        assert report["errors"] == [{"subject": "make" if kind == "fault" else TARGET, "reason": reason}]
    for flags, marker in (("a\nb", DEFAULT_MARKER), ("", "bad marker"), ("", "")):
        try:
            build_report(flags, "", _dst_broken("crash"), marker=marker, scratch=scratch)
        except ValueError:
            continue
        raise AssertionError((flags, marker))
    missing = scratch / "missing"
    try:
        build_report("", "", _dst_broken("crash"), scratch=missing)
    except ValueError as exc:
        assert "scratch" in str(exc)
    else:
        raise AssertionError("missing scratch")
    assert not any(scratch.iterdir())


def _dst_cli(root: Path, scratch: Path) -> None:
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and errors == "" and "--strict" in output and "--json" in output and "--out" in output
    assert "--makeflags" in output and "--gnumakeflags" in output
    target = root / "nested" / "report.json"
    dry = _dst_recording("dry-run", DEFAULT_MARKER, [])
    code, output, errors = _dst_capture(
        ("--json", "--strict", "--makeflags", "n", "--gnumakeflags", "", "--out", str(target)),
        runner=dry, scratch=scratch,
    )
    assert code == 1 and errors == "" and output == target.read_text(encoding="utf-8")
    assert output == canon(json.loads(output)) + "\n" and json.loads(output)["mode"] == "dry-run"
    code, output, errors = _dst_capture(
        ("--makeflags", "", "--gnumakeflags", "", "--strict"),
        runner=_dst_recording("execute", DEFAULT_MARKER, []), scratch=scratch,
    )
    assert code == 0 and errors == "" and output.startswith("schema=1 ok=true mode=execute ")
    code, output, errors = _dst_capture(
        ("--makeflags", "q", "--gnumakeflags", ""),
        runner=_dst_recording("question", DEFAULT_MARKER, []), scratch=scratch,
    )
    assert code == 0 and "mode=question" in output and "elided=true" in output and errors == ""
    seen: list[tuple[tuple[str, ...], str, str]] = []
    with patch.dict(os.environ, {"MAKEFLAGS": "n", "GNUMAKEFLAGS": "--touch"}):
        code, output, errors = _dst_capture(
            (), runner=_dst_recording("dry-run", DEFAULT_MARKER, seen), scratch=scratch,
        )
    assert code == 0 and errors == "" and seen == [((TARGET,), "n", "--touch")]
    seen.clear()
    with patch.dict(os.environ, {"MAKEFLAGS": "q", "GNUMAKEFLAGS": "--dry-run"}):
        _dst_capture(
            ("--makeflags", "", "--gnumakeflags", " --question"),
            runner=_dst_recording("question", DEFAULT_MARKER, seen), scratch=scratch,
        )
    assert seen == [((TARGET,), "", " --question")]
    bad = (
        ("--timeout", "nan"), ("--timeout", "0"), ("--timeout", "31"), ("--marker", ""),
        ("--marker", "has space"), ("--marker", "a'b"), ("--makeflags", "n\n"),
        ("--gnumakeflags", "x\x00y"), ("--nope",),
    )
    for argv in bad:
        code, output, errors = _dst_capture(argv)
        assert code == 2 and output == "" and "error:" in errors
    assert not any(scratch.iterdir())


def _dst_runner_faults(root: Path) -> None:
    for name, body in (("sleeper", "exec sleep 5\n"), ("noisy", "echo 0123456789\n")):
        path = root / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
    faults = (("sleeper", "0.05", "make_timeout"), ("noisy", "5", "make_output_limit"), ("absent", "5", "make_not_runnable"))
    with patch.object(sys.modules[__name__], "MAX_OUTPUT_BYTES", 4):
        for name, timeout, reason in faults:
            argv = ("--make", str(root / name), "--timeout", timeout, "--json", "--strict",
                    "--makeflags", "", "--gnumakeflags", "")
            code, output, errors = _dst_capture(argv)
            assert code == 1 and errors == ""
            assert json.loads(output)["errors"] == [{"subject": name, "reason": reason}]
            assert json.loads(output)["ok"] is False and json.loads(output)["mode"] == "unknown"


def _inherited(runner: Runner) -> Runner:
    def run(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
        assert args == (TARGET,)
        assert not any(flag in args for flag in ("-n", "-t", "-q", "--dry-run", "--touch", "--question"))
        child = _child_env(cwd, env)
        assert child["MAKEFLAGS"] == env["MAKEFLAGS"] and "MFLAGS" not in child
        return runner(args, cwd, env)

    return run


REAL_CASES = (
    ("", "", "execute"), ("n", "", "dry-run"), ("-n", "", "dry-run"), ("--dry-run", "", "dry-run"),
    ("--just-print", "", "dry-run"), ("--recon", "", "dry-run"), (" --dry-run", "", "dry-run"),
    ("t", "", "touch"), ("-t", "", "touch"), ("--touch", "", "touch"), (" -t", "", "touch"),
    ("q", "", "question"), ("-q", "", "question"), ("--question", "", "question"), (" -q", "", "question"),
    ("s", "", "execute"), ("", "--dry-run", "dry-run"), ("", "--touch", "touch"), ("", "--question", "question"),
    ("nt", "", "dry-run"), ("nq", "", "question"), ("tq", "", "touch"),
    ("t", "--dry-run", "dry-run"), ("n", "--touch", "dry-run"),
    ("n --jobserver-auth=fifo:/tmp/rs-elision-missing", "", "dry-run"),
)


def _dst_real(root: Path) -> None:
    runner = make_runner("make", 5.0)
    blank = {"PATH": os.environ.get("PATH", os.defpath), "MAKEFLAGS": "", "GNUMAKEFLAGS": ""}
    try:
        code, version = runner(("--version",), root, blank)
    except ProbeFault:
        return
    if code != 0 or not version.startswith("GNU Make 4."):
        return
    wrapped = _inherited(runner)
    assert len(REAL_CASES) <= 32
    for makeflags, gnu, expected in REAL_CASES:
        report = build_report(makeflags, gnu, wrapped, scratch=root)
        assert report["mode"] == expected, (makeflags, gnu, report["mode"], report["errors"])
        assert report["recipe_ran"] is (expected == "execute") and not report["errors"]
        assert report["ok"] is (expected == "execute") and report["elided"] is (expected != "execute")
    marked = build_report("", "", wrapped, marker="probe-token-7", scratch=root)
    assert marked["ok"] and marked["contents_match"] and marked["marker"] == "probe-token-7"
    with patch.dict(os.environ, {"MAKEFLAGS": "q", "GNUMAKEFLAGS": "--touch"}):
        leaked = build_report("", "", wrapped, scratch=root)
    assert leaked["mode"] == "execute" and leaked["recipe_ran"] and not leaked["inherited"]
    failed = build_report("FOO=bar n", "", wrapped, scratch=root)
    assert failed["mode"] == "unknown" and failed["errors"] == [{"subject": TARGET, "reason": "make_failed"}]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-elision-dst-", dir=root) as raw:
        base = Path(raw)
        scratch = base / "scratch"
        scratch.mkdir()
        _dst_modes(scratch)
        _dst_faults(scratch)
        _dst_cli(base, scratch)
        _dst_runner_faults(base)
        _dst_real(base)
    args = build_parser().parse_args(())
    assert args.makeflags is None and args.gnumakeflags is None and args.out is None
    assert args.make == "make" and args.timeout == DEFAULT_TIMEOUT and args.marker == DEFAULT_MARKER
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

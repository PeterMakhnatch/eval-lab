from __future__ import annotations

import argparse
import errno
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
AUTOLOAD_ENV = "PYTEST_DISABLE_PLUGIN_AUTOLOAD"
DEFAULT_TIMEOUT = 60.0
MIN_TIMEOUT = 0.05
MAX_TIMEOUT = 3600.0
MAX_OUTPUT = 4096
MAX_DETAIL = 200
WORK_PREFIX = ".pytest-autoload-probe-"
TEST_FILE = "test_autoload_canary.py"
MARKER = "ran"
MISSING_TEXT = "No module named pytest"
MODES = ("off", "on")
CANARIES = ("pass", "fail")
EXPECTED_EXIT = {"pass": 0, "fail": 1}
RUN_STATUSES = (
    "expected", "outcome_changed", "not_collected", "startup_failed", "timeout",
    "pytest_missing", "launch_failed",
)
ENV_STATUSES = ("pytest_missing", "launch_failed")
STARTUP_STATUSES = ("startup_failed", "timeout")
STATUSES = (
    "ok", "plugin_startup_failure", "plugin_changed_outcome", "baseline_failure",
    "pytest_missing", "launch_failed",
)
STARTUP_CAUSES = {1: "uncaught_exception", 2: "collection_interrupted", 3: "internal_error",
                  4: "usage_error"}
CANARY_SOURCE = (
    "from pathlib import Path\n\n\n"
    "def test_autoload_canary():\n"
    "    Path(__file__).with_name({marker!r}).write_text({canary!r}, encoding=\"utf-8\")\n"
    "    assert {verdict}, \"pytest autoload probe {canary} canary\"\n"
)
DST_SEEDS = (5, 17, 64, 2026, 90210)
DST_STEPS = 16
DST_EXPECTED: dict[str, tuple[str, str | None]] = {
    "none": ("ok", None), "inherited_off": ("ok", None),
    "plugin_import_error": ("plugin_startup_failure", "uncaught_exception"),
    "plugin_usage_error": ("plugin_startup_failure", "usage_error"),
    "plugin_internal_error": ("plugin_startup_failure", "internal_error"),
    "plugin_collect_error": ("plugin_startup_failure", "collection_interrupted"),
    "plugin_hang": ("plugin_startup_failure", "timeout"),
    "plugin_masks_failure": ("plugin_changed_outcome", "failure_masked"),
    "plugin_breaks_pass": ("plugin_changed_outcome", "pass_broken"),
    "plugin_deselects": ("plugin_changed_outcome", "not_collected"),
    "baseline_internal": ("baseline_failure", "startup_failed"),
    "baseline_flipped": ("baseline_failure", "outcome_changed"),
    "pytest_missing": ("pytest_missing", None), "launch_failed": ("launch_failed", "ENOENT"),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))
FAKE_PYTEST = (
    "import os, runpy, sys, time\n"
    "mode = os.environ.get('RS_FAKE_PYTEST')\n"
    "on = 'PYTEST_DISABLE_PLUGIN_AUTOLOAD' not in os.environ\n"
    "if mode == 'hang' and on and os.getcwd().endswith('-pass'):\n"
    "    time.sleep(5)\n"
    "if mode == 'crash' and on:\n"
    "    raise ImportError('plugin entry point failed')\n"
    "try:\n"
    "    runpy.run_path(sys.argv[-1])['test_autoload_canary']()\n"
    "except AssertionError:\n"
    "    print('1 failed')\n"
    "    sys.exit(1)\n"
    "print('1 passed')\n"
)


class Run(TypedDict):
    mode: str
    canary: str
    expected_exit: int
    exit: int | None
    ran: bool
    status: str
    cause: str | None
    detail: str


class Ops(NamedTuple):
    run: Callable[[Sequence[str], Path, Mapping[str, str], float], tuple[int | None, str]]
    environ: Mapping[str, str]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]") from exc
    if not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.pytest_autoload_probe",
        description="Run a passing and a failing pytest canary with plugin autoload on and off "
        "and tell a plugin that changes test outcomes from a plugin that breaks pytest startup.",
        epilog="Exit codes: 0 report written, 1 finding with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--python", default=sys.executable, metavar="PATH",
                        help="interpreter that runs 'python -m pytest' (default: this interpreter)")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"limit for each pytest run, in [{MIN_TIMEOUT}, {MAX_TIMEOUT}] "
                        f"(default: {DEFAULT_TIMEOUT})")
    parser.add_argument("--work", type=Path, default=Path(tempfile.gettempdir()), metavar="DIR",
                        help="existing directory for the disposable canaries (default: system temp)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the status is not ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _run_real(
    argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float
) -> tuple[int | None, str]:
    try:
        done = subprocess.run(list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                              check=False)
    except subprocess.TimeoutExpired as exc:
        raw = exc.output if isinstance(exc.output, bytes) else b""
        return None, raw[-MAX_OUTPUT:].decode("utf-8", "replace")
    return done.returncode, done.stdout[-MAX_OUTPUT:].decode("utf-8", "replace")


REAL_OPS = Ops(_run_real, os.environ)


def _mode_env(environ: Mapping[str, str], mode: str) -> dict[str, str]:
    assert mode in MODES
    env = {key: value for key, value in environ.items() if key != AUTOLOAD_ENV}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if mode == "off":
        env[AUTOLOAD_ENV] = "1"
    return env


def _detail(output: str) -> str:
    lines = [line.strip() for line in output[-MAX_OUTPUT:].splitlines() if line.strip()]
    return ascii(lines[-1])[1:-1][:MAX_DETAIL] if lines else ""


def _plant(directory: Path, canary: str) -> None:
    assert canary in CANARIES and not directory.exists()
    directory.mkdir()
    verdict = "True" if canary == "pass" else "False"
    source = CANARY_SOURCE.format(marker=MARKER, canary=canary, verdict=verdict)
    (directory / TEST_FILE).write_text(source, encoding="utf-8")
    (directory / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")


def _classify(canary: str, code: int | None, ran: bool, output: str) -> tuple[str, str | None]:
    expected = EXPECTED_EXIT[canary]
    if ran and code == expected:
        return "expected", None
    if code is None:
        return "timeout", "timeout"
    if ran:
        if canary == "fail" and code == 0:
            return "outcome_changed", "failure_masked"
        return "outcome_changed", "pass_broken" if canary == "pass" else "exit_changed"
    if code == 5:
        return "not_collected", "not_collected"
    if code == 1 and MISSING_TEXT in output:
        return "pytest_missing", None
    return "startup_failed", STARTUP_CAUSES.get(code, "abnormal_exit")


def run_canary(base: Path, mode: str, canary: str, python: str, timeout: float, ops: Ops) -> Run:
    assert base.is_dir() and MIN_TIMEOUT <= timeout <= MAX_TIMEOUT
    directory = base / f"{mode}-{canary}"
    _plant(directory, canary)
    argv = (python, "-m", "pytest", "-q", TEST_FILE)
    try:
        code, output = ops.run(argv, directory, _mode_env(ops.environ, mode), timeout)
    except OSError as exc:
        name = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return {"mode": mode, "canary": canary, "expected_exit": EXPECTED_EXIT[canary], "exit": None,
                "ran": False, "status": "launch_failed", "cause": name, "detail": name}
    ran = (directory / MARKER).is_file()
    status, cause = _classify(canary, code, ran, output)
    assert status in RUN_STATUSES and (status == "expected") == (cause is None and ran)
    return {"mode": mode, "canary": canary, "expected_exit": EXPECTED_EXIT[canary], "exit": code,
            "ran": ran, "status": status, "cause": cause, "detail": _detail(output)}


def _worst(runs: Sequence[Run]) -> Run:
    assert len(runs) > 0
    return max(runs, key=lambda row: RUN_STATUSES.index(row["status"]))


def verdict(runs: Sequence[Run]) -> tuple[str, str | None]:
    assert len(runs) == len(MODES) * len(CANARIES)
    worst = _worst(runs)
    if worst["status"] in ENV_STATUSES:
        return worst["status"], worst["cause"]
    off = _worst([row for row in runs if row["mode"] == "off"])
    if off["status"] != "expected":
        return "baseline_failure", off["status"]
    on = _worst([row for row in runs if row["mode"] == "on"])
    if on["status"] == "expected":
        return "ok", None
    if on["status"] in STARTUP_STATUSES:
        return "plugin_startup_failure", on["cause"]
    return "plugin_changed_outcome", on["cause"]


def build_report(python: str, work: Path, timeout: float, ops: Ops = REAL_OPS) -> dict[str, Any]:
    if not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]: {timeout}")
    if not python:
        raise ValueError("python must not be empty")
    if not work.is_dir():
        raise ValueError(f"work directory does not exist: {work}")
    base = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=work))
    try:
        runs = [run_canary(base, mode, canary, python, timeout, ops)
                for mode in MODES for canary in CANARIES]
    finally:
        shutil.rmtree(base, ignore_errors=True)
    status, cause = verdict(runs)
    assert status in STATUSES
    return {
        "schema": SCHEMA, "python": python, "timeout_seconds": timeout,
        "inherited": {"autoload_disabled": AUTOLOAD_ENV in ops.environ,
                      "addopts_set": "PYTEST_ADDOPTS" in ops.environ,
                      "plugins_set": "PYTEST_PLUGINS" in ops.environ},
        "runs": runs, "status": status, "cause": cause, "cleaned": not base.exists(),
        "ok": status == "ok",
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict_text = "PASS" if report["ok"] else "FAIL"
    inherited = report["inherited"]
    lines = [
        f"Pytest autoload probe: python={ascii(report['python'])} status={report['status']} "
        f"cause={report['cause'] or '-'} {verdict_text}",
        f"inherited: autoload_disabled={inherited['autoload_disabled']} "
        f"addopts_set={inherited['addopts_set']} plugins_set={inherited['plugins_set']} "
        f"cleaned={report['cleaned']}",
    ]
    for row in report["runs"]:
        lines.append(
            f"autoload={row['mode']} canary={row['canary']}: {row['status']} "
            f"cause={row['cause'] or '-'} exit={row['exit']} expected={row['expected_exit']} "
            f"ran={row['ran']} detail={row['detail'] or '-'}"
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


def _execute(args: argparse.Namespace, ops: Ops) -> int:
    return _emit(args, build_report(args.python, args.work, args.timeout, ops))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _fake_outcome(fault: str, mode: str, canary: str, rng: random.Random) -> tuple[int | None, bool, str]:
    on = mode == "on"
    startup = {"plugin_import_error": 1, "plugin_usage_error": 4, "plugin_internal_error": 3,
               "plugin_collect_error": 2}
    if fault == "pytest_missing":
        return 1, False, f"/usr/bin/python: {MISSING_TEXT}"
    if fault == "baseline_internal" and not on:
        return 3, False, "INTERNALERROR> boom"
    if fault == "baseline_flipped" and not on and canary == "pass":
        return 1, True, "1 failed"
    if on and fault in startup:
        return startup[fault], False, f"Traceback seed={rng.randrange(1000)}"
    if on and fault == "plugin_hang":
        return None, False, ""
    if on and fault == "plugin_deselects":
        return 5, False, "1 deselected"
    if on and fault == "plugin_masks_failure" and canary == "fail":
        return 0, True, "1 xfailed"
    if on and fault == "plugin_breaks_pass" and canary == "pass":
        return 1, True, "1 failed"
    return EXPECTED_EXIT[canary], True, "1 passed" if canary == "pass" else "1 failed"


class _FakeWorld:
    def __init__(self, fault: str, seed: int) -> None:
        assert fault in DST_EXPECTED
        self.fault, self.rng, self.calls = fault, random.Random(seed), 0
        inherited = {AUTOLOAD_ENV: "1"} if fault == "inherited_off" else {}
        self.environ: dict[str, str] = {"PATH": "/usr/bin", **inherited}

    def ops(self) -> Ops:
        return Ops(self.run, self.environ)

    def run(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str],
            timeout: float) -> tuple[int | None, str]:
        assert tuple(argv[1:]) == ("-m", "pytest", "-q", TEST_FILE) and timeout >= MIN_TIMEOUT
        assert (cwd / TEST_FILE).is_file() and (cwd / "pytest.ini").is_file()
        assert not (cwd / MARKER).exists() and env["PATH"] == "/usr/bin"
        self.calls += 1
        assert self.calls <= len(MODES) * len(CANARIES)
        if self.fault == "launch_failed":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", argv[0])
        mode, canary = cwd.name.split("-")
        assert env.get(AUTOLOAD_ENV) == ("1" if mode == "off" else None)
        code, ran, output = _fake_outcome(self.fault, mode, canary, self.rng)
        if ran:
            (cwd / MARKER).write_text(canary, encoding="utf-8")
        return code, output


def _dst_check(report: Mapping[str, Any], fault: str, work: Path) -> None:
    status, cause = DST_EXPECTED[fault]
    assert (report["status"], report["cause"]) == (status, cause), (fault, report["status"], report["cause"])
    assert report["ok"] == (status == "ok") and report["cleaned"] and not any(work.iterdir())
    assert [(row["mode"], row["canary"]) for row in report["runs"]] == [
        (mode, canary) for mode in MODES for canary in CANARIES]
    assert report["inherited"]["autoload_disabled"] == (fault == "inherited_off")
    assert json.loads(canon(report)) == report
    text = format_text(report)
    assert text.count("\n") == len(report["runs"]) + 1 and report["status"] in text


def _dst_seed(root: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    work = root / f"seed-{seed}"
    work.mkdir(parents=True)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        fault = DST_FAULTS[step % len(DST_FAULTS)] if step < len(DST_FAULTS) else rng.choice(DST_FAULTS)
        world = _FakeWorld(fault, seed * 1000 + step)
        timeout = rng.choice((MIN_TIMEOUT, 1.0, DEFAULT_TIMEOUT))
        first = build_report("/fake/python", work, timeout, world.ops())
        _dst_check(first, fault, work)
        replay = _FakeWorld(fault, seed * 1000 + step)
        assert canon(build_report("/fake/python", work, timeout, replay.ops())) == canon(first)
        assert world.calls == replay.calls == len(MODES) * len(CANARIES)
        seen.add(fault)
    return seen


def _fake_env(root: Path, behaviour: str) -> dict[str, str]:
    package = root / "fake-site" / "pytest"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(FAKE_PYTEST, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env.update({"PYTHONPATH": str(package.parent), "RS_FAKE_PYTEST": behaviour})
    return env


def _dst_real(root: Path) -> None:
    work = root / "real"
    work.mkdir()
    cases = (("pass", 5.0, "ok", None), ("crash", 5.0, "plugin_startup_failure", "uncaught_exception"),
             ("hang", 0.6, "plugin_startup_failure", "timeout"))
    for behaviour, timeout, status, cause in cases:
        ops = Ops(_run_real, _fake_env(root, behaviour))
        report = build_report(sys.executable, work, timeout, ops)
        assert (report["status"], report["cause"]) == (status, cause), (behaviour, report)
        assert report["cleaned"] and not any(work.iterdir())
        skipped = {"pass": (), "crash": (("on", "pass"), ("on", "fail")), "hang": (("on", "pass"),)}
        assert all(row["ran"] == ((row["mode"], row["canary"]) not in skipped[behaviour])
                   for row in report["runs"])
    report = build_report(str(root / "missing-python"), work, 5.0, Ops(_run_real, {}))
    assert (report["status"], report["cause"]) == ("launch_failed", "ENOENT")
    assert all(row["exit"] is None for row in report["runs"]) and not any(work.iterdir())


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--timeout" in output and "--strict" in output and errors == ""
    invalid = (("--timeout", "0"), ("--timeout", "x"), ("--timeout", str(MAX_TIMEOUT + 1)),
               ("--work", str(root / "missing")), ("--python", ""), ("--bogus",))
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.out is None and not args.strict and not args.json
    assert args.timeout == DEFAULT_TIMEOUT and args.python == sys.executable


def _dst_cli(root: Path) -> None:
    work = root / "cli"
    work.mkdir()
    base = ("--python", "/fake/python", "--work", str(work), "--timeout", "2")
    for fault, flags, expected in (("none", ("--strict", "--json"), 0), ("plugin_breaks_pass", (), 0),
                                   ("plugin_breaks_pass", ("--strict",), 1),
                                   ("plugin_hang", ("--strict", "--json"), 1)):
        args = build_parser().parse_args((*base, *flags))
        world = _FakeWorld(fault, 7)
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops()))
        assert code == expected and errors == "" and DST_EXPECTED[fault][0] in output
        if args.json:
            assert output == canon(json.loads(output)) + "\n"
    target = root / "nested" / "probe.json"
    args = build_parser().parse_args((*base, "--json", "--out", str(target)))
    code, output, errors = _capture(lambda: _execute(args, _FakeWorld("plugin_deselects", 3).ops()))
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and errors == "" and written == canon(json.loads(written)) + "\n"
    assert json.loads(written)["cause"] == "not_collected" and not any(work.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-pytest-autoload-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", seed))
        assert seen == set(DST_FAULTS), sorted(set(DST_FAULTS) - seen)
        _dst_real(scratch)
        _dst_usage(scratch)
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())

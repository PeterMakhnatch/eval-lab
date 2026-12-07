from __future__ import annotations

import argparse
import io
import json
import math
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
DEFAULT_PATTERN, DEFAULT_TIMEOUT, DEFAULT_MAX_CASES = "test*.py", 120.0, 10_000
MAX_TIMEOUT, MAX_CASES, MAX_REPORT_BYTES, MAX_TAIL_BYTES = 3600.0, 100_000, 32 << 20, 4096
MAX_TEXT, MAX_ERROR, OUT_INDEX = 512, 2000, 7
STATUSES = frozenset({"not_run", "passed", "expected_failure", "skipped", "unexpected_success", "failure", "error"})
RETURNS = frozenset({"not_called", "none", "coroutine", "generator", "awaitable", "value"})
STATES = frozenset({"created", "suspended", "running", "closed"})
RUNNERS = frozenset({"test_case", "isolated_async"})
ROW_KEYS = frozenset({"id", "class", "runner", "status", "returned", "coroutine_state", "method_async"})
PAYLOAD_KEYS = frozenset({"python", "error", "loader_errors", "cases"})
Runner = Callable[[Sequence[str], Path, float], tuple[int | None, str]]
Plan = tuple[Path, str, Path]

PROBE = """
import functools, inspect, json, sys, unittest

RANK = {"not_run": 0, "passed": 1, "expected_failure": 2, "skipped": 3, "unexpected_success": 4, "failure": 5, "error": 6}
MISSING = object()

class Result(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.outcome = {}

    def mark(self, test, status):
        if isinstance(test, unittest.case._SubTest):
            test = test.test_case
        if RANK[status] > RANK[self.outcome.get(id(test), "not_run")]:
            self.outcome[id(test)] = status

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.mark(test, "failure" if issubclass(err[0], test.failureException) else "error")

def hook(name, status):
    def method(self, test, *rest):
        getattr(unittest.TestResult, name)(self, test, *rest)
        self.mark(test, status)
    setattr(Result, name, method)

for name, status in (
    ("startTest", "passed"), ("addError", "error"), ("addFailure", "failure"), ("addSkip", "skipped"),
    ("addExpectedFailure", "expected_failure"), ("addUnexpectedSuccess", "unexpected_success"),
):
    hook(name, status)

def flatten(suite, limit):
    cases, stack = [], [suite]
    for _ in range(limit * 8 + 1024):
        if not stack:
            return cases
        item = stack.pop()
        if isinstance(item, unittest.TestSuite):
            stack.extend(reversed(list(item)))
        elif isinstance(item, unittest.TestCase):
            cases.append(item)
        else:
            raise TypeError("unsupported test object " + type(item).__name__)
        if len(cases) > limit:
            raise ValueError("discovered more than %d test cases" % limit)
    raise ValueError("test suite nesting exceeds the probe bound")

def instrument(case, returned):
    original = getattr(case, case._testMethodName, None)
    if not callable(original):
        return

    def call(*args, **kwargs):
        value = original(*args, **kwargs)
        returned.setdefault(id(case), value)
        return value

    functools.update_wrapper(call, getattr(original, "__func__", original))
    if inspect.iscoroutinefunction(original):
        inspect.markcoroutinefunction(call)
    setattr(case, case._testMethodName, call)

def describe(value):
    if value is MISSING:
        return "not_called", None
    if value is None:
        return "none", None
    if inspect.iscoroutine(value):
        state = inspect.getcoroutinestate(value)[5:].lower()
        if state == "created":
            value.close()
        return "coroutine", state
    if inspect.isgenerator(value):
        return "generator", None
    return ("awaitable" if inspect.isawaitable(value) else "value"), None

def row(case, outcome, returned):
    kind = type(case)
    isolated = any(
        base.__module__ == "unittest.async_case" and base.__name__ == "IsolatedAsyncioTestCase"
        for base in kind.__mro__
    )
    value, state = describe(returned.get(id(case), MISSING))
    return {
        "id": case.id()[:512], "class": (kind.__module__ + "." + kind.__qualname__)[:512],
        "runner": "isolated_async" if isolated else "test_case",
        "status": outcome.get(id(case), "not_run"), "returned": value, "coroutine_state": state,
        "method_async": inspect.iscoroutinefunction(getattr(kind, case._testMethodName, None)),
    }

def main():
    start, pattern, top, out, limit = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
    report = {"python": sys.version.split()[0], "error": None, "loader_errors": 0, "cases": []}
    try:
        if not hasattr(inspect, "markcoroutinefunction"):
            raise RuntimeError("probe requires Python 3.12 or newer")
        loader = unittest.TestLoader()
        suite = loader.discover(start, pattern=pattern, top_level_dir=top)
        cases, returned = flatten(suite, limit), {}
        for case in cases:
            instrument(case, returned)
        result = Result()
        suite.run(result)
        report["loader_errors"] = len(loader.errors)
        report["cases"] = [row(case, result.outcome, returned) for case in cases]
    except Exception as exc:
        report["error"] = (type(exc).__name__ + ": " + str(exc))[:2000]
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, sort_keys=True)


main()
"""


def _seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number of seconds") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be in (0, {MAX_TIMEOUT:g}] seconds")
    return value


def _case_limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not 0 < value <= MAX_CASES:
        raise argparse.ArgumentTypeError(f"must be in [1, {MAX_CASES}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.unittest_unawaited_case",
        description=(
            "Run unittest discovery in a child Python and flag passing cases whose test method "
            "returned a coroutine that was never awaited. Cases run by IsolatedAsyncioTestCase are "
            "never flagged; their unawaited coroutines are only counted."
        ),
    )
    parser.add_argument("path", type=Path, help="test directory or single .py test module")
    parser.add_argument("--pattern", default=DEFAULT_PATTERN, help="discovery file pattern")
    parser.add_argument("--top-level-dir", type=Path, help="discovery top-level directory and child cwd")
    parser.add_argument("--python", default=sys.executable, help="interpreter that runs the tests")
    parser.add_argument("--timeout", type=_seconds, default=DEFAULT_TIMEOUT, help="child timeout in seconds")
    parser.add_argument("--max-cases", type=_case_limit, default=DEFAULT_MAX_CASES)
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the report is clean")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _plan(path: Path, pattern: str, top: Path | None) -> Plan:
    if not pattern or "/" in pattern or len(pattern) > MAX_TEXT:
        raise ValueError("--pattern must be a nonempty file name pattern")
    if not path.exists():
        raise ValueError(f"path does not exist: {path}")
    resolved = path.resolve()
    if resolved.is_file():
        if resolved.suffix != ".py":
            raise ValueError(f"a file path must name a .py test module: {path}")
        start, pattern = resolved.parent, resolved.name
    elif resolved.is_dir():
        start = resolved
    else:
        raise ValueError(f"path is not a file or directory: {path}")
    base = start if top is None else top.resolve()
    if not base.is_dir() or not start.is_relative_to(base):
        raise ValueError("--top-level-dir must be a directory that contains the start directory")
    return start, pattern, base


def _subprocess_runner(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
    assert len(argv) > OUT_INDEX + 1 and timeout > 0
    with tempfile.TemporaryFile() as log:
        try:
            done = subprocess.run(
                list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return None, ""
        size = log.seek(0, 2)
        log.seek(max(0, size - MAX_TAIL_BYTES))
        return done.returncode, log.read(MAX_TAIL_BYTES).decode("utf-8", "replace")


def _check_row(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict) or set(row) != ROW_KEYS:
        raise ValueError("probe row has unexpected keys")
    if not all(isinstance(row[key], str) and len(row[key]) <= MAX_TEXT for key in ("id", "class")):
        raise ValueError("probe row id or class is invalid")
    if row["runner"] not in RUNNERS or row["status"] not in STATUSES or row["returned"] not in RETURNS:
        raise ValueError("probe row has an unknown runner, status, or return kind")
    state = row["coroutine_state"]
    if (row["returned"] == "coroutine") != (state is not None) or (state is not None and state not in STATES):
        raise ValueError("probe row coroutine state is inconsistent")
    if type(row["method_async"]) is not bool:
        raise ValueError("probe row method_async is not a boolean")
    return row


def _check_payload(payload: Any, limit: int) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_KEYS:
        raise ValueError("probe report has unexpected keys")
    if not isinstance(payload["python"], str) or len(payload["python"]) > 64:
        raise ValueError("probe report python version is invalid")
    error = payload["error"]
    if error is not None and (not isinstance(error, str) or len(error) > MAX_ERROR):
        raise ValueError("probe report error is invalid")
    loader_errors = payload["loader_errors"]
    if type(loader_errors) is not int or not 0 <= loader_errors <= MAX_CASES:
        raise ValueError("probe report loader_errors is invalid")
    cases = payload["cases"]
    if not isinstance(cases, list) or len(cases) > limit:
        raise ValueError(f"probe report must list at most {limit} cases")
    checked = [_check_row(row) for row in cases]
    assert len(checked) == len(cases) <= limit
    return {**payload, "cases": checked}


def _load_payload(out: Path, limit: int) -> dict[str, Any]:
    if not out.is_file():
        raise ValueError("probe wrote no report")
    with out.open("rb") as handle:
        data = handle.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError(f"probe report exceeds {MAX_REPORT_BYTES} bytes")
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeError, RecursionError, json.JSONDecodeError) as exc:
        raise ValueError(f"probe report is not JSON ({type(exc).__name__})") from exc
    return _check_payload(payload, limit)


def _probe(plan: Plan, python: str, timeout: float, limit: int, runner: Runner) -> tuple[dict[str, Any] | None, str | None]:
    start, pattern, top = plan
    with tempfile.TemporaryDirectory(prefix="rs-unawaited-") as raw:
        out = Path(raw) / "probe.json"
        argv = (python, "-B", "-c", PROBE, str(start), pattern, str(top), str(out), str(limit))
        assert argv[OUT_INDEX] == str(out)
        try:
            code, tail = runner(argv, top, timeout)
        except OSError as exc:
            return None, f"cannot start probe: {exc.strerror or type(exc).__name__}"
        if code is None:
            return None, f"probe exceeded the {timeout:g} s timeout"
        if code != 0:
            return None, f"probe exited {code}: {tail.strip()[-300:]}"
        try:
            payload = _load_payload(out, limit)
        except (OSError, ValueError) as exc:
            return None, str(exc) if isinstance(exc, ValueError) else f"cannot read probe report: {type(exc).__name__}"
    if payload["error"] is not None:
        return payload, f"probe failed: {payload['error']}"
    return payload, None


def _unawaited(row: Mapping[str, Any]) -> bool:
    return row["status"] == "passed" and row["returned"] == "coroutine" and row["coroutine_state"] == "created"


def _summarize(path: str, pattern: str, payload: Mapping[str, Any] | None, error: str | None) -> dict[str, Any]:
    cases = [] if payload is None or error is not None else payload["cases"]
    findings = sorted(
        (
            {"id": row["id"], "class": row["class"], "method_async": row["method_async"], "coroutine_state": row["coroutine_state"]}
            for row in cases if row["runner"] == "test_case" and _unawaited(row)
        ),
        key=lambda finding: (finding["id"], finding["class"]),
    )
    status = "unmeasured" if error is not None else ("flagged" if findings else "clean")
    report = {
        "schema": SCHEMA, "path": path, "pattern": pattern, "status": status, "ok": status == "clean",
        "error": error, "python": None if payload is None else payload["python"],
        "cases_seen": len(cases), "passed": sum(row["status"] == "passed" for row in cases),
        "isolated_async_cases": sum(row["runner"] == "isolated_async" for row in cases),
        "excluded_isolated_unawaited": sum(row["runner"] == "isolated_async" and _unawaited(row) for row in cases),
        "loader_errors": 0 if payload is None else payload["loader_errors"],
        "flagged_count": len(findings), "findings": findings,
    }
    assert report["flagged_count"] + report["excluded_isolated_unawaited"] <= report["passed"] <= report["cases_seen"]
    assert report["ok"] == (error is None and not findings)
    return report


def build_report(
    path: Path, *, pattern: str = DEFAULT_PATTERN, top_level_dir: Path | None = None,
    python: str = sys.executable, timeout: float = DEFAULT_TIMEOUT, max_cases: int = DEFAULT_MAX_CASES,
    runner: Runner = _subprocess_runner,
) -> dict[str, Any]:
    assert isinstance(path, Path) and 0 < timeout <= MAX_TIMEOUT and 0 < max_cases <= MAX_CASES
    if not python:
        raise ValueError("--python must name an interpreter")
    plan = _plan(path, pattern, top_level_dir)
    payload, error = _probe(plan, python, timeout, max_cases, runner)
    return _summarize(str(path), plan[1], payload, error)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"unittest-unawaited-case status={report['status']} cases={report['cases_seen']} "
        f"passed={report['passed']} flagged={report['flagged_count']} "
        f"isolated_async={report['isolated_async_cases']} "
        f"excluded_isolated_unawaited={report['excluded_isolated_unawaited']} "
        f"loader_errors={report['loader_errors']} python={report['python']}"
    ]
    if report["error"] is not None:
        lines.append(f"error={json.dumps(report['error'])}")
    lines.extend(
        f"FLAG {row['id']} class={row['class']} method_async={str(row['method_async']).lower()}"
        for row in report["findings"]
    )
    return "\n".join(lines)


def _write_report(path: Path, text: str) -> None:
    assert text.endswith("\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"--out must name a regular file: {path}")
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / "report"
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)


def _execute(args: argparse.Namespace, runner: Runner) -> int:
    report = build_report(
        args.path, pattern=args.pattern, top_level_dir=args.top_level_dir, python=args.python,
        timeout=args.timeout, max_cases=args.max_cases, runner=runner,
    )
    text = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        sys.stdout.write(text)
    else:
        _write_report(args.out, text)
    return int(bool(args.strict) and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, _subprocess_runner)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


FLAGGED_MODULE = """import inspect
import unittest

async def helper():
    return None

class Plain(unittest.TestCase):
    async def test_async_pass(self):
        self.fail("never runs")

    def test_sync_pass(self):
        print("{not json")

    def test_returns_helper(self):
        return helper()

    def test_fail_then_return(self):
        self.assertEqual(1, 2)
        return helper()

    def test_subtest_fail(self):
        with self.subTest(item=1):
            self.fail("sub")
        return helper()

    @unittest.skip("skipped")
    async def test_skipped_async(self):
        pass

    @unittest.expectedFailure
    async def test_expected_failure_async(self):
        pass

class Awaiting(unittest.TestCase):
    def _callTestMethod(self, method):
        value = method()
        if inspect.iscoroutine(value):
            try:
                value.send(None)
            except StopIteration:
                pass

    async def test_driven(self):
        self.assertTrue(True)

class Iso(unittest.IsolatedAsyncioTestCase):
    async def test_awaited(self):
        self.assertTrue(True)

    def test_sync_returns_helper(self):
        return helper()

    async def test_iso_fails(self):
        self.assertEqual(1, 2)

class BrokenSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise RuntimeError("setup")

    async def test_never_runs(self):
        pass
"""

CLEAN_MODULE = """import unittest

class Plain(unittest.TestCase):
    def test_sync(self):
        self.assertTrue(True)

class Iso(unittest.IsolatedAsyncioTestCase):
    async def test_awaited(self):
        self.assertTrue(True)
"""


def _dst_real(root: Path) -> dict[str, Any]:
    flagged = root / "flagged"
    flagged.mkdir()
    (flagged / "test_flagged.py").write_text(FLAGGED_MODULE, encoding="utf-8")
    (flagged / "test_broken.py").write_text("import repo_suites_missing_module_for_dst\n", encoding="utf-8")
    (flagged / "helper_not_test.py").write_text("raise SystemExit(3)\n", encoding="utf-8")
    report = build_report(flagged)
    assert report["status"] == "flagged" and not report["ok"] and report["error"] is None
    assert [row["id"] for row in report["findings"]] == [
        "test_flagged.Plain.test_async_pass", "test_flagged.Plain.test_returns_helper",
    ]
    assert [row["method_async"] for row in report["findings"]] == [True, False]
    assert (report["cases_seen"], report["passed"], report["isolated_async_cases"]) == (13, 6, 3)
    assert report["excluded_isolated_unawaited"] == 1 and report["loader_errors"] == 1
    assert not any(path.name == "__pycache__" for path in flagged.rglob("*"))
    single = build_report(flagged / "test_flagged.py", top_level_dir=flagged)
    assert single["findings"] == report["findings"] and single["pattern"] == "test_flagged.py"
    assert single["loader_errors"] == 0 and single["cases_seen"] == 12
    return report


def _dst_cli(root: Path, flagged: Mapping[str, Any]) -> None:
    code, help_text, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == ""
    assert all(flag in help_text for flag in ("--json", "--strict", "--out", "--timeout", "IsolatedAsyncioTestCase"))
    target = root / "nested" / "report.json"
    argv = [str(root / "flagged"), "--json", "--strict", "--out", str(target)]
    assert _capture(lambda: main(argv)) == (1, "", "")
    assert target.read_text(encoding="utf-8") == canon(flagged) + "\n"
    clean = root / "clean"
    clean.mkdir()
    (clean / "test_clean.py").write_text(CLEAN_MODULE, encoding="utf-8")
    code, text, errors = _capture(lambda: main([str(clean), "--strict"]))
    assert code == 0 and errors == "" and text.startswith("unittest-unawaited-case status=clean cases=2 passed=2")
    for bad in (
        [str(root / "missing")], [str(clean), "--timeout", "0"], [str(clean), "--max-cases", "0"],
        [str(target)], [str(clean), "--top-level-dir", str(root / "flagged")], [str(clean), "--pattern", "a/b"],
    ):
        code, output, errors = _capture(lambda bad=bad: main(bad))
        assert code == 2 and output == "" and "error:" in errors


def _fault_runner(fault: str) -> Runner:
    def run(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
        assert cwd.is_dir() and timeout > 0
        out = Path(argv[OUT_INDEX])
        base = {"python": "3.12.0", "error": None, "loader_errors": 0, "cases": []}
        row = {"id": "m.C.test_x", "class": "m.C", "runner": "test_case", "status": "passed",
               "returned": "coroutine", "coroutine_state": "created", "method_async": True}
        writes = {
            "garbage": "{", "deep": "[" * 100_000, "keys": canon({**base, "extra": 1}),
            "schema": canon({**base, "cases": [{**row, "status": "bogus"}]}),
            "state": canon({**base, "cases": [{**row, "coroutine_state": None}]}),
            "oversize": canon({**base, "cases": [row, row, row]}),
            "child_error": canon({**base, "error": "ImportError: start directory is not importable"}),
        }
        if fault == "oserror":
            raise FileNotFoundError(2, "No such file or directory")
        if fault in writes:
            out.write_text(writes[fault], encoding="utf-8")
        return {"timeout": (None, ""), "crash": (139, "Segmentation fault\n")}.get(fault, (0, ""))

    return run


def _seeded_runner(rng: random.Random, expected: list[int]) -> Runner:
    def run(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
        assert cwd.is_dir() and timeout > 0
        rows = []
        for index in range(rng.randint(0, 24)):
            returned = rng.choice(sorted(RETURNS))
            state = rng.choice(sorted(STATES)) if returned == "coroutine" else None
            rows.append({"id": f"m.C.test_{index:02d}", "class": "m.C", "runner": rng.choice(sorted(RUNNERS)),
                         "status": rng.choice(sorted(STATUSES)), "returned": returned,
                         "coroutine_state": state, "method_async": rng.random() < 0.5})
        flags = [row for row in rows if row["runner"] == "test_case" and row["status"] == "passed"
                 and row["returned"] == "coroutine" and row["coroutine_state"] == "created"]
        expected.append(len(flags))
        payload = {"python": "3.12.0", "error": None, "loader_errors": rng.randint(0, 2), "cases": rows}
        Path(argv[OUT_INDEX]).write_text(json.dumps(payload), encoding="utf-8")
        return 0, ""

    return run


def _dst_faults(root: Path) -> None:
    faults = ("timeout", "crash", "missing", "garbage", "deep", "keys", "schema", "state", "oversize", "oserror", "child_error")
    for fault in faults:
        report = build_report(root, max_cases=2, runner=_fault_runner(fault))
        assert report["status"] == "unmeasured" and not report["ok"] and report["findings"] == []
        assert report["cases_seen"] == 0 and report["error"]
        assert canon(report) == canon(build_report(root, max_cases=2, runner=_fault_runner(fault)))
        args = build_parser().parse_args([str(root), "--max-cases", "2", "--strict"])
        code, text, errors = _capture(lambda args=args, fault=fault: _execute(args, _fault_runner(fault)))
        assert code == 1 and errors == "" and "status=unmeasured" in text and "error=" in text
    for seed in range(64):
        expected: list[int] = []
        first = build_report(root, runner=_seeded_runner(random.Random(seed), expected))
        second = build_report(root, runner=_seeded_runner(random.Random(seed), expected))
        assert canon(first) == canon(second) and first["flagged_count"] == expected[0] == expected[1]
        assert first["status"] == ("flagged" if expected[0] else "clean")
        assert first["flagged_count"] + first["excluded_isolated_unawaited"] <= first["passed"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        flagged = _dst_real(fixture)
        _dst_cli(fixture, flagged)
        _dst_faults(fixture)
    args = build_parser().parse_args([str(root)])
    assert args.path == root and args.pattern == DEFAULT_PATTERN and args.timeout == DEFAULT_TIMEOUT
    assert args.out is None and args.top_level_dir is None and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())

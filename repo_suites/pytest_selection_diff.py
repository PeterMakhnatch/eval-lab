from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
ENV_NAME = "PYTEST_ADDOPTS"
SIDES = ("baseline", "candidate")
FORCED_FLAGS = ("--verbosity=-1", "--color=no")
EXIT_OK = 0
EXIT_NO_TESTS = 5
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_TIMEOUT_SECONDS = 3600.0
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
MAX_OUTPUT_LINES = 400_000
MAX_DETAIL_LINES = 20
MAX_DETAIL_CHARS = 300
STDERR_TAIL_LINES = 3
SUMMARY = re.compile(
    r"(?:=+ )?(?:no tests collected|(?P<selected>\d{1,9})(?:/(?P<total>\d{1,9}))? tests? collected)"
    r"(?: \((?P<deselected>\d{1,9}) deselected\))?(?P<extra>(?:, \d{1,9} [a-z]+)*)"
    r" in \d[\d.]*s(?: \([\d:]+\))?(?: =+)?"
)
EXTRA = re.compile(r", (\d{1,9}) ([a-z]+)")
Outcome = tuple[int, str, str]
Runner = Callable[[Sequence[str], Mapping[str, str], Path, float], Outcome]


class RunFault(Exception):
    pass


def _timeout(raw: str) -> float:
    message = f"must be a finite number in (0, {MAX_TIMEOUT_SECONDS:g}]"
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(message)
    return value


def _command(raw: str) -> list[str]:
    try:
        words = shlex.split(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"cannot split command: {exc}") from exc
    if not words:
        raise argparse.ArgumentTypeError("must not be empty")
    return words


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.pytest_selection_diff",
        description=(
            f"Collect pytest tests without and with {ENV_NAME} and list the test IDs that "
            "the options omit. A collection that fails is reported as unmeasured, never as "
            "an empty selection."
        ),
    )
    parser.add_argument("targets", nargs="*", help="pytest paths; put pytest options after --")
    parser.add_argument("--addopts", metavar="VALUE",
                        help=f"{ENV_NAME} value to compare, written --addopts=VALUE when it starts "
                             "with a dash; default: the environment value")
    parser.add_argument("--cwd", type=Path, default=Path("."), help="directory to run pytest in")
    parser.add_argument("--pytest-cmd", type=_command, help="pytest command; default: this python -m pytest")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT_SECONDS,
                        help="seconds allowed for each collection")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 when tests are omitted or a collection is unmeasured")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _run_process(argv: Sequence[str], env: Mapping[str, str], cwd: Path, timeout: float) -> Outcome:
    assert argv and timeout > 0
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.run(list(argv), env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=err, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise RunFault(f"collection timed out after {timeout:g} seconds") from None
        except OSError as exc:
            raise RunFault(f"cannot execute pytest command: {exc.strerror or type(exc).__name__}") from None
        out.seek(0)
        err.seek(0)
        raw_out = out.read(MAX_OUTPUT_BYTES + 1)
        raw_err = err.read(MAX_OUTPUT_BYTES + 1)
    if max(len(raw_out), len(raw_err)) > MAX_OUTPUT_BYTES:
        raise RunFault(f"collection output exceeds {MAX_OUTPUT_BYTES} bytes")
    return proc.returncode, raw_out.decode("utf-8", "replace"), raw_err.decode("utf-8", "replace")


def _summary(lines: Sequence[str]) -> dict[str, int] | None:
    assert len(lines) <= MAX_OUTPUT_LINES
    for line in reversed(lines):
        match = SUMMARY.fullmatch(line.strip())
        if match is None:
            continue
        selected = int(match["selected"] or 0)
        deselected = int(match["deselected"] or 0)
        if match["total"] is not None and int(match["total"]) != selected + deselected:
            return None
        errors = sum(int(count) for count, kind in EXTRA.findall(match["extra"]) if kind.startswith("error"))
        return {"selected": selected, "deselected": deselected, "errors": errors}
    return None


def _selected_ids(code: int, lines: Sequence[str], summary: Mapping[str, int] | None) -> frozenset[str]:
    assert len(lines) <= MAX_OUTPUT_LINES
    if code not in (EXIT_OK, EXIT_NO_TESTS):
        raise ValueError(f"pytest exit code {code}")
    if summary is None:
        raise ValueError("collection summary not recognized")
    if summary["errors"]:
        raise ValueError(f"summary reports {summary['errors']} collection errors")
    ids: list[str] = []
    for line in lines:
        if not line.strip() or SUMMARY.fullmatch(line.strip()):
            break
        if line[0].isspace() or "::" not in line:
            raise ValueError(f"output line {len(ids) + 1} is not a test ID")
        ids.append(line)
    if len(ids) != summary["selected"]:
        raise ValueError(f"listed {len(ids)} test IDs but summary reports {summary['selected']}")
    if code == EXIT_NO_TESTS and ids:
        raise ValueError(f"pytest exit code {code} with selected tests")
    return frozenset(ids)


def _detail(stdout_lines: Sequence[str], stderr_lines: Sequence[str]) -> list[str]:
    errors = [line for line in (*stdout_lines, *stderr_lines) if line.startswith("ERROR")]
    tail = [line for line in stderr_lines if line.strip()][-STDERR_TAIL_LINES:]
    return [line.strip()[:MAX_DETAIL_CHARS] for line in (errors or tail)[:MAX_DETAIL_LINES]]


def _collect(
    runner: Runner, argv: Sequence[str], env: Mapping[str, str], cwd: Path, timeout: float
) -> tuple[frozenset[str] | None, dict[str, Any]]:
    side: dict[str, Any] = {
        "status": "error", "reason": "", "exit_code": None, "selected": None,
        "deselected": None, "errors": None, "detail": [],
    }
    try:
        code, stdout, stderr = runner(argv, env, cwd, timeout)
    except RunFault as exc:
        side["reason"] = str(exc)
        return None, side
    assert type(code) is int and isinstance(stdout, str) and isinstance(stderr, str)
    side["exit_code"] = code
    lines, error_lines = stdout.splitlines(), stderr.splitlines()
    if len(lines) + len(error_lines) > MAX_OUTPUT_LINES:
        side["reason"] = f"collection output exceeds {MAX_OUTPUT_LINES} lines"
        return None, side
    summary = _summary(lines)
    side.update(summary or {})
    try:
        ids = _selected_ids(code, lines, summary)
    except ValueError as exc:
        side.update(reason=str(exc), detail=_detail(lines, error_lines))
        return None, side
    side["status"] = "ok"
    assert side["selected"] == len(ids) and side["errors"] == 0
    return ids, side


def compare_selection(
    argv: Sequence[str], addopts: str, cwd: Path, environ: Mapping[str, str],
    timeout: float = DEFAULT_TIMEOUT_SECONDS, runner: Runner = _run_process,
) -> dict[str, Any]:
    assert argv and all(isinstance(word, str) for word in argv)
    assert isinstance(addopts, str) and isinstance(cwd, Path)
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT_SECONDS
    baseline_env = {key: value for key, value in environ.items() if key != ENV_NAME}
    candidate_env = {**baseline_env, ENV_NAME: addopts}
    baseline_ids, baseline = _collect(runner, argv, baseline_env, cwd, timeout)
    candidate_ids, candidate = _collect(runner, argv, candidate_env, cwd, timeout)
    omitted: list[str] | None = None
    added: list[str] | None = None
    if baseline_ids is not None and candidate_ids is not None:
        omitted = sorted(baseline_ids - candidate_ids)
        added = sorted(candidate_ids - baseline_ids)
        assert len(baseline_ids) - len(omitted) + len(added) == len(candidate_ids)
    measured = omitted is not None
    assert measured == (baseline["status"] == candidate["status"] == "ok")
    return {
        "schema": SCHEMA,
        "status": "measured" if measured else "unmeasured",
        "ok": measured and not omitted,
        "addopts": addopts,
        "command": list(argv),
        "baseline": baseline,
        "candidate": candidate,
        "omitted": omitted,
        "added": added,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"pytest selection diff status={report['status']} ok={report['ok']} addopts={report['addopts']!r}"]
    for name in SIDES:
        side = report[name]
        lines.append(
            f"{name} status={side['status']} exit_code={side['exit_code']} selected={side['selected']} "
            f"deselected={side['deselected']} errors={side['errors']} reason={side['reason'] or 'none'}"
        )
        lines.extend(f"  {line}" for line in side["detail"])
    if report["omitted"] is None:
        lines.append("omitted=unmeasured added=unmeasured")
    else:
        lines.append(f"omitted={len(report['omitted'])} added={len(report['added'])}")
        lines.extend(f"- {test_id}" for test_id in report["omitted"])
        lines.extend(f"+ {test_id}" for test_id in report["added"])
    return "\n".join(lines)


def _execute(args: argparse.Namespace, environ: Mapping[str, str], runner: Runner) -> int:
    addopts = environ.get(ENV_NAME, "") if args.addopts is None else args.addopts
    try:
        shlex.split(addopts)
    except ValueError as exc:
        raise ValueError(f"cannot split {ENV_NAME}: {exc}") from exc
    if not args.cwd.is_dir():
        raise ValueError(f"not a directory: {args.cwd}")
    command = args.pytest_cmd or [sys.executable, "-m", "pytest"]
    argv = [*command, "--collect-only", *args.targets, *FORCED_FLAGS]
    report = compare_selection(argv, addopts, args.cwd, environ, args.timeout, runner)
    text = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, os.environ, _run_process)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


DST_SEEDS = tuple(range(64))
CLEAN_FAULTS = ("none", "all_deselected", "added", "reordered")
ERROR_FAULTS = (
    "collection_error", "usage_error", "timeout", "launch", "no_summary", "count_mismatch",
    "tree_output", "count_lines", "error_exit_zero", "killed", "internal_error", "total_mismatch",
)
FAKE_IDS = ("t/test_a.py::test_one", "t/test_a.py::test_two[x y]", "t/test_b.py::TestB::test_one")
FAKE_PYTEST = f"""\
import os
import sys
import time

assert sys.argv[1] == "--collect-only" and tuple(sys.argv[-2:]) == {FORCED_FLAGS!r}, sys.argv
opts = os.environ.get({ENV_NAME!r}, "")
ids = {FAKE_IDS!r}
if "sleep" in sys.argv:
    time.sleep(30)
if "boom" in opts:
    print(ids[0] + "\\n\\nERROR t/test_b.py - SyntaxError: invalid syntax")
    print("!!!!! Interrupted: 1 error during collection !!!!!")
    print("1 test collected, 1 error in 0.01s")
    sys.exit(2)
kept = [item for item in ids if "-k" not in opts or opts.split()[-1] in item]
gone = len(ids) - len(kept)
print("\\n".join(kept))
if not kept:
    print("no tests collected (%d deselected) in 0.01s" % gone)
    sys.exit(5)
head = "%d/%d tests collected (%d deselected)" % (len(kept), len(ids), gone) if gone else "%d tests collected" % len(kept)
print("\\n" + head + " in 0.01s")
"""


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _fake_stdout(ids: Sequence[str], deselected: int, errors: int = 0, claimed: int | None = None) -> str:
    selected = len(ids) if claimed is None else claimed
    if selected == 0:
        head = "no tests collected" + (f" ({deselected} deselected)" if deselected else "")
    elif deselected:
        head = f"{selected}/{selected + deselected} tests collected ({deselected} deselected)"
    else:
        head = f"{selected} test{'' if selected == 1 else 's'} collected"
    if errors:
        head += f", {errors} error{'' if errors == 1 else 's'}"
    return "".join(f"{test_id}\n" for test_id in ids) + f"\n{head} in 0.01s\n"


def _faulted(fault: str, ids: Sequence[str], deselected: int) -> Outcome:
    assert fault in ERROR_FAULTS
    if fault in ("timeout", "launch"):
        raise RunFault(f"injected {fault}")
    if fault == "collection_error":
        partial = ids[: len(ids) // 2]
        listing = "".join(f"{test_id}\n" for test_id in partial)
        tail = _fake_stdout((), 0, errors=1, claimed=len(partial)).lstrip("\n")
        return 2, f"{listing}\nERROR tests/test_broken.py - SyntaxError\n{tail}", ""
    if fault == "usage_error":
        return 4, "", "ERROR: usage: pytest [options]\npytest: error: unrecognized arguments\n"
    if fault == "no_summary":
        return 0, "".join(f"{test_id}\n" for test_id in ids), ""
    if fault == "count_mismatch":
        return 0, _fake_stdout(ids, deselected, claimed=len(ids) + 1), ""
    if fault == "tree_output":
        return 0, "<Module test_a.py>\n" + _fake_stdout(ids, deselected), ""
    if fault == "count_lines":
        return 0, _fake_stdout(["tests/test_a.py: 1"] * len(ids), 0, claimed=max(len(ids), 1)), ""
    if fault == "error_exit_zero":
        return 0, _fake_stdout(ids, deselected, errors=1), ""
    if fault == "killed":
        return -9, "", ""
    if fault == "total_mismatch":
        return 0, "".join(f"{test_id}\n" for test_id in ids) + f"\n{len(ids)}/{len(ids)} tests collected (1 deselected) in 0.01s\n", ""
    assert fault == "internal_error"
    return 3, _fake_stdout(ids, deselected), "INTERNALERROR> injected\n"


def _fake_runner(
    universe: Sequence[str], listing: Sequence[str], deselected: int, addopts: str,
    side: str, fault: str, calls: list[str],
) -> Runner:
    def run(argv: Sequence[str], env: Mapping[str, str], cwd: Path, timeout: float) -> Outcome:
        name = "candidate" if ENV_NAME in env else "baseline"
        calls.append(name)
        assert env.get(ENV_NAME, addopts) == addopts and tuple(argv[-2:]) == FORCED_FLAGS
        assert "--collect-only" in argv and isinstance(cwd, Path) and timeout > 0
        ids = listing if name == "candidate" else universe
        gone = deselected if name == "candidate" else 0
        if name == side and fault in ERROR_FAULTS:
            return _faulted(fault, ids, gone)
        return (EXIT_OK if ids else EXIT_NO_TESTS), _fake_stdout(ids, gone), ""

    return run


def _dst_seed(seed: int) -> None:
    rng = random.Random(seed)
    faults = (*CLEAN_FAULTS, *ERROR_FAULTS)
    fault = faults[seed % len(faults)]
    universe = [
        f"tests/test_{rng.randrange(4)}.py::test_{index}[{rng.choice(('a b', 'x', '1-2'))}]"
        for index in range(rng.randint(1, 14))
    ]
    kept = [] if fault == "all_deselected" else [item for item in universe if rng.random() < 0.6]
    extra = ["tests/test_extra.py::test_added"] if fault == "added" else []
    listing = [*kept, *extra]
    rng.shuffle(listing)
    side = SIDES[rng.randrange(2)]
    addopts = f"-k seed{seed}"
    environ = {"PATH": "/usr/bin", ENV_NAME: "-k ambient-value-must-not-reach-baseline"}
    argv = ["pytest", "--collect-only", "tests", *FORCED_FLAGS]
    calls: list[str] = []
    runner = _fake_runner(universe, listing, len(universe) - len(kept), addopts, side, fault, calls)
    report = compare_selection(argv, addopts, Path("."), environ, 5.0, runner)
    assert canon(report) == canon(compare_selection(argv, addopts, Path("."), environ, 5.0, runner))
    assert calls == [*SIDES, *SIDES] and report["addopts"] == addopts
    text = format_text(report)
    if fault in ERROR_FAULTS:
        other = SIDES[1 - SIDES.index(side)]
        assert report["status"] == "unmeasured" and not report["ok"], (seed, fault)
        assert report["omitted"] is None and report["added"] is None, (seed, fault)
        assert report[side]["status"] == "error" and report[side]["reason"], (seed, fault)
        assert report[other]["status"] == "ok" and not report[other]["reason"], (seed, fault)
        assert "omitted=unmeasured" in text and "\n- " not in text
        return
    expected = sorted(set(universe) - set(kept))
    assert report["status"] == "measured" and report["ok"] == (not expected), (seed, fault)
    assert report["omitted"] == expected and report["added"] == extra, (seed, fault)
    assert report["baseline"]["selected"] == len(universe) and report["baseline"]["deselected"] == 0
    assert report["candidate"]["selected"] == len(listing)
    assert report["candidate"]["deselected"] == len(expected)
    assert report["candidate"]["exit_code"] == (EXIT_OK if listing else EXIT_NO_TESTS)
    assert all(f"\n- {test_id}" in text for test_id in expected)
    assert fault != "all_deselected" or expected == sorted(universe)


def _dst_parse() -> None:
    plain = "a.py::test_one\na.py::test_two[x y]\n\n2 tests collected in 0.01s\n".splitlines()
    assert _summary(plain) == {"selected": 2, "deselected": 0, "errors": 0}
    assert _selected_ids(0, plain, _summary(plain)) == {"a.py::test_one", "a.py::test_two[x y]"}
    banner = ["a.py::test_one", "", "===== 1/3 tests collected (2 deselected) in 1.25s (0:00:01) ====="]
    assert _summary(banner) == {"selected": 1, "deselected": 2, "errors": 0}
    assert _selected_ids(0, banner, _summary(banner)) == {"a.py::test_one"}
    warned = ["a.py::test_one", "", "== warnings summary ==", "a.py:3", "  a.py:3: Warning: x::y", "1 test collected in 0.01s"]
    assert _selected_ids(0, warned, _summary(warned)) == {"a.py::test_one"}
    empty = ["", "no tests collected (4 deselected) in 0.00s"]
    assert _summary(empty) == {"selected": 0, "deselected": 4, "errors": 0}
    assert _selected_ids(EXIT_NO_TESTS, empty, _summary(empty)) == frozenset()
    broken = ["a.py::test_one", "", "ERROR b.py", "1 test collected, 2 errors in 0.05s"]
    assert _summary(broken) == {"selected": 1, "deselected": 0, "errors": 2}
    assert _summary(["2/5 tests collected (1 deselected) in 0.01s"]) is None
    assert _summary(["3 passed in 0.01s"]) is None and _summary([]) is None
    rejected = (
        (2, broken, "exit code 2"), (0, broken, "2 collection errors"), (0, ["a.py::test_one"], "summary"),
        (0, ["a.py: 1", "", "1 test collected in 0.01s"], "not a test ID"),
        (0, ["", "1 test collected in 0.01s"], "listed 0"),
        (EXIT_NO_TESTS, plain, "with selected tests"),
    )
    for code, lines, needle in rejected:
        try:
            _selected_ids(code, lines, _summary(lines))
        except ValueError as exc:
            assert needle in str(exc), (needle, str(exc))
        else:
            raise AssertionError(f"accepted a failed collection: {needle}")
    assert _detail(["ERROR b.py - boom", "x"], ["warn", "ERROR: usage"]) == ["ERROR b.py - boom", "ERROR: usage"]
    assert _detail([], ["", "one", "two", "three", "four " + "x" * 400]) == ["two", "three", ("four " + "x" * 400)[:MAX_DETAIL_CHARS]]


def _dst_process(root: Path) -> None:
    script = root / "fake_pytest.py"
    script.write_text(FAKE_PYTEST, encoding="utf-8")
    base = ("--pytest-cmd", shlex.join((sys.executable, "-S", str(script))), "--cwd", str(root), "--json", "--strict")
    code, output, errors = _capture(lambda: main((*base, "tests")))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert report["status"] == "measured" and report["addopts"] == os.environ[ENV_NAME] == "-k two"
    assert report["omitted"] == [FAKE_IDS[0], FAKE_IDS[2]] and report["added"] == []
    assert report["baseline"]["selected"] == 3 and report["candidate"]["deselected"] == 2
    code, output, errors = _capture(lambda: main((*base, "--addopts", "boom")))
    report = json.loads(output)
    assert code == 1 and errors == "" and report["status"] == "unmeasured"
    assert report["omitted"] is None and report["baseline"]["status"] == "ok"
    candidate = report["candidate"]
    assert candidate["status"] == "error" and candidate["reason"] == "pytest exit code 2"
    assert (candidate["selected"], candidate["errors"]) == (1, 1)
    assert candidate["detail"] == ["ERROR t/test_b.py - SyntaxError: invalid syntax"]
    code, output, errors = _capture(lambda: main((*base, "--addopts", "-k absent")))
    report = json.loads(output)
    assert code == 1 and report["status"] == "measured" and report["omitted"] == sorted(FAKE_IDS)
    assert report["candidate"]["exit_code"] == EXIT_NO_TESTS and report["candidate"]["deselected"] == 3
    code, output, errors = _capture(lambda: main((*base, "--addopts", "")))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"] and report["omitted"] == []
    code, output, errors = _capture(lambda: main((*base, "--timeout", "0.05", "sleep")))
    report = json.loads(output)
    assert code == 1 and report["status"] == "unmeasured" and report["omitted"] is None
    assert all("timed out after 0.05 seconds" in report[name]["reason"] for name in SIDES)
    missing = ("--pytest-cmd", str(root / "absent-pytest"), "--cwd", str(root))
    code, output, errors = _capture(lambda: main(missing))
    assert code == 0 and errors == "" and "omitted=unmeasured" in output
    assert output.count("cannot execute pytest command") == 2
    code, _, _ = _capture(lambda: main((*missing, "--strict")))
    assert code == 1


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--addopts", "--strict", "--json", "--out", "--timeout"))
    usage: list[tuple[str, ...]] = [("--timeout", value) for value in ("nan", "inf", "0", "-1", "3601", "soon")]
    usage += [("--pytest-cmd", ""), ("--pytest-cmd", "'"), ("--addopts", "'"), ("--cwd", str(root / "absent")), ("--out",)]
    for argv in usage:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    with patch.dict(os.environ, {ENV_NAME: "-k 'unclosed"}):
        code, output, errors = _capture(lambda: main(("--cwd", str(root))))
    assert code == 2 and output == "" and f"cannot split {ENV_NAME}" in errors
    universe = list(FAKE_IDS)
    calls: list[str] = []
    runner = _fake_runner(universe, universe[:1], 2, "-m fast", "candidate", "none", calls)
    target = root / "nested" / "selection.json"
    args = build_parser().parse_args(("--addopts", "-m fast", "--json", "--strict", "--out", str(target), "tests"))
    code, output, errors = _capture(lambda: _execute(args, {}, runner))
    report = json.loads(output)
    assert code == 1 and errors == "" and report["omitted"] == universe[1:]
    assert report["schema"] == SCHEMA and report["command"][-3:] == ["tests", *FORCED_FLAGS]
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    args = build_parser().parse_args(("--addopts", "-m fast", "--", "tests", "-x"))
    code, output, errors = _capture(lambda: _execute(args, {}, runner))
    assert code == 0 and errors == "" and output == format_text(report) + "\n"
    assert output.endswith(f"omitted=2 added=0\n- {universe[1]}\n- {universe[2]}\n")
    args.strict = True
    runner = _fake_runner(universe, universe, 0, "-m fast", "baseline", "collection_error", calls)
    code, output, errors = _capture(lambda: _execute(args, {}, runner))
    assert code == 1 and errors == "" and "baseline status=error exit_code=2" in output
    assert "  ERROR tests/test_broken.py - SyntaxError" in output and "omitted=unmeasured" in output
    defaults = build_parser().parse_args(())
    assert defaults.targets == [] and defaults.addopts is None and defaults.pytest_cmd is None
    assert defaults.timeout == DEFAULT_TIMEOUT_SECONDS and defaults.cwd == Path(".")
    assert build_parser().parse_args(("--addopts=-x",)).addopts == "-x"
    assert not defaults.strict and not defaults.json and defaults.out is None


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert len(DST_SEEDS) % len((*CLEAN_FAULTS, *ERROR_FAULTS)) == 0
    _dst_parse()
    for seed in DST_SEEDS:
        _dst_seed(seed)
    with patch.dict(os.environ, {ENV_NAME: "-k two"}):
        _dst_process(root)
        _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())

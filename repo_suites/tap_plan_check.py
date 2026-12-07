from __future__ import annotations

import argparse
import io
import json
import random
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_STREAMS = 256
MAX_STREAM_BYTES = 8 << 20
MAX_LINES = 200_000
MAX_NUMBER = 999_999_999
MAX_LISTED = 16
STDIN_LABEL = "-"
DST_SEEDS = tuple(range(24))
FINDINGS = (
    "missing_plan",
    "duplicate_plan",
    "misplaced_plan",
    "empty_plan",
    "unexpected_plan_count",
    "bail_out",
    "truncated_run",
    "missing_tests",
    "extra_tests",
    "duplicate_test_number",
    "test_number_out_of_range",
    "plan_ok_mismatch",
)
CASES: dict[str, tuple[str, tuple[str, ...]]] = {
    "leading_plan": ("TAP version 13\n1..3\nok 1 - a\nok 2 - b # SKIP no db\nok 3\n", ()),
    "trailing_plan": ("ok 1\nok 2\n1..2\n", ()),
    "unnumbered": ("1..2\nok\nok - second\n", ()),
    "subtest_noise": ("1..1\n    1..2\n    ok 1\n    ok 2\nok 1 - sub\n# diag\n", ()),
    "died_before_last": ("1..3\nok 1\nok 2\n", ("truncated_run", "plan_ok_mismatch")),
    "died_before_trailing_plan": ("ok 1\nok 2\n", ("missing_plan",)),
    "repeated_number": ("1..3\nok 1\nok 2\nok 2\n", ("duplicate_test_number",)),
    "empty_stream": ("", ("missing_plan",)),
    "failed_test": ("1..2\nok 1\nnot ok 2 - boom\n", ("plan_ok_mismatch",)),
    "todo_failure": ("1..1\nnot ok 1 # TODO later\n", ("plan_ok_mismatch",)),
    "skipped_middle": ("1..3\nok 1\nok 3\n", ("missing_tests", "plan_ok_mismatch")),
    "extra_test": (
        "1..1\nok 1\nok 2\n",
        ("extra_tests", "test_number_out_of_range", "plan_ok_mismatch"),
    ),
    "second_plan": ("1..1\nok 1\n1..1\n", ("duplicate_plan",)),
    "plan_mid_run": ("ok 1\n1..2\nok 2\n", ("misplaced_plan",)),
    "skip_all": ("1..0 # SKIP no tests\n", ("empty_plan",)),
    "bail_out": (
        "1..2\nok 1\nBail out! db down\n",
        ("bail_out", "truncated_run", "plan_ok_mismatch"),
    ),
}
Reader = Callable[[Path], bytes]
_PLAN = re.compile(r"1\.\.(\d+)[ \t]*(?:#.*)?", re.ASCII)
_TEST = re.compile(r"(not )?ok(?![^ \t])(?:[ \t]+(\d+)\b)?(.*)", re.ASCII)
_DIRECTIVE = re.compile(r"(?<!\\)#[ \t]*(skip|todo)", re.ASCII | re.IGNORECASE)


def _test_count(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 9:
        raise argparse.ArgumentTypeError(f"must be an integer between 0 and {MAX_NUMBER}")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.tap_plan_check",
        description="Check TAP streams against their declared plan.",
        epilog="A stream is accepted only when it declares exactly one plan and the plan count "
        "equals the ok lines seen. A run that stops before the last planned test, repeats a "
        "test number or emits no plan is rejected. Without streams the built-in cases are "
        "checked. Exit codes: 0 report written, 1 rejected or unmeasured stream with --strict, "
        "2 input error.",
    )
    parser.add_argument(
        "streams", nargs="*", type=Path, metavar="STREAM",
        help="TAP stream file, or - for standard input; default: built-in cases",
    )
    parser.add_argument(
        "--expect-count", type=_test_count, metavar="N",
        help="reject a plan that declares a different test count",
    )
    parser.add_argument("--allow-empty", action="store_true", help="accept a 1..0 plan with no test lines")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every stream is accepted")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _bounded(digits: str) -> int:
    assert digits.isascii() and digits.isdigit()
    significant = digits.lstrip("0")
    return int(significant or "0") if len(significant) <= 9 else MAX_NUMBER + 1


def _count_test(facts: dict[str, Any], test: re.Match[str]) -> None:
    numbers = facts["numbers"]
    numbers.append(len(numbers) + 1 if test[2] is None else _bounded(test[2]))
    facts["not_ok_lines" if test[1] else "ok_lines"] += 1
    directive = _DIRECTIVE.search(test[3])
    if directive is not None:
        facts[directive[1].lower() + "_lines"] += 1


def scan_stream(text: str) -> dict[str, Any]:
    assert isinstance(text, str)
    lines = text.split("\n")
    if len(lines) > MAX_LINES + 1:
        raise ValueError(f"TAP stream exceeds {MAX_LINES} lines")
    facts: dict[str, Any] = {
        "lines": len(lines) - (lines[-1] == ""),
        "plans": [],
        "tests_before_plan": 0,
        "numbers": [],
        "ok_lines": 0,
        "not_ok_lines": 0,
        "skip_lines": 0,
        "todo_lines": 0,
        "bail_out": None,
    }
    for raw in lines:
        line = raw.removesuffix("\r")
        plan = _PLAN.fullmatch(line)
        test = None if plan is not None else _TEST.fullmatch(line)
        if plan is not None:
            if not facts["plans"]:
                facts["tests_before_plan"] = len(facts["numbers"])
            facts["plans"].append(_bounded(plan[1]))
        elif test is not None:
            _count_test(facts, test)
        elif facts["bail_out"] is None and line[:9].lower() == "bail out!":
            facts["bail_out"] = line[9:].strip()
    assert len(facts["numbers"]) == facts["ok_lines"] + facts["not_ok_lines"] <= facts["lines"]
    assert facts["tests_before_plan"] <= len(facts["numbers"])
    return facts


def _findings(facts: dict[str, Any], expect_count: int | None, allow_empty: bool) -> list[str]:
    plans, numbers = facts["plans"], facts["numbers"]
    seen = set(numbers)
    found = set()
    if not plans:
        found.add("missing_plan")
        if any(number < 1 for number in seen):
            found.add("test_number_out_of_range")
    else:
        plan = plans[0]
        if len(plans) > 1:
            found.add("duplicate_plan")
        if 0 < facts["tests_before_plan"] < len(numbers):
            found.add("misplaced_plan")
        if plan == 0 and not allow_empty:
            found.add("empty_plan")
        if expect_count is not None and plan != expect_count:
            found.add("unexpected_plan_count")
        if len(numbers) < plan:
            found.add("missing_tests" if plan in seen else "truncated_run")
        if len(numbers) > plan:
            found.add("extra_tests")
        if any(not 1 <= number <= plan for number in seen):
            found.add("test_number_out_of_range")
        if facts["ok_lines"] != plan:
            found.add("plan_ok_mismatch")
    if facts["bail_out"] is not None:
        found.add("bail_out")
    if len(seen) < len(numbers):
        found.add("duplicate_test_number")
    return [code for code in FINDINGS if code in found]


def _row(
    label: str, facts: dict[str, Any], findings: list[str], error: str | None,
    expected: Sequence[str],
) -> dict[str, Any]:
    plans, numbers = facts["plans"], facts["numbers"]
    plan = plans[0] if plans else None
    before = facts["tests_before_plan"]
    seen = set(numbers)
    position = None
    if plan is not None:
        position = "head" if before == 0 else "tail" if before == len(numbers) else "middle"
    probe_end = 0 if plan is None else min(plan, len(seen) + MAX_LISTED)
    missing = [number for number in range(1, probe_end + 1) if number not in seen]
    repeated = sorted(number for number, count in Counter(numbers).items() if count > 1)
    assert set(findings) <= set(FINDINGS) and set(expected) <= set(FINDINGS)
    return {
        "stream": label,
        "accepted": None if error is not None else not findings,
        "error": error,
        "plan": plan,
        "plan_lines": len(plans),
        "plan_position": position,
        "lines": facts["lines"],
        "tests_seen": len(numbers),
        "ok_lines": facts["ok_lines"],
        "not_ok_lines": facts["not_ok_lines"],
        "skip_lines": facts["skip_lines"],
        "todo_lines": facts["todo_lines"],
        "last_number": numbers[-1] if numbers else None,
        "missing_numbers": missing[:MAX_LISTED],
        "duplicate_numbers": repeated[:MAX_LISTED],
        "bail_out": facts["bail_out"],
        "findings": findings,
        "expected_findings": list(expected),
        "ok": error is None and findings == list(expected),
    }


def check_stream(
    label: str, text: str, *, expect_count: int | None = None, allow_empty: bool = False,
    expected: Sequence[str] = (),
) -> dict[str, Any]:
    assert label and isinstance(text, str)
    assert expect_count is None or 0 <= expect_count <= MAX_NUMBER
    facts = scan_stream(text)
    row = _row(label, facts, _findings(facts, expect_count, allow_empty), None, expected)
    if row["accepted"]:
        assert row["plan"] == row["ok_lines"] == row["tests_seen"] and row["plan_lines"] == 1
        assert row["not_ok_lines"] == 0 and row["bail_out"] is None
        assert not row["missing_numbers"] and not row["duplicate_numbers"]
        assert allow_empty or row["plan"] > 0
        assert expect_count is None or row["plan"] == expect_count
    return row


def read_stream(path: Path) -> bytes:
    if str(path) == STDIN_LABEL:
        raw = sys.stdin.buffer.read(MAX_STREAM_BYTES + 1)
    else:
        with path.open("rb") as handle:
            raw = handle.read(MAX_STREAM_BYTES + 1)
    if len(raw) > MAX_STREAM_BYTES:
        raise ValueError(f"TAP stream exceeds {MAX_STREAM_BYTES} bytes: {path}")
    return raw


def _summarize(mode: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    assert mode in ("streams", "probe") and 0 < len(rows) <= MAX_STREAMS
    accepted = sum(row["accepted"] is True for row in rows)
    rejected = sum(row["accepted"] is False for row in rows)
    return {
        "schema": SCHEMA,
        "mode": mode,
        "stream_count": len(rows),
        "accepted_count": accepted,
        "rejected_count": rejected,
        "unmeasured_count": len(rows) - accepted - rejected,
        "streams": rows,
        "ok": all(row["ok"] for row in rows),
    }


def build_report(
    paths: Sequence[Path], *, expect_count: int | None = None, allow_empty: bool = False,
    reader: Reader = read_stream,
) -> dict[str, Any]:
    if not 1 <= len(paths) <= MAX_STREAMS:
        raise ValueError(f"expected between 1 and {MAX_STREAMS} TAP streams")
    labels = [str(path) for path in paths]
    if labels.count(STDIN_LABEL) > 1:
        raise ValueError("standard input can be named only once")
    for path, label in zip(paths, labels, strict=True):
        if label != STDIN_LABEL and not path.is_file():
            raise ValueError(f"TAP stream is not a file: {path}")
    rows = []
    for path, label in zip(paths, labels, strict=True):
        try:
            raw = reader(path)
        except OSError as exc:
            rows.append(_row(label, scan_stream(""), [], str(exc) or type(exc).__name__, ()))
            continue
        text = raw.decode("utf-8", "replace")
        rows.append(check_stream(label, text, expect_count=expect_count, allow_empty=allow_empty))
    report = _summarize("streams", rows)
    assert report["ok"] == (report["accepted_count"] == len(paths))
    return report


def probe_report() -> dict[str, Any]:
    rows = [
        check_stream(f"builtin:{name}", text, expected=expected)
        for name, (text, expected) in CASES.items()
    ]
    return _summarize("probe", rows)


def format_text(report: dict[str, Any]) -> str:
    lines = [
        "Repo suites TAP plan check",
        f"mode={report['mode']} streams={report['stream_count']} "
        f"accepted={report['accepted_count']} rejected={report['rejected_count']} "
        f"unmeasured={report['unmeasured_count']} ok={report['ok']}",
    ]
    for row in report["streams"]:
        status = "UNMEASURED" if row["accepted"] is None else "ACCEPT" if row["accepted"] else "REJECT"
        plan = "none" if row["plan"] is None else row["plan"]
        line = (
            f"{status} {row['stream']} plan={plan} tests={row['tests_seen']} "
            f"ok={row['ok_lines']} not_ok={row['not_ok_lines']} "
            f"findings={','.join(row['findings']) or 'none'}"
        )
        if report["mode"] == "probe":
            line += f" probe={'PASS' if row['ok'] else 'FAIL'}"
        lines.append(line)
        if row["error"] is not None:
            lines.append(f"  error={row['error']}")
    return "\n".join(lines)


def _report_for(args: argparse.Namespace) -> dict[str, Any]:
    if args.streams:
        return build_report(args.streams, expect_count=args.expect_count, allow_empty=args.allow_empty)
    if args.expect_count is not None or args.allow_empty:
        raise ValueError("--expect-count and --allow-empty need at least one TAP stream")
    return probe_report()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _report_for(args)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _joined(lines: Sequence[str | None]) -> str:
    return "".join(line + "\n" for line in lines if line is not None)


def _dst_cases() -> None:
    report = probe_report()
    rows = {row["stream"].removeprefix("builtin:"): row for row in report["streams"]}
    assert report["ok"] and report["mode"] == "probe" and tuple(rows) == tuple(CASES)
    assert all(rows[name]["findings"] == list(expected) for name, (_, expected) in CASES.items())
    assert report["accepted_count"] == sum(not expected for _, expected in CASES.values()) == 4
    assert report["unmeasured_count"] == 0 and canon(report) == canon(probe_report())
    died, repeated = rows["died_before_last"], rows["repeated_number"]
    assert died["plan"] == 3 and died["last_number"] == 2 and died["missing_numbers"] == [3]
    assert repeated["plan"] == repeated["ok_lines"] == repeated["tests_seen"] == 3
    assert repeated["duplicate_numbers"] == [2] and repeated["accepted"] is False
    assert rows["died_before_trailing_plan"]["plan"] is None
    assert rows["leading_plan"]["plan_position"] == "head" and rows["leading_plan"]["skip_lines"] == 1
    assert rows["trailing_plan"]["plan_position"] == "tail"
    assert rows["plan_mid_run"]["plan_position"] == "middle"
    assert rows["todo_failure"]["todo_lines"] == 1 and rows["bail_out"]["bail_out"] == "db down"
    assert rows["subtest_noise"]["tests_seen"] == 1 and rows["subtest_noise"]["lines"] == 6
    assert check_stream("empty", CASES["skip_all"][0], allow_empty=True)["accepted"]
    counted = check_stream("count", CASES["trailing_plan"][0], expect_count=3)
    assert counted["findings"] == ["unexpected_plan_count"]
    assert check_stream("count", CASES["trailing_plan"][0], expect_count=2)["accepted"]


def _dst_bounds() -> None:
    huge = "9" * 5000
    row = check_stream("plan", f"1..{huge}\nok 1\n")
    assert row["plan"] == MAX_NUMBER + 1 and len(row["missing_numbers"]) == MAX_LISTED
    assert row["findings"] == ["truncated_run", "plan_ok_mismatch"]
    row = check_stream("number", f"1..1\nok {huge}\n")
    assert row["findings"] == ["test_number_out_of_range"] and row["last_number"] == MAX_NUMBER + 1
    assert check_stream("zero", "ok 0\n")["findings"] == ["missing_plan", "test_number_out_of_range"]
    assert check_stream("padded", "1..002\nok 01\nok 2\n")["accepted"]
    assert check_stream("words", "1..1\nokay 1\nok1\nnot okay\nok 1\n")["accepted"]
    assert check_stream("bare-cr", "1..1\rok 1\n")["findings"] == ["missing_plan"]
    assert scan_stream("\n" * MAX_LINES)["lines"] == MAX_LINES
    try:
        scan_stream("\n" * (MAX_LINES + 1))
    except ValueError as exc:
        assert "lines" in str(exc)
    else:
        raise AssertionError("unbounded stream accepted")


def _dst_stream(rng: random.Random, trailing: bool) -> tuple[list[str], list[int]]:
    count = rng.randint(2, 12)
    lines = ["TAP version 13"] if trailing else ["TAP version 13", f"1..{count}"]
    positions = []
    for number in range(1, count + 1):
        if rng.random() < 0.3:
            lines.append(f"# note {rng.randrange(100)}")
        if rng.random() < 0.2:
            lines.extend(("    ok 1 - nested", "    1..1"))
        label = "" if rng.random() < 0.15 else f" {number}"
        directive = " # SKIP offline" if rng.random() < 0.2 else ""
        positions.append(len(lines))
        lines.append(f"ok{label} - case {rng.randrange(1000)}{directive}")
    if trailing:
        lines.append(f"1..{count}")
    assert len(positions) == count and len(lines) <= 4 * count + 2
    return lines, positions


def _dst_truncation(rng: random.Random) -> None:
    for trailing in (False, True):
        lines, positions = _dst_stream(rng, trailing)
        text = _joined(lines)
        assert text.isascii()
        full = check_stream("full", text)
        assert full["accepted"] and full["plan"] == full["ok_lines"] == len(positions)
        assert full["plan_position"] == ("tail" if trailing else "head")
        assert check_stream("crlf", text.replace("\n", "\r\n"))["accepted"]
        for keep in range(len(lines)):
            died = check_stream("died", _joined(lines[:keep]))
            cut_plan = trailing or keep < 2
            assert died["findings"] == (["missing_plan"] if cut_plan else ["truncated_run", "plan_ok_mismatch"])
        floor = len(text) - 1 if trailing else len(_joined(lines[: positions[-1]])) + 2
        for cut in range(len(text)):
            accepted = check_stream("cut", text[:cut])["accepted"]
            assert not accepted or cut >= floor
            assert accepted or not trailing or cut < floor


def _dst_mutations(rng: random.Random) -> None:
    for trailing in (False, True):
        lines, positions = _dst_stream(rng, trailing)
        first, second = rng.sample(range(len(positions)), 2)
        plan_at = len(lines) - 1 if trailing else 1

        def mutated(index: int, line: str | None, lines: list[str] = lines) -> dict[str, Any]:
            changed: list[str | None] = [*lines]
            changed[index] = line
            return check_stream("mutated", _joined(changed))

        repeat = mutated(positions[second], f"ok {first + 1} - repeated")
        assert repeat["findings"] == ["duplicate_test_number"]
        assert repeat["plan"] == repeat["ok_lines"] == repeat["tests_seen"]
        assert repeat["duplicate_numbers"] == [first + 1]
        failed = mutated(positions[first], "not " + lines[positions[first]])
        assert failed["findings"] == ["plan_ok_mismatch"] and failed["not_ok_lines"] == 1
        assert mutated(plan_at, None)["findings"] == ["missing_plan"]
        dropped = mutated(positions[first], None)
        assert not dropped["accepted"] and "plan_ok_mismatch" in dropped["findings"]
        assert check_stream("plans", _joined([*lines, lines[plan_at]]))["findings"] == ["duplicate_plan"]
        extra = check_stream("extra", _joined([*lines, f"ok {first + 1}"]))
        assert {"extra_tests", "duplicate_test_number", "plan_ok_mismatch"} <= set(extra["findings"])
        assert ("misplaced_plan" in extra["findings"]) == trailing


def _dst_reader_faults(root: Path) -> None:
    paths = [root / f"stream-{index}.tap" for index in range(3)]
    for path in paths:
        path.write_text(CASES["leading_plan"][0], encoding="utf-8")
    calls = []

    def failing(path: Path) -> bytes:
        calls.append(path.name)
        if len(calls) == 2:
            raise OSError("injected stream read failure")
        return read_stream(path)

    report = build_report(paths, reader=failing)
    assert calls == [path.name for path in paths] and not report["ok"]
    assert [row["accepted"] for row in report["streams"]] == [True, None, True]
    assert report["unmeasured_count"] == 1 and report["rejected_count"] == 0
    unmeasured = report["streams"][1]
    assert unmeasured["error"] == "injected stream read failure" and not unmeasured["findings"]
    assert "UNMEASURED" in format_text(report) and "error=injected" in format_text(report)
    size = len(CASES["leading_plan"][0])
    died = build_report(paths, reader=lambda path: read_stream(path)[: size - 5])
    assert died["rejected_count"] == 3 and not died["ok"]
    assert all(row["findings"] == ["truncated_run", "plan_ok_mismatch"] for row in died["streams"])
    binary = build_report(paths[:1], reader=lambda path: b"1..1\nok 1 - \xff\x00\n")
    assert binary["ok"] and binary["streams"][0]["accepted"] is True
    assert build_report(paths) == build_report(paths) and build_report(paths)["ok"]
    for invalid in ((), (root,), (root / "absent.tap",), (Path("-"), Path("-"))):
        try:
            build_report(invalid)
        except ValueError:
            continue
        raise AssertionError("invalid stream selection accepted")


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--expect-count", "--allow-empty"))
    target = root / "nested" / "report.json"
    code, output, errors = _capture(("--json", "--strict", "--out", str(target)))
    report = json.loads(output)
    assert code == 0 and not errors and report["ok"] and report["stream_count"] == len(CASES)
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    code, output, errors = _capture(())
    assert code == 0 and not errors and "REJECT builtin:died_before_last" in output
    assert "probe=PASS" in output and "probe=FAIL" not in output
    good, died, empty = root / "good.tap", root / "died.tap", root / "empty.tap"
    good.write_text(CASES["trailing_plan"][0], encoding="utf-8")
    died.write_text(CASES["died_before_last"][0], encoding="utf-8")
    empty.write_text(CASES["skip_all"][0], encoding="utf-8")
    code, output, errors = _capture((str(good), "--strict", "--json", "--expect-count", "2"))
    assert code == 0 and not errors and json.loads(output)["accepted_count"] == 1
    code, output, errors = _capture((str(good), "--strict", "--json", "--expect-count", "3"))
    assert code == 1 and json.loads(output)["streams"][0]["findings"] == ["unexpected_plan_count"]
    code, output, errors = _capture((str(good), str(died), "--strict", "--json"))
    report = json.loads(output)
    assert code == 1 and not errors and not report["ok"] and report["mode"] == "streams"
    assert [row["accepted"] for row in report["streams"]] == [True, False]
    code, output, errors = _capture((str(good), str(died)))
    assert code == 0 and not errors and f"ACCEPT {good} plan=2 tests=2 ok=2" in output
    assert f"REJECT {died} plan=3 tests=2 ok=2 not_ok=0 findings=truncated_run,plan_ok_mismatch" in output
    assert _capture((str(empty), "--strict"))[0] == 1
    assert _capture((str(empty), "--strict", "--allow-empty"))[0] == 0
    piped = io.TextIOWrapper(io.BytesIO(CASES["repeated_number"][0].encode("utf-8")))
    with patch.object(sys, "stdin", piped):
        code, output, errors = _capture(("-", "--strict", "--json"))
    row = json.loads(output)["streams"][0]
    assert code == 1 and not errors and row["stream"] == STDIN_LABEL
    assert row["findings"] == ["duplicate_test_number"]


def _dst_cli_errors(root: Path) -> None:
    good = root / "bounded.tap"
    good.write_text(CASES["leading_plan"][0], encoding="utf-8")
    invalid = (
        (str(root / "absent.tap"),),
        (str(root),),
        ("-", "-"),
        ("--expect-count", "2"),
        ("--allow-empty",),
        (str(good), "--expect-count", "-1"),
        (str(good), "--expect-count", "1" * 10),
        (str(good), "--expect-count", "two"),
        (str(good), "--out", str(good / "report.txt")),
        ("--unknown",),
    )
    for argv in invalid:
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors, argv
    with patch(f"{__name__}.MAX_STREAM_BYTES", len(CASES["leading_plan"][0]) - 1):
        code, output, errors = _capture((str(good),))
    assert code == 2 and not output and "bytes" in errors
    assert _capture((str(good), "--strict"))[0] == 0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_cases()
    _dst_bounds()
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        _dst_truncation(rng)
        _dst_mutations(rng)
    with tempfile.TemporaryDirectory(prefix="dst-tap-plan-check-", dir=root) as raw:
        workspace = Path(raw)
        _dst_reader_faults(workspace)
        _dst_cli(workspace)
        _dst_cli_errors(workspace)
    args = build_parser().parse_args(())
    assert args.streams == [] and args.expect_count is None and args.out is None
    assert not args.allow_empty and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import Counter
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_LOGS = 64
MAX_LOG_BYTES = 64 << 20
MAX_LINES = 2_000_000
MAX_LINE_CHARS = 4096
MAX_BINARIES = 4096
MAX_TESTS = 500_000
MAX_REQUIRED = 10_000
MAX_REQUIRE_FILE_BYTES = 4 << 20
MAX_NAME_CHARS = 1024
MAX_DETAIL_NAMES = 5
STDIN = "-"
COUNT_KEYS = ("passed", "failed", "ignored", "measured")
SUMMARY_KEYS = (*COUNT_KEYS, "filtered_out")
EXECUTED_KEYS = ("passed", "failed", "measured")
WORD_STATUS = {"ok": "passed", "FAILED": "failed", "ignored": "ignored", "bench": "measured"}
RANK = {"passed": 0, "measured": 1, "ignored": 2, "failed": 3}
PANIC_SUFFIX = " - should panic"
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
RUNNING = re.compile(r"running (\d{1,9}) tests?")
TEST = re.compile(r"test (.+?) \.\.\. (?:(ok|FAILED)(?: <[^<>]*>)?|(ignored)(?:, .*)?|(bench): .*)")
RESULT = re.compile(
    r"test result: (ok|FAILED)\. (\d{1,9}) passed; (\d{1,9}) failed; (\d{1,9}) ignored; "
    r"(\d{1,9}) measured; (\d{1,9}) filtered out(?:; finished in .*)?"
)
RUN_HEADER = re.compile(r"\s*Running (.+?)(?: \(([^()]+)\))?")
DOC_HEADER = re.compile(r"\s*Doc-tests (.+)")
Finding = dict[str, str]


@dataclass
class _Section:
    log: str
    index: int
    label: str
    executable: str | None
    declared: int
    subject: str
    tests: list[tuple[str, str]] = field(default_factory=list)
    result: str | None = None
    summary: dict[str, int] = field(default_factory=dict)


@dataclass
class _Scan:
    log: str
    sections: list[_Section] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    current: _Section | None = None
    header: tuple[str, str | None] | None = None
    stray: int = 0
    tests: int = 0


def _finding(reason: str, subject: str, detail: str) -> Finding:
    assert reason and subject and detail
    return {"reason": reason, "subject": subject, "detail": detail}


def _normal_name(raw: str) -> str:
    return raw.strip().removesuffix(PANIC_SUFFIX).strip()


def _name_list(names: Sequence[str]) -> str:
    shown = ", ".join(names[:MAX_DETAIL_NAMES])
    extra = len(names) - MAX_DETAIL_NAMES
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def _counts(section: _Section) -> dict[str, int]:
    if section.result is not None:
        assert section.summary.keys() == set(SUMMARY_KEYS)
        return section.summary
    counted = Counter(status for _, status in section.tests)
    return {**{key: counted[key] for key in COUNT_KEYS}, "filtered_out": 0}


def _open_section(scan: _Scan, declared: int) -> None:
    if len(scan.sections) >= MAX_BINARIES:
        raise ValueError(f"{scan.log}: more than {MAX_BINARIES} test binaries")
    index = len(scan.sections)
    label, executable = scan.header or (f"binary-{index}", None)
    scan.header = None
    subject = f"{scan.log}#{index}:{label}"
    scan.current = _Section(scan.log, index, label, executable, declared, subject)
    scan.sections.append(scan.current)


def _outside(scan: _Scan, line: str) -> None:
    if line.startswith("test "):
        if RESULT.fullmatch(line):
            scan.findings.append(_finding("orphan_result", scan.log, "test result line outside a section"))
        elif TEST.fullmatch(line):
            scan.stray += 1
        return
    doc = DOC_HEADER.fullmatch(line) if "Doc-tests " in line else None
    run = RUN_HEADER.fullmatch(line) if "Running " in line else None
    if doc:
        scan.header = (f"doc-tests {doc[1]}", None)
    elif run:
        scan.header = (run[1], run[2])


def _step(scan: _Scan, line: str) -> None:
    running = RUNNING.fullmatch(line) if line.startswith("running ") else None
    if running:
        _open_section(scan, int(running[1]))
        return
    section = scan.current
    if section is None:
        _outside(scan, line)
        return
    if not line.startswith("test "):
        return
    test = TEST.fullmatch(line)
    if test:
        scan.tests += 1
        if scan.tests > MAX_TESTS:
            raise ValueError(f"{scan.log}: more than {MAX_TESTS} test lines")
        section.tests.append((_normal_name(test[1]), WORD_STATUS[test[2] or test[3] or test[4]]))
        return
    result = RESULT.fullmatch(line)
    if result:
        section.result = result[1]
        section.summary = dict(zip(SUMMARY_KEYS, map(int, result.groups()[1:]), strict=True))
        scan.current = None


def parse_log(log: str, text: str) -> _Scan:
    assert isinstance(log, str) and log
    assert isinstance(text, str)
    if text.count("\n") >= MAX_LINES:
        raise ValueError(f"{log}: more than {MAX_LINES} lines")
    scan = _Scan(log)
    for raw in text.split("\n"):
        if len(raw) <= MAX_LINE_CHARS:
            _step(scan, (ANSI.sub("", raw) if "\x1b" in raw else raw).rstrip())
    assert len(scan.sections) <= MAX_BINARIES and scan.tests <= MAX_TESTS
    assert scan.current is None or scan.current is scan.sections[-1]
    return scan


def _section_findings(section: _Section, deny_failures: bool) -> list[Finding]:
    findings: list[Finding] = []
    counted = Counter(status for _, status in section.tests)
    if section.result is None:
        detail = f"running {section.declared} tests has no test result line"
        findings.append(_finding("truncated", section.subject, detail))
    else:
        summary = section.summary
        mismatches = [f"{key}: result={summary[key]} lines={counted[key]}"
                      for key in COUNT_KEYS if summary[key] != counted[key]]
        total = sum(summary[key] for key in COUNT_KEYS)
        if total != section.declared:
            mismatches.append(f"running={section.declared} result_total={total}")
        if (section.result == "ok") != (summary["failed"] == 0):
            mismatches.append(f"result={section.result} failed={summary['failed']}")
        if mismatches:
            findings.append(_finding("count_mismatch", section.subject, "; ".join(mismatches)))
    names = Counter(name for name, _ in section.tests)
    duplicates = sorted(name for name, count in names.items() if count > 1)
    if duplicates:
        findings.append(_finding("duplicate_test", section.subject, _name_list(duplicates)))
    failed = sorted({name for name, status in section.tests if status == "failed"})
    if deny_failures and (failed or _counts(section)["failed"] > 0):
        detail = _name_list(failed) or f"{_counts(section)['failed']} failed"
        findings.append(_finding("test_failed", section.subject, detail))
    return findings


def _log_findings(scan: _Scan, deny_failures: bool) -> list[Finding]:
    findings = list(scan.findings)
    for section in scan.sections:
        findings.extend(_section_findings(section, deny_failures))
    matched = sum(section.declared for section in scan.sections)
    counts = [_counts(section) for section in scan.sections]
    executed = sum(row[key] for row in counts for key in EXECUTED_KEYS)
    filtered = sum(row["filtered_out"] for row in counts)
    if not scan.sections:
        findings.append(_finding("no_test_binaries", scan.log, "no 'running N tests' section found"))
    elif matched == 0:
        detail = f"0 tests matched in {len(scan.sections)} test binaries; {filtered} filtered out"
        findings.append(_finding("filter_matched_zero", scan.log, detail))
    elif executed == 0:
        findings.append(_finding("zero_tests_run", scan.log, f"{matched} tests matched; none ran"))
    return findings


def _required_rows(required: Sequence[str], scans: Sequence[_Scan]) -> list[dict[str, Any]]:
    hits: dict[str, list[tuple[str, str]]] = {name: [] for name in required}
    filtered = 0
    for scan in scans:
        for section in scan.sections:
            filtered += _counts(section)["filtered_out"]
            for name, status in section.tests:
                if name in hits:
                    hits[name].append((status, section.subject))
    rows: list[dict[str, Any]] = []
    for name in required:
        seen = hits[name]
        worst = max((status for status, _ in seen), key=RANK.__getitem__, default=None)
        absent = "filtered_out" if filtered else "missing"
        status = absent if worst is None else "ok" if worst == "passed" else worst
        rows.append({"name": name, "status": status, "binaries": sorted({subject for _, subject in seen})})
    return rows


def _binary_row(section: _Section) -> dict[str, Any]:
    return {
        "log": section.log, "index": section.index, "label": section.label,
        "executable": section.executable, "declared": section.declared, "result": section.result,
        "test_lines": len(section.tests), **_counts(section),
    }


def evaluate(
    logs: Sequence[tuple[str, str]], required: Sequence[str] = (), deny_failures: bool = False
) -> dict[str, Any]:
    assert 0 < len(logs) <= MAX_LOGS and len({log for log, _ in logs}) == len(logs)
    assert len(required) <= MAX_REQUIRED
    names = sorted({_normal_name(name) for name in required})
    assert all(names) and all(len(name) <= MAX_NAME_CHARS for name in names)
    scans = [parse_log(log, text) for log, text in logs]
    findings = [item for scan in scans for item in _log_findings(scan, deny_failures)]
    rows = _required_rows(names, scans)
    for row in rows:
        if row["status"] != "ok":
            detail = ", ".join(row["binaries"]) or "not reported by any test binary"
            findings.append(_finding(f"required_{row['status']}", row["name"], detail))
    binaries = [_binary_row(section) for scan in scans for section in scan.sections]
    totals = {key: sum(row[key] for row in binaries) for key in ("declared", "test_lines", *SUMMARY_KEYS)}
    totals |= {"binaries": len(binaries), "stray_test_lines": sum(scan.stray for scan in scans)}
    assert all(row["status"] == "ok" for row in rows) or findings
    return {
        "schema": SCHEMA, "ok": not findings, "logs": [log for log, _ in logs], "totals": totals,
        "binaries": binaries, "required": rows, "findings": findings,
    }


def format_text(report: dict[str, Any]) -> str:
    totals = report["totals"]
    counts = " ".join(f"{key}={totals[key]}" for key in SUMMARY_KEYS)
    lines = [
        f"{'PASS' if report['ok'] else 'FAIL'} logs={len(report['logs'])} "
        f"binaries={totals['binaries']} matched={totals['declared']} {counts} "
        f"required={len(report['required'])} findings={len(report['findings'])}"
    ]
    for row in report["binaries"]:
        counts = " ".join(f"{key}={row[key]}" for key in SUMMARY_KEYS)
        lines.append(f"binary log={json.dumps(row['log'])} index={row['index']} label={json.dumps(row['label'])} "
                     f"result={row['result'] or 'none'} running={row['declared']} {counts}")
    for row in report["required"]:
        lines.append(f"required name={json.dumps(row['name'])} status={row['status']}")
    for item in report["findings"]:
        lines.append(f"finding reason={item['reason']} subject={json.dumps(item['subject'])} "
                     f"detail={json.dumps(item['detail'])}")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cargo_test_filter_empty",
        description="Parse captured cargo test output per test binary. Reject a run whose name filter "
        "matched zero tests, and pass only when every required test name ran and reported ok.",
        epilog="libtest does not name filtered tests: an absent required name reports filtered_out when "
        "any binary filtered tests out, else missing. Each --log is 1 cargo test invocation.",
    )
    parser.add_argument("--log", action="append", required=True, metavar="PATH",
                        help="captured cargo test output; repeat for more runs; - reads standard input")
    parser.add_argument("--require", action="append", default=[], metavar="NAME",
                        help="test name that must run and report ok; repeatable")
    parser.add_argument("--require-file", action="append", default=[], type=Path, metavar="PATH",
                        help="file with 1 required test name per line; repeatable")
    parser.add_argument("--deny-failures", action="store_true", help="also reject any failed test")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the gate is rejected")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _read_log(raw: str) -> str:
    if raw == STDIN:
        text = sys.stdin.read(MAX_LOG_BYTES + 1)
        size = len(text)
    else:
        with open(raw, "rb") as handle:
            data = handle.read(MAX_LOG_BYTES + 1)
        size = len(data)
        text = data.decode("utf-8", errors="replace")
    if size > MAX_LOG_BYTES:
        raise ValueError(f"{raw}: log exceeds {MAX_LOG_BYTES} bytes")
    return text


def _read_required(names: Sequence[str], files: Sequence[Path]) -> list[str]:
    required = list(names)
    for path in files:
        with open(path, "rb") as handle:
            data = handle.read(MAX_REQUIRE_FILE_BYTES + 1)
        if len(data) > MAX_REQUIRE_FILE_BYTES:
            raise ValueError(f"{path}: require file exceeds {MAX_REQUIRE_FILE_BYTES} bytes")
        listed = [line.strip() for line in data.decode("utf-8").split("\n") if line.strip()]
        if not listed:
            raise ValueError(f"{path}: require file has no test names")
        required.extend(listed)
    if len(required) > MAX_REQUIRED:
        raise ValueError(f"more than {MAX_REQUIRED} required test names")
    for name in required:
        if not _normal_name(name) or len(name) > MAX_NAME_CHARS:
            raise ValueError(f"invalid required test name: {name[:MAX_NAME_CHARS]!r}")
    return required


def _execute(args: argparse.Namespace) -> dict[str, Any]:
    if len(set(args.log)) != len(args.log) or len(args.log) > MAX_LOGS:
        raise ValueError(f"expected at most {MAX_LOGS} distinct --log values")
    if args.out is not None:
        inputs = [Path(raw) for raw in args.log if raw != STDIN] + list(args.require_file)
        if any(path.resolve() == args.out.resolve() for path in inputs):
            raise ValueError("--out must not overwrite an input file")
    required = _read_required(args.require, args.require_file)
    logs = [(raw, _read_log(raw)) for raw in args.log]
    return evaluate(logs, required, args.deny_failures)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _execute(args)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


DST_SEEDS = tuple(range(32))
DST_STATUSES = ("passed",) * 6 + ("failed", "ignored", "measured")
DST_WORDS = {"passed": "ok", "failed": "FAILED", "ignored": "ignored, needs network",
             "measured": "bench:       1,234 ns/iter (+/- 56)"}
DST_COMPILE_ERROR = "error[E0432]: unresolved import `demo::gone`\nerror: could not compile `demo`\n"
Model = list[dict[str, Any]]


def _dst_call(argv: Sequence[str], stdin: str = "") -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr), patch.object(sys, "stdin", StringIO(stdin)):
        try:
            status = main(argv)
        except SystemExit as exc:
            status = exc.code
    assert type(status) is int
    return status, stdout.getvalue(), stderr.getvalue()


def _dst_model(rng: random.Random) -> Model:
    binaries: Model = []
    for index in range(rng.randint(1, 4)):
        tests = {f"suite{index}::case_{case}": rng.choice(DST_STATUSES) for case in range(rng.randint(0, 5))}
        if rng.random() < 0.5:
            tests["shared::smoke"] = rng.choice(("passed", "passed", "ignored", "failed"))
        binaries.append({"tests": tests, "filtered_out": rng.randint(0, 3)})
    return binaries


def _dst_render(binaries: Model, color: bool = False, newline: str = "\n", headers: bool = True) -> str:
    lines = ["   Compiling demo v0.1.0 (/work/demo)", "    Finished `test` profile target(s) in 0.42s"]
    for index, binary in enumerate(binaries):
        tests = binary["tests"]
        counts = Counter(tests.values())
        if headers and index == 3:
            lines.append("   Doc-tests demo")
        elif headers:
            lines.append(f"     Running tests/t{index}.rs (target/debug/deps/t{index}-{index:016x})")
        lines.extend(("", f"running {len(tests)} test{'' if len(tests) == 1 else 's'}"))
        for name, status in tests.items():
            word = "\x1b[32mok\x1b[0m" if color and status == "passed" else DST_WORDS[status]
            lines.append(f"test {name} ... {word}")
        for name, status in tests.items():
            if status == "failed":
                lines.extend(("", f"---- {name} stdout ----", "thread panicked at src/lib.rs:1:1"))
        tally = "; ".join(f"{counts[key]} {key}" for key in COUNT_KEYS)
        tail = f"{tally}; {binary['filtered_out']} filtered out; finished in 0.01s"
        lines.extend(("", f"test result: {'FAILED' if counts['failed'] else 'ok'}. {tail}", ""))
    return newline.join(lines) + newline


def _dst_expected(binaries: Model, required: Sequence[str]) -> tuple[dict[str, str], set[str]]:
    statuses = [status for binary in binaries for status in binary["tests"].values()]
    filtered = sum(binary["filtered_out"] for binary in binaries)
    reasons: set[str] = set()
    if not statuses:
        reasons.add("filter_matched_zero")
    elif all(status == "ignored" for status in statuses):
        reasons.add("zero_tests_run")
    rows: dict[str, str] = {}
    for name in required:
        seen = [binary["tests"][name] for binary in binaries if name in binary["tests"]]
        worst = max(seen, key=lambda status: RANK[status]) if seen else None
        absent = "filtered_out" if filtered else "missing"
        rows[name] = absent if worst is None else "ok" if worst == "passed" else worst
        if rows[name] != "ok":
            reasons.add(f"required_{rows[name]}")
    return rows, reasons


def _dst_reasons(report: dict[str, Any]) -> set[str]:
    assert report["schema"] == SCHEMA and report["ok"] == (not report["findings"])
    return {item["reason"] for item in report["findings"]}


def _dst_faults(rng: random.Random, text: str, required: Sequence[str], clean: set[str]) -> None:
    lines = text.split("\n")
    results = [index for index, line in enumerate(lines) if line.startswith("test result: ")]
    target = rng.choice(results)
    truncated = "\n".join(lines[:target] + lines[target + 1 :])
    assert "truncated" in _dst_reasons(evaluate([("log", truncated)], required))
    forged = "\n".join([*lines[:target], "test forged::never_ran ... ok", *lines[target:]])
    report = evaluate([("log", forged)], ["forged::never_ran"])
    assert report["required"][0]["status"] == "ok" and "count_mismatch" in _dst_reasons(report)
    tests = [index for index, line in enumerate(lines) if TEST.fullmatch(line)]
    if tests:
        copied = rng.choice(tests)
        doubled = "\n".join([*lines[:copied], lines[copied], *lines[copied:]])
        assert {"duplicate_test", "count_mismatch"} <= _dst_reasons(evaluate([("log", doubled)], required))
    orphan = evaluate([("log", text + lines[results[0]] + "\n")], required)
    assert _dst_reasons(orphan) == clean | {"orphan_result"}
    stray = evaluate([("log", "test stray::line ... ok\n" + text)], [*required, "stray::line"])
    status = {row["name"]: row["status"] for row in stray["required"]}["stray::line"]
    assert stray["totals"]["stray_test_lines"] == 1 and status in ("filtered_out", "missing")
    cut = "\n".join(lines[: rng.randrange(len(lines))])
    assert canon(evaluate([("log", cut)], required)) == canon(evaluate([("log", cut)], required))


def _dst_seeded(seed: int) -> None:
    rng = random.Random(seed)
    binaries = _dst_model(rng)
    names = sorted({name for binary in binaries for name in binary["tests"]})
    required = rng.sample(names, min(len(names), 3)) + (["absent::never"] if rng.random() < 0.25 else [])
    text = _dst_render(binaries)
    report = evaluate([("log", text)], required)
    rows, reasons = _dst_expected(binaries, required)
    statuses = Counter(status for binary in binaries for status in binary["tests"].values())
    assert {row["name"]: row["status"] for row in report["required"]} == rows
    assert _dst_reasons(report) == reasons
    assert report["totals"]["binaries"] == len(binaries)
    assert report["totals"]["declared"] == report["totals"]["test_lines"] == sum(statuses.values())
    assert all(report["totals"][key] == statuses[key] for key in COUNT_KEYS)
    assert report["totals"]["filtered_out"] == sum(binary["filtered_out"] for binary in binaries)
    noisy = _dst_render(binaries, color=True, newline="\r\n")
    assert canon(evaluate([("log", noisy)], required)) == canon(report)
    assert canon(evaluate([("log", text)], [*reversed(required), *required])) == canon(report)
    bare = evaluate([("log", _dst_render(binaries, headers=False))], required)
    assert _dst_reasons(bare) == reasons
    assert [row["label"] for row in bare["binaries"]] == [f"binary-{index}" for index in range(len(binaries))]
    denied = _dst_reasons(evaluate([("log", text)], required, deny_failures=True))
    assert denied == reasons | ({"test_failed"} if statuses["failed"] else set())
    _dst_faults(rng, text, required, reasons)


def _dst_fixed() -> None:
    empty: Model = [{"tests": {}, "filtered_out": 3}, {"tests": {}, "filtered_out": 2}]
    report = evaluate([("log", _dst_render(empty))], ["suite0::case_0"])
    assert _dst_reasons(report) == {"filter_matched_zero", "required_filtered_out"}
    assert "5 filtered out" in report["findings"][0]["detail"]
    assert report["binaries"][1]["executable"] == f"target/debug/deps/t1-{1:016x}"
    unfiltered: Model = [{"tests": {}, "filtered_out": 0}]
    assert _dst_reasons(evaluate([("log", _dst_render(unfiltered))])) == {"filter_matched_zero"}
    broken = evaluate([("log", DST_COMPILE_ERROR)], ["suite0::case_0"])
    assert _dst_reasons(broken) == {"no_test_binaries", "required_missing"}
    skipped: Model = [{"tests": {"a::one": "ignored", "a::two": "ignored"}, "filtered_out": 0}]
    report = evaluate([("log", _dst_render(skipped))], ["a::one"])
    assert _dst_reasons(report) == {"zero_tests_run", "required_ignored"}
    good: Model = [{"tests": {"a::one": "passed"}, "filtered_out": 4}]
    assert evaluate([("log", _dst_render(good))], ["a::one"])["ok"]
    pair = evaluate([("first", _dst_render(good)), ("second", _dst_render(empty))], ["a::one"])
    assert _dst_reasons(pair) == {"filter_matched_zero"} and pair["findings"][0]["subject"] == "second"
    shapes = (
        "running 3 tests\ntest t::boom - should panic ... ok\ntest t::timed ... ok <0.001s>\n"
        "test t::bench ... bench:          12 ns/iter (+/- 1)\n\n"
        "test result: ok. 2 passed; 0 failed; 0 ignored; 1 measured; 0 filtered out\n"
    )
    report = evaluate([("log", shapes)], ["t::boom", "t::timed - should panic", "t::bench"])
    assert [row["status"] for row in report["required"]] == ["measured", "ok", "ok"]
    assert _dst_reasons(report) == {"required_measured"}
    chatty = "running 1 test\ntest t::noisy ... hello\nok\n\ntest result: ok. 1 passed; 0 failed; 0 ignored; "
    report = evaluate([("log", chatty + "0 measured; 0 filtered out; finished in 0.00s\n")], ["t::noisy"])
    assert _dst_reasons(report) == {"count_mismatch", "required_missing"}
    lying = "running 1 test\ntest t::one ... FAILED\n\ntest result: ok. 0 passed; 1 failed; 0 ignored; "
    report = evaluate([("log", lying + "0 measured; 0 filtered out\n")], [], deny_failures=True)
    assert _dst_reasons(report) == {"count_mismatch", "test_failed"}
    long_line = "running 1 test\ntest " + "x" * MAX_LINE_CHARS + " ... ok\n"
    assert _dst_reasons(evaluate([("log", long_line)])) == {"truncated", "zero_tests_run"}
    for name, text in (("MAX_LINES", "a\nb\nc\n"), ("MAX_BINARIES", _dst_render(empty)), ("MAX_TESTS", shapes)):
        with patch.object(sys.modules[__name__], name, 1), suppress(ValueError):
            parse_log("log", text)
            raise AssertionError(f"{name} bound must reject")


def _dst_cli_usage(root: Path, log: Path, names: Path) -> None:
    blank, binary = root / "blank.txt", root / "binary.txt"
    blank.write_text("\n  \n", encoding="utf-8")
    binary.write_bytes(b"\xff\xfe\n")
    base = ["--log", str(log)]
    before = log.read_bytes(), names.read_bytes()
    absent, long_name, nested = str(root / "absent"), "x" * (MAX_NAME_CHARS + 1), str(log / "under-a-file.json")
    for argv in (
        [], ["--bogus"], ["--log", absent], ["--log", str(root)], [*base, "--log", str(log)],
        [*base, "--require", " "], [*base, "--require", long_name], [*base, "--require-file", str(blank)],
        [*base, "--require-file", str(binary)], [*base, "--require-file", absent], [*base, "--out", str(log)],
        [*base, "--require-file", str(names), "--out", str(names)], [*base, "--out", nested],
    ):
        status, output, errors = _dst_call(argv)
        assert status == 2 and output == "" and "error:" in errors and "Traceback" not in errors, argv
    with patch.object(sys.modules[__name__], "MAX_LOG_BYTES", 8):
        for argv, stdin in ((base, ""), (["--log", STDIN], "running 0 tests\n")):
            status, output, errors = _dst_call(argv, stdin)
            assert status == 2 and output == "" and "exceeds 8 bytes" in errors
    assert (log.read_bytes(), names.read_bytes()) == before


def _dst_cli(root: Path) -> None:
    good: Model = [{"tests": {"a::one": "passed", "a::two": "ignored"}, "filtered_out": 1},
                   {"tests": {}, "filtered_out": 6}]
    empty: Model = [{"tests": {}, "filtered_out": 2}]
    log, zero, names = root / "good.log", root / "zero.log", root / "required.txt"
    log.write_text(_dst_render(good), encoding="utf-8")
    zero.write_bytes(b"\xff noise\n" + _dst_render(empty).encode("utf-8"))
    names.write_text("a::one\n\n", encoding="utf-8")
    status, output, errors = _dst_call(["--help"])
    flags = ("--log", "--require-file", "--deny-failures", "--json", "--strict", "--out")
    assert status == 0 and errors == "" and all(flag in output for flag in flags)
    args = build_parser().parse_args(["--log", "x"])
    assert (args.log, args.require, args.require_file, args.out) == (["x"], [], [], None)
    assert not (args.json or args.strict or args.deny_failures)
    base = ["--log", str(log), "--require-file", str(names)]
    out = root / "nested" / "report.json"
    status, output, errors = _dst_call([*base, "--json", "--strict", "--out", str(out)])
    report = json.loads(output)
    assert status == 0 and errors == "" and report["ok"] and report["totals"]["filtered_out"] == 7
    assert output == canon(report) + "\n" == out.read_text(encoding="utf-8")
    assert report == evaluate([(str(log), log.read_text(encoding="utf-8"))], ["a::one"])
    status, text, errors = _dst_call([*base, "--strict"])
    assert status == 0 and errors == "" and text.startswith("PASS logs=1 binaries=2 matched=2 passed=1 ")
    assert 'required name="a::one" status=ok' in text and "finding " not in text
    status, piped, errors = _dst_call(["--log", STDIN, "--require", "a::one", "--json"], _dst_render(good))
    assert status == 0 and errors == "" and json.loads(piped)["totals"] == report["totals"]
    ignored = [*base, "--require", "a::two"]
    status, text, errors = _dst_call([*ignored, "--strict"])
    assert status == 1 and errors == "" and text.startswith("FAIL ")
    assert 'finding reason=required_ignored subject="a::two"' in text
    assert _dst_call(ignored) == (0, text, "")
    out_text = root / "report.txt"
    status, text, errors = _dst_call([*base, "--log", str(zero), "--strict", "--out", str(out_text)])
    assert status == 1 and errors == "" and out_text.read_text(encoding="utf-8") == text
    assert f"finding reason=filter_matched_zero subject={json.dumps(str(zero))}" in text
    status, output, errors = _dst_call(["--log", str(zero), "--json"])
    assert status == 0 and errors == "" and not json.loads(output)["ok"]
    _dst_cli_usage(root, log, names)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert 0 < len(DST_SEEDS) <= 64
    for seed in DST_SEEDS:
        _dst_seeded(seed)
    _dst_fixed()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())

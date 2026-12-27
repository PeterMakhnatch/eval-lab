from __future__ import annotations

import re

_RESET = re.compile(r"Reset to base: [0-9a-f]{40}")
_JEST = re.compile(r"PASS (?:Web )?[A-Za-z0-9_./-]+\.test\.[jt]sx?")
_TESTS = re.compile(r"Tests: +([1-9][0-9]{0,5}) passed, ([1-9][0-9]{0,5}) total")
_GO = re.compile(r"ok[ \t]+([A-Za-z0-9_~./-]{1,512})[ \t]+[0-9]{1,6}\.[0-9]{1,9}s( \[no tests to run\])?")
_TYPST = re.compile(r"Running src/tests\.rs \(target/(?:debug|release)/deps/tests-[0-9a-f]{8,64}\)")
_TOTAL = re.compile(r"([1-9][0-9]{0,5}) passed, 0 failed, (0|[1-9][0-9]{0,5}) skipped")
_FAILURE = re.compile(r"^(?:FAIL(?:ED)?\b|ERROR\b|fatal:|panic:|exit (?:code|status)\b|--- (?:PASS|FAIL):|\?[ \t]|[✕✖×○])", re.I)
_SUMMARY = re.compile(r"\b[0-9]+ (?:passed|failed|errors?|skipped|total)\b|test session starts|test result:")


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("unsupported_summary")


def _evidence(text: str) -> list[str]:
    _require(isinstance(text, str) and 0 < len(text) <= 2 << 20)
    _require(text.count("\n") < 65536 and len(text.encode()) <= 2 << 20)
    _require(not any(ch in text for ch in ("\r", "\0", "\x1b")) and text.count("Reset to base:") == 1)
    lines = []
    reset = False
    for line in text.split("\n"):
        _require(len(line) <= 8192)
        row = line.strip(" \t")
        if row.startswith("Reset to base:"):
            _require(not reset and _RESET.fullmatch(row))
            reset = True
        elif _FAILURE.match(row):
            raise ValueError("inconsistent_summary")
        elif row.startswith(("PASS ", "✓", "Test Suites:", "Tests:", "Snapshots:", "Running Go tests",
                             "Running src/tests.rs", "ok ", "ok\t")) or _SUMMARY.search(row):
            _require(reset and len(lines) < 4096)
            lines.append(row)
    _require(reset and lines)
    return lines


def _jest(lines: list[str]) -> tuple[str, list[int], int, int]:
    _require(_JEST.fullmatch(lines[0]))
    end = len(lines) - int(re.fullmatch(r"Snapshots: +0 total", lines[-1]) is not None)
    _require(end >= 4 and re.fullmatch(r"Test Suites: +1 passed, 1 total", lines[end - 2]))
    counts = _TESTS.fullmatch(lines[end - 1])
    if not counts or counts[1] != counts[2] or int(counts[1]) != end - 3:
        raise ValueError("inconsistent_summary")
    _require(all(r.startswith("✓ ") and len(r) > 2 for r in lines[1:end - 2]))
    return "jest", [int(counts[1])], 0, 0


def _packages(lines: list[str]) -> tuple[str, list[int], int, int]:
    _require(lines[0] == "Running Go tests...")
    names: set[str] = set()
    empty = 0
    for line in lines[1:]:
        match = _GO.fullmatch(line)
        if not match or match[1] in names:
            raise ValueError("inconsistent_summary")
        names.add(match[1])
        empty += int(bool(match[2]))
    _require(empty < len(names))
    return "go_packages", [len(names)], 0, empty


def _typst(lines: list[str]) -> tuple[str, list[int], int, int]:
    _require(2 <= len(lines) <= 32 and len(lines) % 2 == 0)
    counts = []
    skipped = 0
    for index in range(0, len(lines), 2):
        _require(lines[index] == lines[0] and _TYPST.fullmatch(lines[index]))
        match = _TOTAL.fullmatch(lines[index + 1])
        if not match:
            raise ValueError("inconsistent_summary")
        counts.append(int(match[1]))
        skipped += int(match[2])
    return "typst", counts, skipped, 0


def other_log(text: str) -> tuple[str, list[int], int, int]:
    lines = _evidence(text)
    if lines[0].startswith("PASS "):
        return _jest(lines)
    if lines[0] == "Running Go tests...":
        return _packages(lines)
    return _typst(lines)

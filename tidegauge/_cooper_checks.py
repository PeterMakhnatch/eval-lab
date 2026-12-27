from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any

from tidegauge._cooper_pytest import pytest_log
from tidegauge._cooper_summaries import other_log
from tidegauge.commands import cooperbench as cb

Row = dict[str, Any]
Names = set[tuple[str, str]]
_BASE = re.compile(r"^Reset to base: ([0-9a-f]{40})[ \t]*$", re.M)
_COLOR = re.compile(r"\x1b\[[0-9;]{0,64}m")
LIMIT = ("Counts describe the saved logs. Repeated pytest IDs may have different assertions. "
         "Other runners report summaries or packages. These checks do not change saved scores.")


def _log(feature: Row) -> tuple[str, Row, Names | None, str]:
    saved = feature.get("tests_passed")
    if type(saved) is not int or saved < 1 or feature.get("exit_code") != 0:
        raise ValueError("missing totals")
    raw, = [feature[k] for k in ("test_output", "output") if k in feature]
    if not isinstance(raw, str) or not 0 < len(raw) <= cb.MAX_FILE:
        raise ValueError("missing evidence")
    text = _COLOR.sub("", raw.replace("\r\n", "\n"))
    if "\x00" in text or "\x1b" in text or "\r" in text or text.count("Reset to base:") != 1:
        raise ValueError("ambiguous evidence")
    base, = _BASE.findall(text)
    names = None
    if "test session starts" in text:
        sessions, skipped, names = pytest_log(text)
        kind = "pytest"
        empty = 0
    else:
        kind, sessions, skipped, empty = other_log(text)
    if not sessions or sum(sessions) < 1:
        raise ValueError("empty report")
    info = dict(reported=saved, sessions=sessions, passed=sum(sessions), skipped=skipped, empty_packages=empty)
    return kind, info, names, base


def _analyze(receipt: Row) -> Row:
    left_kind, first, left, a = _log(receipt["feature1"])
    right_kind, second, right, b = _log(receipt["feature2"])
    if a != b or left_kind != right_kind:
        raise ValueError("different contexts")
    overlap = None
    if left is not None and right is not None:
        shared = len(left & right)
        overlap = dict(shared=shared, first_only=len(left - right), second_only=len(right - left),
                       distinct=len(left | right))
        assert shared + overlap["first_only"] + overlap["second_only"] == overlap["distinct"]
    return dict(status="measured", reason=None, runner=left_kind, suites=[first, second],
                overlap=overlap, base_commit=a)


def _case(path: Path, row: Row, budget: list[int]) -> Row:
    repo, task, pair = row["case_id"].split("/")
    card = dict(case_id=row["case_id"], receipt_sha256=row["sha256"])
    try:
        with cb._root(path) as root, cb._directory(repo, root) as project, \
                cb._directory(task, project) as job, cb._directory(pair, job) as fd:
            saved = cb._read(fd, budget)
        if saved is None or saved[1] != row["sha256"]:
            return card | dict(status="unknown", reason="receipt_changed")
        return card | _analyze(saved[0])
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return card | dict(status="unknown", reason="unsupported_or_incomplete")


def audit(path: Path, run: Row) -> Row:
    budget = [cb.MAX_ENTRIES, cb.MAX_BYTES]
    rows = [_case(path, row, budget) for row in run["records"] if row["outcome"] == "pass"]
    assert len(rows) == run["outcomes"]["pass"] <= cb.MAX_CASES
    measured = [r for r in rows if r["status"] == "measured"]
    runners = {}
    for name in sorted({item["runner"] for item in measured}):
        selected = [r for r in measured if r["runner"] == name]
        suites = [s for record in selected for s in record["suites"]]
        runners[name] = dict(cases=len(selected), reported=sum(x["reported"] for x in suites),
                             passed=sum(x["passed"] for x in suites), skipped=sum(x["skipped"] for x in suites),
                             multiple_sessions=sum(len(x["sessions"]) > 1 for x in suites),
                             empty_packages=sum(x["empty_packages"] for x in suites),
                             mismatches=sum(x["reported"] != x["passed"] for x in suites))
    mismatches = sum(group["mismatches"] for group in runners.values())
    names = [r["overlap"] for r in measured if r["overlap"] is not None]
    overlap = dict(cases=len(names), with_shared_ids=sum(row["shared"] > 0 for row in names),
                   shared=sum(row["shared"] for row in names), distinct=sum(row["distinct"] for row in names))
    assert len(measured) == sum(group["cases"] for group in runners.values())
    reasons = Counter(row["reason"] for row in rows if row["reason"])
    return dict(eligible=len(rows), measured=len(measured), unknown=len(rows) - len(measured),
                count_mismatches=mismatches, by_runner=runners, pytest_overlap=overlap,
                reasons=dict(sorted(reasons.items())), records=rows)


def describe(runs: list[Row]) -> str:
    lines = ["What do the saved test logs count?"]
    for index, run in enumerate(runs, 1):
        checks = run["checks"]
        lines.append(f"Run {index}   {checks['measured']} of {checks['eligible']} passing cases read   "
                     f"{checks['unknown']} unknown   {checks['count_mismatches']} feature counts differ")
        for name, info in checks["by_runner"].items():
            label = "package results" if name == "go_packages" else "passing test events"
            lines.append(f"  {name}   {info['cases']} cases   {info['reported']} reported   "
                         f"{info['passed']} {label}   {info['multiple_sessions']} multi-session features")
            if info["empty_packages"]:
                lines.append(f"    {info['empty_packages']} packages reported no tests to run.")
        overlap = checks["pytest_overlap"]
        if overlap["cases"]:
            lines.append(f"  In {overlap['with_shared_ids']} of {overlap['cases']} pytest cases the suites share IDs.")
            lines.append(f"  Counting distinct passing IDs within each case gives {overlap['distinct']} in total.")
    return "\n".join([*lines, "", LIMIT])

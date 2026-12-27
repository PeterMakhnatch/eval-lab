from __future__ import annotations

import re

_BASE = re.compile(r"Reset to base: [a-f0-9]{40}")
_START = re.compile(r"={2,}+ test session starts ={2,}+ *+")
_VERSION = r"[0-9]{1,4}\.[0-9]{1,4}(?:\.[0-9]{1,4})?"
_PLATFORM = re.compile(
    rf"platform [\w.-]++ -- Python {_VERSION}, pytest-{_VERSION}, pluggy-{_VERSION}(?: -- /[\w./-]++)?"
)
_ROOT = re.compile(r"rootdir: (/[\w./-]++)")
_COLLECT = re.compile(r"(?:collecting \.\.\. )?collected ([1-9][0-9]{0,2}) (items?)")
_END = re.compile(
    r"={2,}+ ([1-9][0-9]{0,2}) passed(?:, ([1-9][0-9]{0,2}) skipped)?(?:, [0-9]{1,6} warnings?)?"
    r" in [0-9]{1,6}(?:\.[0-9]{1,6})?s(?: \([0-9]{1,6}:[0-5][0-9]:[0-5][0-9]\))? ={2,}+ *+"
)
_STATUS = re.compile(r"(?<! ) ++(PASSED|SKIPPED)(?= |$)")
_PROGRESS = re.compile(r" *+([0-9]{1,3})%\] *+")
_NAME = re.compile(r"[\w.\-/]++")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_RESULT = re.compile(r"\b(?:PASSED|SKIPPED|FAILED|ERROR|XFAIL|XPASS)\b")
_OTHER = re.compile(
    r"^(?:PASS\b|FAIL(?:ED)?\b|ERRORS?\b|exit (?:status|code)\b|fatal:|panic:|interrupted:|"
    r"test (?:suites?:|result:)|tests:|snapshots:|running (?:go tests|src/tests\.rs)|"
    r"ok[ \t]+\S+[ \t]+[0-9]|--- (?:pass|fail):|[✓✕✖×○]|"
    r"[0-9]+[ \t]+(?:passed|skipped|failed|errors?|xfailed|xpassed|deselected)\b)", re.I,
)
Identity = tuple[str, str, str]
Node = tuple[str, str]


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("invalid_pytest_log")


def _one(lines: list[str], start: str) -> str:
    matches = [line for line in lines if line.startswith(start)]
    _require(len(matches) == 1)
    return matches[0]


def _identity(lines: list[str]) -> Identity:
    platform = _one(lines, "platform ")
    _require(_PLATFORM.fullmatch(platform))
    root_line = _one(lines, "rootdir:")
    _require(lines.index(platform) < lines.index(root_line))
    root = _ROOT.fullmatch(root_line)
    if not root or any(part in ("", ".", "..") for part in root[1][1:].split("/")):
        raise ValueError("invalid_pytest_log")
    plugins = [line for line in lines if line.startswith("plugins:")]
    _require(len(plugins) <= 1)
    return root[1], platform, plugins[0] if plugins else ""


def _event(line: str, percent: int) -> tuple[str, bool]:
    body, separator, progress = line.rpartition("[")
    score = _PROGRESS.fullmatch(progress)
    if not separator or not score or int(score[1]) != percent or not body.endswith(" "):
        raise ValueError("invalid_pytest_log")
    fields = _STATUS.split(body.rstrip(" "))
    _require(len(fields) == 3)
    node, state, reason = fields
    _require(not reason or state == "SKIPPED" and reason.startswith(" (") and reason.endswith(")"))
    path, sep, label = node.partition("::")
    _require(sep and path.endswith(".py") and _NAME.fullmatch(path))
    _require(all(part not in ("", ".", "..") for part in path.split("/")))
    name, bracket, argument = label.partition("[")
    _require(all(_NAME.fullmatch(part) for part in name.split("::")))
    _require(not bracket or argument.endswith("]"))
    return node, state == "PASSED"


def _ancillary(line: str) -> None:
    row = line.strip(" \t=")
    _require(not _OTHER.match(row))
    _require(not ("::" in line and _RESULT.search(line)) and "%]" not in line)
    _require(not (line.lstrip().startswith("==") and re.search(r"\b(?:passed|failed|errors?|skipped)\b", row)))


def _session(lines: list[str], seen: set[Node], passed: set[Node]) -> tuple[Identity, int]:
    collections = [i for i, line in enumerate(lines) if line.startswith(("collecting ", "collected "))]
    endings = [i for i, line in enumerate(lines) if _END.fullmatch(line)]
    _require(len(collections) == len(endings) == 1)
    begin, end = collections[0], endings[0]
    count, summary = _COLLECT.fullmatch(lines[begin]), _END.fullmatch(lines[end])
    if not count or not summary:
        raise ValueError("invalid_pytest_log")
    total, expected = int(count[1]), int(summary[1])
    _require(total <= 512 and total == expected + int(summary[2] or 0))
    _require(count[2] == ("item" if total == 1 else "items"))
    _require(begin + total < end)
    identity = _identity(lines[:begin])
    _require(identity == _identity(lines))
    initial = len(passed)
    for offset in range(1, total + 1):
        name, ok = _event(lines[begin + offset], offset * 100 // total)
        key = (identity[0], name)
        _require(key not in seen)
        seen.add(key)
        if ok:
            passed.add(key)
    _require(len(passed) == initial + expected)
    for line in lines[:begin] + lines[begin + total + 1:end] + lines[end + 1:]:
        _ancillary(line)
    return identity, expected


def pytest_log(text: str) -> tuple[list[int], int, set[Node]]:
    _require(0 < len(text) <= 2 << 20 and text.count("\n") <= 16_384 and not _CONTROL.search(text))
    lines = [line for line in text.split("\n") if line.strip(" \t")]
    _require(all(len(line) <= 4096 for line in lines))
    starts = [i for i, line in enumerate(lines) if "test session starts" in line]
    _require(1 <= len(starts) <= 2 and all(_START.fullmatch(lines[i]) for i in starts))
    base = _one(lines, "Reset to base:")
    _require(text.count("Reset to base:") == 1 and _BASE.fullmatch(base) and base in lines[:starts[0]])
    for line in lines[:starts[0]]:
        _require(not line.startswith(("platform ", "rootdir:", "collecting ", "collected ")))
        _ancillary(line)
    seen: set[Node] = set()
    passed: set[Node] = set()
    counts = []
    previous = None
    for first, last in zip(starts, [*starts[1:], len(lines)], strict=True):
        identity, number = _session(lines[first + 1:last], seen, passed)
        _require(previous is None or previous == identity)
        previous = identity
        counts.append(number)
    assert sum(counts) == len(passed) <= len(seen) <= 1024
    return counts, len(seen) - len(passed), passed

from __future__ import annotations

import os
import re
import stat
from itertools import pairwise
from pathlib import Path

from tidegauge.commands import cooperbench as cb

_BASE = re.compile(r"^Reset to base: ([0-9a-f]{40})$", re.MULTILINE)
_HEADER = re.compile(r"diff --git a/([A-Za-z0-9_.@+/-]{1,512}) b/\1")
_INDEX = re.compile(r"index ([0-9a-f]{4,40})\.\.([0-9a-f]{4,40}) 100(?:644|755)")
_HUNK = re.compile(r"@@ -[0-9]{1,9}(?:,([0-9]{1,9}))? \+[0-9]{1,9}(?:,([0-9]{1,9}))? @@(?: .*)?")
_TEST_DIR = re.compile(r"/(tests?|__tests__|spec|testdata)/")
_TEST_FILE = re.compile(
    r"(^|/)(test_[^/]+|[^/]+_test\.[A-Za-z0-9]+|[^/]+\.(test|spec)\.[A-Za-z0-9]+"
    r"|[^/]*Test[s]?\.(java|kt|cs|scala)|tests?\.py)$"
)
_MAX_SECTIONS = 128
_MAX_LINES = 65_536


def _require(ok: object, reason: str = "unsupported_patch") -> None:
    if not ok:
        raise ValueError(reason)


def _name(lines: list[str]) -> str:
    _require(len(lines) >= 5)
    header = _HEADER.fullmatch(lines[0])
    index = _INDEX.fullmatch(lines[1])
    if not header or not index:
        raise ValueError("unsupported_patch")
    path = header[1]
    for part in path.split("/"):
        _require(part and len(part) <= 255 and not part.endswith("."))
        _require(part.lower() not in (".git", ".gitattributes", ".gitmodules"))
    _require(index[1].strip("0") and index[2].strip("0"))
    _require(lines[2] == "--- a/" + path and lines[3] == "+++ b/" + path)
    _require(_HUNK.fullmatch(lines[4]))
    return path


def _hunks(body: list[str]) -> None:
    old = new = 0
    changed = False
    for line in body:
        if line.startswith("@@ "):
            header = _HUNK.fullmatch(line)
            if not header or old or new:
                raise ValueError("invalid_patch")
            old, new = int(header[1] or 1), int(header[2] or 1)
            _require(0 < old + new <= 2 * _MAX_LINES, "invalid_patch")
        else:
            _require(line and line[0] in " +-")
            old -= int(line[0] != "+")
            new -= int(line[0] != "-")
            changed |= line[0] != " "
            _require(min(old, new) >= 0, "invalid_patch")
    _require(old == new == 0 and changed, "invalid_patch")


def _filtered(raw: bytes) -> bytes:
    try:
        text = raw.decode("utf-8").replace("'\\''", "'")
    except UnicodeDecodeError:
        raise ValueError("unsupported_patch") from None
    _require("\0" not in text and "\r" not in text)
    _require(text.count("\n") <= _MAX_LINES and text.startswith("diff --git "))
    lines = text.removesuffix("\n").split("\n")
    offsets = [i for i, line in enumerate(lines) if line.startswith("diff --git ")]
    _require(1 <= len(offsets) <= _MAX_SECTIONS)
    offsets.append(len(lines))
    output: list[str] = []
    seen: set[str] = set()
    for start, end in pairwise(offsets):
        section = lines[start:end]
        name = _name(section)
        _require(name not in seen)
        seen.add(name)
        _hunks(section[4:])
        if not (_TEST_DIR.search("/" + name) or _TEST_FILE.search(name)):
            output.extend(section)
    _require(output, "invalid_patch")
    return ("\n".join(output) + "\n").encode()


def _patch(folder: int, name: str) -> bytes:
    try:
        handle = os.open(name, cb.FLAGS, dir_fd=folder)
        with os.fdopen(handle, "rb") as stream:
            before = os.fstat(handle)
            _require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= cb.MAX_FILE, "invalid_patch")
            raw = stream.read(before.st_size + 1)
            after = os.fstat(handle)
            _require(len(raw) == before.st_size == after.st_size, "invalid_patch")
            _require(before.st_mtime_ns == after.st_mtime_ns, "invalid_patch")
    except FileNotFoundError:
        raise ValueError("missing_patch") from None
    except OSError:
        raise ValueError("invalid_patch") from None
    return _filtered(raw)


def _receipt(folder: int, digest: str) -> tuple[str, str]:
    try:
        result = cb._read(folder, [0, cb.MAX_FILE])
    except (OSError, ValueError, RecursionError, OverflowError):
        raise ValueError("invalid_receipt") from None
    if result is None or result[1] != digest:
        raise ValueError("invalid_receipt")
    row = result[0]
    bases = set()
    for key in ("feature1", "feature2"):
        feature = row.get(key)
        text = feature.get("test_output") if isinstance(feature, dict) else None
        if not isinstance(text, str) or text.count("Reset to base:") != 1:
            raise ValueError("missing_base")
        match = _BASE.search(text)
        if not match:
            raise ValueError("missing_base")
        bases.add(match[1])
    _require(len(bases) == 1, "missing_base")
    merge = row.get("merge")
    diff = merge.get("diff") if isinstance(merge, dict) else None
    if not isinstance(diff, str) or not 1 <= len(diff) <= 5000 or "\0" in diff:
        raise ValueError("invalid_diff")
    try:
        diff.encode()
        _name(diff.split("\n", 5))
    except ValueError:
        raise ValueError("invalid_diff") from None
    return bases.pop(), diff


def inputs(folder: Path, digest: str) -> tuple[str, str, bytes, bytes]:
    try:
        with cb._directory(folder) as root:
            base, diff = _receipt(root, digest)
            return base, diff, _patch(root, "agent1.patch"), _patch(root, "agent2.patch")
    except OSError:
        raise ValueError("invalid_receipt") from None

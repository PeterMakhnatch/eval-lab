from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from . import rescue_grade as grade
from .spec import TaskContent

MAX_BYTES = 1 << 20
Record = dict[str, Any]


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("inconsistent swap report")


def _unique(pairs: list[tuple[str, Any]]) -> Record:
    _require(len(pairs) <= 32 and len(dict(pairs)) == len(pairs))
    return dict(pairs)


def _same(left: object, right: object) -> None:
    _require(json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True))


def _diagnostic(data: Record) -> None:
    probes = grade.PROBES
    _require(isinstance(data, dict) and len(data["accepted_noncanonical"]) <= len(probes))
    known = dict.fromkeys(data["accepted_noncanonical"], "F")
    if "self_frames" in data:
        for label, code in zip(("canonical", "rejected", "drifted", "unmeasured"), "CRF?", strict=True):
            names = data["self_frames"][label]
            _require(isinstance(names, list) and len(names) <= 2)
            for name in names:
                _require(name in ("self_empty", "self_one") and known.get(name, code) == code)
                known[name] = code
    remaining: list[str] = []
    for label, code in zip(("canonical", "rejected", "unmeasured"), "CR?", strict=True):
        count = data[label]
        _require(type(count) is int and 0 <= count <= len(probes))
        remaining.extend([code] * (count - list(known.values()).count(code)))
    _require(len(remaining) + len(known) == len(probes) and set(known) <= set(probes))
    expected = grade._diagnostic(0, "".join(known[name] if name in known else remaining.pop() for name in probes))
    if "self_frames" not in data:
        del expected["self_frames"], expected["accepted"]
    _same(data, expected)


def _grade(task: TaskContent, cell: Record, score: bool | None) -> None:
    _require(set(cell) == {"author", "receiver", "passed", "checks", "task", "patch", "diagnostic", "attribution", "image"})
    _require(cell["task"] == task.name and cell["image"] == grade.IMAGE and cell["passed"] is score)
    _require(re.fullmatch("[a-f0-9]{64}", cell["patch"]))
    checks = cell["checks"]
    _require(isinstance(checks, list) and len(checks) == len(task.checks))
    for item, check in zip(checks, task.checks, strict=True):
        _require(set(item) == {"check", "failed", "status", "count", "exit"} and item["check"] == check.name)
        source = task.seed_files if check.name == "unit" else task.hidden_files
        names = {test for path, body in source.items() if path.startswith("tests/") and path.endswith(".py")
                 for test in re.findall(r"^    def (test_\w+)\(", body, re.M)}
        failed, status, count, code = (item[k] for k in ("failed", "status", "count", "exit"))
        _require(isinstance(failed, list) and len(failed) <= len(names) and failed == sorted(set(failed) & names))
        _require(type(code) is int and -255 <= code <= 255 and (count is None or type(count) is int and 0 <= count <= 99999))
        _require(status in ("pass", "fail", "timeout", "unmeasured") and (status == "timeout") == (code == 124))
        if status in ("pass", "fail"):
            _require(count == len(names) and code == int(status == "fail") and (status != "pass" or not failed))
    statuses = {item["status"] for item in checks}
    _require(score is (None if statuses - {"pass", "fail"} else statuses == {"pass"}))
    _same(cell["attribution"], grade._attribution(checks))
    if task.name == grade.WIRE:
        _diagnostic(cell["diagnostic"])
    else:
        _require(cell["diagnostic"] is None)


def _validate(data: Record) -> None:
    from . import rescue_swap as swap

    _require(set(data) == {"row", "column", "task", "matrix", "pairs", "evidence", "summary", "references", "unique_receivers"})
    _require(data["row"] == "author" and data["column"] == "receiver" and type(data["references"]) is bool)
    task = grade.TASKS[data["task"]]
    pairs, matrix, evidence = data["pairs"], data["matrix"], data["evidence"]
    size = len(pairs)
    _require(isinstance(pairs, list) and 2 <= size <= swap.LIMIT and len(set(pairs)) == size)
    _require(isinstance(matrix, list) and len(matrix) == size and all(isinstance(row, list) and len(row) == size for row in matrix))
    _require(all(v is None or type(v) is bool for row in matrix for v in row))
    _same(data["summary"], swap.summarize(matrix))
    _require(isinstance(evidence, list) and len(evidence) == size * size)
    refs = swap.references(task) if data["references"] else []
    _require(not refs or size == len(refs))
    patches: dict[tuple[int, int], str] = {}
    for cell in evidence:
        i, j = cell["author"], cell["receiver"]
        _require(all(type(k) is int and 0 <= k < size for k in (i, j)) and (i, j) not in patches)
        _grade(task, cell, matrix[i][j])
        token = patches[i, j] = cell["patch"]
        _require(i != j or pairs[i] == token)
        if refs:
            a, b = grade.paths(task)
            raw = json.dumps({a: refs[i][a], b: refs[j][b]}, sort_keys=True).encode()
            _require(hashlib.sha256(raw).hexdigest() == token)
    if task.name == grade.WIRE:
        _require(len({"self_frames" in cell["diagnostic"] for cell in evidence}) == 1)
    ids = range(size)
    unique = len({tuple(patches[i, j] for i in ids) for j in ids})
    _require(type(data["unique_receivers"]) is int and unique == data["unique_receivers"])
    _require(len(set(patches.values())) == size * unique)


def read_report(path: Path) -> Record:
    try:
        _require(stat.S_ISREG(path.lstat().st_mode))
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            _require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
            raw = stream.read(MAX_BYTES + 1)
        _require(len(raw) <= MAX_BYTES)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        _require(isinstance(data, dict))
        _validate(data)
        return data
    except (OSError, TypeError, ValueError, KeyError, IndexError, RecursionError, OverflowError):
        raise ValueError("invalid or inconsistent swap report") from None

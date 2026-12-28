from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Never

MAX_CASES = 4096
MAX_ARMS = 32
MAX_SLOTS = 65_536
MAX_ROWS = 131_072
MAX_ATTEMPTS = 32
MAX_FILE = 32 << 20
MAX_LINE = 8192
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
_ZERO = {"not_started", "held"}
_RETRY = {"timeout", "incomplete", "transport_error"}
_POSITIVE = _RETRY | {"started", "invalid", "answered", "unmeasured", "pass", "fail"}
Plans = dict[str, tuple[str, ...]]
Slots = dict[tuple[str, str], tuple[str, ...]]


def _need(ok: object) -> None:
    if not ok:
        raise ValueError("invalid attrition evidence")


def _integer(token: str) -> int:
    _need(1 <= len(token) <= 2 and token.isdecimal())
    number = int(token)
    _need(0 <= number <= MAX_ATTEMPTS)
    return number


def _reject(token: str) -> Never:
    raise ValueError("invalid attrition number")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    _need(len(result) == len(pairs) and len(result) in (2, 4))
    return result


def _identifier(value: Any) -> str:
    _need(isinstance(value, str) and _IDENTIFIER.fullmatch(value))
    return value


def _same(before: os.stat_result, after: os.stat_result) -> bool:
    return (os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
            and before.st_mtime_ns == after.st_mtime_ns and before.st_size == after.st_size)


def _rows(path: Path, before: os.stat_result, maximum: int) -> Iterator[dict[str, Any]]:
    _need(stat.S_ISREG(before.st_mode) and 0 <= before.st_size <= MAX_FILE)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        _need(_same(before, os.fstat(stream.fileno())))
        total = 0
        for _ in range(maximum):
            raw = stream.readline(MAX_LINE + 3)
            if not raw:
                break
            total += len(raw)
            line = raw.removesuffix(b"\r\n") if raw.endswith(b"\r\n") else raw.removesuffix(b"\n")
            _need(0 < len(line) <= MAX_LINE and total <= before.st_size)
            obj = json.loads(line.decode("utf-8"), object_pairs_hook=_object, parse_int=_integer,
                             parse_float=_reject, parse_constant=_reject)
            _need(isinstance(obj, dict))
            yield obj
        _need(total == before.st_size and not stream.read(1) and _same(before, os.fstat(stream.fileno())))


def _plans(rows: Iterator[dict[str, Any]]) -> Plans:
    planned: Plans = {}
    expected: set[str] = set()
    for row in rows:
        _need(row.keys() == {"case", "order"})
        case, order = _identifier(row["case"]), row["order"]
        _need(case not in planned and isinstance(order, list) and 2 <= len(order) <= MAX_ARMS)
        names = tuple(_identifier(name) for name in order)
        arms = set(names)
        _need(len(arms) == len(names) and (not expected or arms == expected))
        expected = arms
        _need((len(planned) + 1) * len(arms) <= MAX_SLOTS)
        planned[case] = names
    _need(planned)
    return planned


def _sequence(records: dict[int, str]) -> tuple[str, ...]:
    if 0 in records:
        _need(len(records) == 1)
        return (records[0],)
    _need(1 <= len(records) == max(records) <= MAX_ATTEMPTS)
    ordered = tuple(records[i] for i in range(1, len(records) + 1))
    _need(all(status in _RETRY for status in ordered[:-1]))
    return ordered


def _attempts(rows: Iterator[dict[str, Any]], plan: Plans) -> Slots:
    slots: dict[tuple[str, str], dict[int, str]] = {}
    for row in rows:
        _need(row.keys() == {"case", "arm", "attempt", "status"})
        case, arm = _identifier(row["case"]), _identifier(row["arm"])
        _need(case in plan and arm in plan[case])
        number, status = row["attempt"], row["status"]
        _need(type(number) is int and 0 <= number <= MAX_ATTEMPTS)
        _need(isinstance(status, str) and status in (_ZERO if number == 0 else _POSITIVE))
        records = slots.setdefault((case, arm), {})
        _need(number not in records)
        records[number] = status
    return {key: _sequence(records) for key, records in slots.items()}


def read(plans: Path, attempts: Path) -> tuple[Plans, Slots]:
    try:
        first, second = plans.lstat(), attempts.lstat()
        _need(not os.path.samestat(first, second))
        plan = _plans(_rows(plans, first, MAX_CASES))
        slots = _attempts(_rows(attempts, second, MAX_ROWS), plan)
        _need(_same(first, plans.lstat()) and _same(second, attempts.lstat()))
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError("invalid or changing attrition input") from None
    assert 0 < len(plan) <= MAX_CASES and len(slots) <= MAX_SLOTS
    return plan, slots

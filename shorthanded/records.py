from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from shorthanded.plan import MAX_PARTS, Plan, PlanError, parse_plan, protocol

MAX_RECORDS = 10_000
MAX_ITEMS = 100_000
MAX_NAME = 200
MAX_COUNT = 10**12
SKIP_KEYS = ("outside_protocol", "refused_plan", "missed_fault", "extra_runs", "invalid")
NO_FAULT_RUN = 0
HANG_RUN = 8
LEASE_NO_FAULT_RUN = 10
VICTIM_JOIN = "+"
HELD_COLUMN = "Hang, 2 signals: held parts"
OTHER_COLUMN = "Other 11 runs"
CRASH_LISTS = ("open_at_crash", "held_at_crash", "recovered")
COLUMNS = (
    ("No fault", (NO_FAULT_RUN,)), ("Kill: fixed", (1,)), ("locks", (4, 5)),
    ("leases 120 s", (6, 7)), ("no claims", (2, 3)), (HELD_COLUMN, (HANG_RUN,)), ("Pause", (9,)),
    ("Restart", (11,)), ("Leases, no fault", (LEASE_NO_FAULT_RUN,)))


class RecordError(ValueError):
    pass


@dataclass(frozen=True)
class Record:
    label: str
    task: str
    mode: str
    plan: Plan | None
    parts: int
    passed: int
    models: tuple[str, ...]
    written_twice: tuple[str, ...]
    events: tuple[tuple[str, int], ...]
    victim: str | None
    crash_s: float | None
    open_parts: tuple[str, ...]
    held: tuple[str, ...]
    recovered: tuple[str, ...]
    refusal: str


def _need(item: dict[str, object], key: str, where: str = "") -> object:
    if key not in item:
        raise RecordError(f"{where}{key}: missing")
    return item[key]


def _name(value: object, where: str) -> str:
    good = isinstance(value, str) and 1 <= len(value) <= MAX_NAME and value.isprintable()
    if not good or not value.strip():
        raise RecordError(
            f"{where}: must be a text of 1 to {MAX_NAME} printable characters, not only spaces")
    return value


def _title(value: object, where: str) -> str:
    found = _name(value, where)
    if found != found.strip():
        raise RecordError(f"{where}: must have no space at its start or end")
    return found


def _names(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise RecordError(f"{where}: must be a list")
    return tuple(_name(item, where) for item in value)


def _count(value: object, where: str, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise RecordError(f"{where}: must be a whole number from {low} to {high}")
    return value


def _object(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict) or len(value) > MAX_ITEMS:
        raise RecordError(f"{where}: must be a JSON object")
    return value


def _events(value: object) -> tuple[tuple[str, int], ...]:
    item = _object(value, "events")
    found = ((_name(key, "events"), _count(count, "events", 0, MAX_COUNT))
             for key, count in item.items())
    return tuple(sorted(found))


def _victim(value: object) -> tuple[str | None, float | None, tuple[tuple[str, ...], ...]]:
    item = _object(value, "victim")
    raw_seat = _need(item, "victim", "victim.")
    seat = None if raw_seat is None else _name(raw_seat, "victim.victim")
    raw_time = _need(item, "crash_s", "victim.")
    if raw_time is None:
        for key in CRASH_LISTS:
            if item.get(key, []) != []:
                raise RecordError(f"victim.{key}: must be empty when crash_s is null")
        return seat, None, ((), (), ())
    number = isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool)
    if not number or not 0 <= raw_time <= MAX_COUNT or not math.isfinite(raw_time):
        raise RecordError("victim.crash_s: must be a number of seconds or null")
    if seat is None:
        raise RecordError("victim.victim: must be a seat name when crash_s is set")
    lists = tuple(
        _names(_need(item, key, "victim."), f"victim.{key}") for key in CRASH_LISTS)
    open_parts = set(lists[0])
    if any(len(set(found)) != len(found) for found in lists):
        raise RecordError("victim: a part is in a list 2 times")
    if not set(lists[1]) <= open_parts:
        raise RecordError("victim.held_at_crash: has a part that is not in open_at_crash")
    if not set(lists[2]) <= open_parts:
        raise RecordError("victim.recovered: has a part that is not in open_at_crash")
    assert all(len(found) <= len(open_parts) for found in lists)
    return seat, float(raw_time), lists


def _known_plan(raw: dict[str, object]) -> tuple[Plan | None, str]:
    try:
        return parse_plan(raw), ""
    except PlanError as error:
        assert str(error)
        return None, str(error)


def _models(value: object) -> tuple[str, ...]:
    found = tuple(_title(name, "seat_models") for name in _names(value, "seat_models"))
    if any("@" in name for name in found):
        raise RecordError("seat_models: a model name must not have the character @")
    return tuple(sorted(set(found)))


def _check_counts(record: Record) -> None:
    assert 0 <= record.passed <= record.parts
    twice = record.written_twice
    if len(set(twice)) != len(twice):
        raise RecordError("parts_with_two_writers: a part is in the list 2 times")
    if len(twice) > record.parts:
        raise RecordError("parts_with_two_writers: has more names than parts")
    if len(record.open_parts) > record.parts:
        raise RecordError("victim.open_at_crash: has more names than parts")
    if record.passed < len(record.recovered):
        raise RecordError("passed: lower than the count of victim.recovered")
    if record.passed + len(record.open_parts) - len(record.recovered) > record.parts:
        raise RecordError("passed: too high, some parts in open_at_crash are not recovered")


def _check_victim(record: Record) -> None:
    if record.plan is None or record.victim is None:
        return
    assert record.refusal == ""
    seats = {fault.seat for fault in record.plan.faults}
    if not seats:
        raise RecordError("victim.victim: must be null, the plan has no fault")
    named = record.victim.split(VICTIM_JOIN)
    if len(set(named)) != len(named):
        raise RecordError("victim.victim: has a seat 2 times")
    if not set(named) <= seats:
        raise RecordError("victim.victim: the plan has no fault for this seat")


def parse_record(raw: object) -> Record:
    item = _object(raw, "record")
    parts = _count(_need(item, "parts"), "parts", 1, MAX_PARTS)
    seat, crash_s, lists = _victim(_need(item, "victim"))
    plan, refusal = _known_plan(_object(_need(item, "plan"), "plan"))
    record = Record(
        label=_title(_need(item, "label"), "label"),
        task=_title(_need(item, "task"), "task"),
        mode=_name(_need(item, "mode"), "mode"),
        plan=plan,
        parts=parts,
        passed=_count(_need(item, "passed"), "passed", 0, parts),
        models=_models(_need(item, "seat_models")),
        written_twice=_names(_need(item, "parts_with_two_writers"), "parts_with_two_writers"),
        events=_events(_need(item, "events")),
        victim=seat,
        crash_s=crash_s,
        open_parts=lists[0],
        held=lists[1],
        recovered=lists[2],
        refusal=refusal,
    )
    _check_counts(record)
    _check_victim(record)
    assert len(record.recovered) <= record.passed <= record.parts
    assert set(record.recovered) <= set(record.open_parts)
    assert (record.plan is None) == bool(record.refusal)
    return record


def _missed(record: Record, index: int) -> bool:
    assert record.plan is not None and 0 <= index < len(protocol())
    if index == HANG_RUN:
        return record.crash_s is None or not record.held
    return bool(record.plan.faults) and (record.crash_s is None or not record.open_parts)


def _match_key(plan: Plan) -> Plan:
    assert plan.drop_per_mille >= 0
    return replace(plan, effort="", seed=plan.seed if plan.drop_per_mille else 0)


def _row_key(record: Record) -> tuple[str, int, str, str]:
    assert record.plan is not None and len(record.models) == 1
    return record.task, record.parts, record.models[0], record.plan.effort


def _cell(title: str, runs: list[Record]) -> dict[str, object]:
    assert title
    taken = runs[:1]
    return {
        "title": title,
        "have": len(runs),
        "labels": [run.label for run in taken],
        "extra_labels": [run.label for run in runs[1:]],
        "passed": [run.passed for run in taken],
        "open": sum(len(run.open_parts) for run in taken),
        "recovered": sum(len(run.recovered) for run in taken),
        "held": sum(len(run.held) for run in taken),
        "held_recovered": sum(len(set(run.held) & set(run.recovered)) for run in taken),
    }


def _row(
    key: tuple[str, int, str, str], titles: tuple[str, ...], runs: list[list[Record]],
) -> dict[str, Any]:
    assert len(titles) == len(runs)
    task, parts, name, effort = key
    model = f"{name}@{effort}" if effort else name
    cells = [_cell(title, found) for title, found in zip(titles, runs, strict=True)]
    base = runs[NO_FAULT_RUN]
    others = sum(
        found[0].passed for index, found in enumerate(runs) if found and index != NO_FAULT_RUN)
    return {
        "model": model,
        "task": task,
        "parts": parts,
        "runs_needed": len(runs),
        "runs_present": sum(1 for found in runs if found),
        "no_fault_parts": base[0].passed if base else None,
        "parts_in_other_runs": others,
        "cells": cells,
    }


def rows(records: Sequence[Record]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    assert len(records) <= MAX_RECORDS
    if len({record.label for record in records}) != len(records):
        raise RecordError("label: 2 records have the same label")
    runs_of_protocol = protocol()
    wanted = {_match_key(plan): index for index, (_, plan) in enumerate(runs_of_protocol)}
    assert len(wanted) == len(runs_of_protocol)
    skipped = dict.fromkeys(SKIP_KEYS, 0)
    groups: dict[tuple[str, int, str, str], list[list[Record]]] = {}
    for record in sorted(records, key=lambda item: item.label):
        if record.plan is None:
            skipped["refused_plan"] += 1
            continue
        index = wanted.get(_match_key(record.plan))
        if index is None or record.mode != "team" or len(record.models) != 1:
            skipped["outside_protocol"] += 1
            continue
        if _missed(record, index):
            skipped["missed_fault"] += 1
            continue
        empty: list[list[Record]] = [[] for _ in runs_of_protocol]
        found = groups.setdefault(_row_key(record), empty)[index]
        skipped["extra_runs"] += bool(found)
        found.append(record)
    titles = tuple(title for title, _ in runs_of_protocol)
    result = [_row(key, titles, groups[key]) for key in sorted(groups)]
    counted = sum(cell["have"] for row in result for cell in row["cells"])
    left_out = sum(skipped[key] for key in ("outside_protocol", "refused_plan", "missed_fault"))
    assert counted + left_out == len(records)
    return result, skipped


def _value(row: dict[str, Any], title: str, indexes: tuple[int, ...]) -> str:
    found = [row["cells"][index] for index in indexes]
    if any(not cell["have"] for cell in found):
        return "-"
    if indexes in ((NO_FAULT_RUN,), (LEASE_NO_FAULT_RUN,)):
        return f"{found[0]['passed'][0]}/{row['parts']}"
    done, total = ("held_recovered", "held") if title == HELD_COLUMN else ("recovered", "open")
    finished = sum(int(str(cell[done])) for cell in found)
    wanted = sum(int(str(cell[total])) for cell in found)
    assert 0 <= finished <= wanted and wanted > 0
    return f"{finished}/{wanted}"


def _others(row: dict[str, Any]) -> str:
    assert 0 <= row["runs_present"] <= row["runs_needed"]
    if row["runs_present"] < row["runs_needed"]:
        return "-"
    return f"{row['parts_in_other_runs']}/{(row['runs_needed'] - 1) * row['parts']}"


def _lines(found: list[dict[str, Any]]) -> list[str]:
    head = ["Model", "Runs", *(title for title, _ in COLUMNS), OTHER_COLUMN]
    body = [
        [str(row["model"]), f"{row['runs_present']} of {row['runs_needed']}",
         *(_value(row, title, indexes) for title, indexes in COLUMNS), _others(row)]
        for row in found]
    widths = [max(len(line[column]) for line in [head, *body]) for column in range(len(head))]
    return [
        "  ".join(text.ljust(width) for text, width in zip(line, widths, strict=True)).rstrip()
        for line in [head, *body]]


def table(found: list[dict[str, Any]], skipped: dict[str, int]) -> str:
    assert set(skipped) == set(SKIP_KEYS)
    jobs = sorted({(str(row["task"]), int(str(row["parts"]))) for row in found})
    lines: list[str] = [] if jobs else _lines(found)
    for task, parts in jobs:
        rows_of_job = [row for row in found if (row["task"], row["parts"]) == (task, parts)]
        lines += [f"Task {task}, {parts} parts:", *_lines(rows_of_job), ""]
    lines.append(
        f"Not counted: {skipped['outside_protocol']} outside the protocol, "
        f"{skipped['refused_plan']} with a plan that this reader refuses, "
        f"{skipped['missed_fault']} where the fault hit no part that its cell counts, "
        f"{skipped['extra_runs']} extra runs, {skipped['invalid']} invalid.")
    return "\n".join(lines)

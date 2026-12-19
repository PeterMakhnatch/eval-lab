from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

MAX_SEATS = 1024
TRACE_STATUSES = frozenset((
    "written", "written_partial", "already_present", "filtered", "unsupported", "missing",
    "ambiguous", "adapter_missing", "download_failed", "conversion_failed",
))
SEAT_NAME = re.compile(r"[A-Za-z0-9._-]{1,128}")


def named_seat(row: Any) -> str | None:
    name = row.get("seat") if isinstance(row, Mapping) else None
    if not isinstance(name, str) or name in (".", "..") or not SEAT_NAME.fullmatch(name):
        return None
    return name


def native_trace_statuses(records: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    assert len(records) <= MAX_SEATS
    statuses: dict[str, str] = {}
    for record in records:
        status = record.get("native_atif_v2")
        if status is None:
            continue
        name = record["seat"]
        known = isinstance(status, str) and status in TRACE_STATUSES and name not in statuses
        statuses[name] = status if known else "invalid"
    return statuses


def identity(info: Mapping[str, Any], config: Mapping[str, Any]) -> tuple[Any, str | None, Any]:
    version = info.get("version")
    model = info.get("model_info")
    model_name = model.get("name") if isinstance(model, Mapping) else None
    return (
        info.get("name") or config.get("name") or config.get("import_path"),
        version if isinstance(version, str) else None,
        config.get("model_name") or model_name,
    )


def participants(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = config.get("participants")
    if not isinstance(raw, list):
        return []
    return [p for p in raw[:MAX_SEATS] if isinstance(p, Mapping) and named_seat(p) is not None]


def merge_config(file_cfg: Mapping[str, Any], res_cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    if not file_cfg:
        return res_cfg
    merged: dict[str, Any] = {**file_cfg, **res_cfg}
    by_seat: dict[str, Mapping[str, Any]] = {}
    for src in (file_cfg, res_cfg):
        for entry in participants(src):
            name = entry["seat"]
            by_seat[name] = {**by_seat.get(name, {}), **entry}
    if by_seat:
        merged["participants"] = list(by_seat.values())
    return merged


def _scan(raw: Any, source: str) -> tuple[set[str], set[str], list[str]]:
    if raw is None:
        return set(), set(), []
    if not isinstance(raw, list) or len(raw) > MAX_SEATS:
        return set(), set(), [source]
    counts: Counter[str] = Counter()
    malformed = []
    for index, row in enumerate(raw):
        if (name := named_seat(row)) is None:
            malformed.append(f"{source}[{index}].seat")
        else:
            counts[name] += 1
    assert len(malformed) + counts.total() == len(raw)
    return set(counts), {name for name, count in counts.items() if count > 1}, malformed


def discrepancies(sidecar: Any, embedded: Any, results: Any) -> dict[str, tuple[str, ...]]:
    stored, repeated, bad_file = _scan(sidecar, "config.json.participants")
    current, duplicates, bad_config = _scan(embedded, "result.json.config.participants")
    reported, repeats, bad_results = _scan(results, "result.json.seat_results")
    expected = current or stored
    issues: dict[str, tuple[str, ...]] = {}
    if repeats:
        issues["duplicate_seat_results"] = tuple(sorted(repeats))
    if not expected and not (bad_file or bad_config):
        if isinstance(results, list) and len(results) > MAX_SEATS:
            issues["malformed"] = tuple(bad_results)
        return issues
    if repeated or duplicates:
        issues["duplicate_participants"] = tuple(sorted(repeated | duplicates))
    if bad_file or bad_config or bad_results:
        issues["malformed"] = tuple(bad_file + bad_config + bad_results)
    if stored and current and stored != current and not (bad_config or bad_file):
        issues["conflicting_participants"] = tuple(sorted(stored ^ current))
    if "result.json.seat_results" not in bad_results and (missing := expected - reported):
        issues["missing_seats"] = tuple(sorted(missing))
    if not (bad_file or bad_config) and (extra := reported - expected):
        issues["extra_seats"] = tuple(sorted(extra))
    assert all(issues.values())
    return issues

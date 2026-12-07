from __future__ import annotations

import argparse
import dataclasses
import json
import math
import random
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import retry_storm
from .rt_common import canon

SCHEMA = 1
MAX_RECORDS = retry_storm.MAX_RECORDS
MAX_LINE_BYTES = retry_storm.MAX_LINE_BYTES
MAX_FINDINGS = 20
MAX_NAME_CHARS = 256
MAX_COUNT = 1_000_000
MAX_MS = 3_600_000.0
MAX_BUDGET_MS = MAX_MS * MAX_RECORDS
UNKNOWN_PROVIDER = "unknown"
KIND_FIELD = {"rate_limit": "retry_after_ms", "timeout": "elapsed_ms", "backoff": "wait_ms"}
REQUIRED_DURATION = frozenset({"backoff"})
FIELDS = ("ts", "seat", "model", "kind")
LIMIT_FLAGS = (
    ("rate_limit_budget", "rate_limits", "max_rate_limits"),
    ("timeout_budget", "timeouts", "max_timeouts"),
    ("backoff_budget", "backoff_ms_total", "max_backoff_ms"),
)
HEAD_TEXT = ("schema", "files", "records", "invalid_records", "events", "flagged_cells", "ok")
ROW_TEXT = (
    "seat", "model", "seats", "models", "events", "runs", "rate_limits", "timeouts", "backoffs",
    "retry_after_ms_max", "timeout_ms_total", "backoff_ms_total", "backoff_ms_p95", "backoff_ms_max",
    "first_ts", "last_ts", "providers", "flags",
)
ROLLUPS = (("cell", "cells"), ("seat", "seats"), ("model", "models"))
DST_SEATS = ("planner", "coder", "reviewer")
DST_MODELS = ("alpha/large", "beta/small")
DST_REQUESTS = 30
DST_SEEDS = 5


@dataclasses.dataclass(frozen=True)
class Limits:
    max_rate_limits: int | None = None
    max_timeouts: int | None = None
    max_backoff_ms: float | None = None

    def __post_init__(self) -> None:
        for count in (self.max_rate_limits, self.max_timeouts):
            assert count is None or (type(count) is int and 0 <= count <= MAX_COUNT)
        assert self.max_backoff_ms is None or 0 <= self.max_backoff_ms <= MAX_BUDGET_MS


@dataclasses.dataclass(frozen=True)
class Event:
    run: str
    seat: str
    model: str
    provider: str
    kind: str
    ts: float
    ms: float | None


@dataclasses.dataclass(frozen=True)
class Telemetry:
    files: int
    records: int
    invalid: int
    findings: tuple[str, ...]
    events: tuple[Event, ...]


NO_LIMITS = Limits()


def build_parser() -> argparse.ArgumentParser:
    count = retry_storm._bounded(0, MAX_COUNT, integer=True)
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.retry_telemetry",
        description="Summarize provider rate-limit, timeout and backoff events per seat and model.",
    )
    parser.add_argument("--events", type=Path, required=True, help="retry event .jsonl file or directory")
    parser.add_argument("--seat", help="summarize only this seat")
    parser.add_argument("--model", help="summarize only this model")
    parser.add_argument("--max-rate-limits", type=count, help="flag a seat and model cell above this many rate-limit events")
    parser.add_argument("--max-timeouts", type=count, help="flag a seat and model cell above this many timeout events")
    parser.add_argument("--max-backoff-ms", type=retry_storm._bounded(0, MAX_BUDGET_MS),
                        help="flag a seat and model cell above this total backoff wait")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any flagged cell or invalid record")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_NAME_CHARS


def _parse_row(row: dict[str, Any], run: str) -> Event | str:
    missing = [key for key in FIELDS if key not in row]
    if missing:
        return "missing " + ",".join(missing)
    ts = retry_storm._number(row["ts"])
    if ts is None or ts < 0:
        return "ts must be a finite nonnegative number"
    names = {"seat": row["seat"], "model": row["model"], "run": row.get("run", run),
             "provider": row.get("provider", UNKNOWN_PROVIDER)}
    bad = [key for key, value in names.items() if not _is_name(value)]
    if bad:
        return f"{','.join(bad)} must be nonempty strings of at most {MAX_NAME_CHARS} characters"
    kind = row["kind"]
    if not isinstance(kind, str) or kind not in KIND_FIELD:
        return "kind must be one of " + ",".join(KIND_FIELD)
    field = KIND_FIELD[kind]
    raw = row.get(field)
    if raw is None and kind in REQUIRED_DURATION:
        return f"{kind} requires {field}"
    ms = None if raw is None else retry_storm._number(raw)
    if raw is not None and (ms is None or not 0 <= ms <= MAX_MS):
        return f"{field} must be a finite number in [0, {int(MAX_MS)}]"
    return Event(names["run"], names["seat"], names["model"], names["provider"], kind, ts, ms)


def _parse_record(raw: bytes | None, run: str) -> Event | str:
    if raw is None:
        return f"line exceeds {MAX_LINE_BYTES} bytes"
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return "invalid JSON"
    if not isinstance(row, dict):
        return "record is not an object"
    return _parse_row(row, run)


def load_events(path: Path, seat: str | None = None, model: str | None = None,
                max_records: int = MAX_RECORDS) -> Telemetry:
    assert isinstance(path, Path) and 0 < max_records <= MAX_RECORDS
    files = retry_storm._event_files(path)
    events: list[Event] = []
    findings: list[str] = []
    records = invalid = 0
    for file in files:
        for number, raw in retry_storm._lines(file, max_records):
            if raw is not None and not raw.strip():
                continue
            records += 1
            if records > max_records:
                raise ValueError(f"telemetry exceeds {max_records} records")
            parsed = _parse_record(raw, file.stem)
            if isinstance(parsed, str):
                invalid += 1
                if len(findings) < MAX_FINDINGS:
                    findings.append(f"{file.name}:{number}: {parsed}")
            elif seat in (None, parsed.seat) and model in (None, parsed.model):
                events.append(parsed)
    if records == 0:
        raise ValueError(f"no telemetry records in {path}")
    if (seat is not None or model is not None) and not events:
        raise ValueError("no events match the --seat and --model filters")
    assert invalid <= records and len(events) <= records - invalid
    return Telemetry(len(files), records, invalid, tuple(findings), tuple(events))


def _percentile(ordered: Sequence[float], fraction: float) -> float:
    assert ordered and 0 < fraction <= 1
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _summarize(events: Sequence[Event]) -> dict[str, Any]:
    assert len(events) <= MAX_RECORDS
    by_kind: dict[str, list[float | None]] = {kind: [] for kind in KIND_FIELD}
    for event in events:
        by_kind[event.kind].append(event.ms)
    waits = sorted(ms for ms in by_kind["backoff"] if ms is not None)
    assert len(waits) == len(by_kind["backoff"])
    advertised = [ms for ms in by_kind["rate_limit"] if ms is not None]
    stamps = [event.ts for event in events]
    return {
        "events": len(events),
        "runs": len({event.run for event in events}),
        "providers": sorted({event.provider for event in events}),
        "rate_limits": len(by_kind["rate_limit"]),
        "timeouts": len(by_kind["timeout"]),
        "backoffs": len(waits),
        "retry_after_ms_max": round(max(advertised), 3) if advertised else None,
        "timeout_ms_total": round(math.fsum(ms for ms in by_kind["timeout"] if ms is not None), 3),
        "backoff_ms_total": round(math.fsum(waits), 3),
        "backoff_ms_p95": round(_percentile(waits, 0.95), 3) if waits else None,
        "backoff_ms_max": round(waits[-1], 3) if waits else None,
        "first_ts": round(min(stamps), 3) if stamps else None,
        "last_ts": round(max(stamps), 3) if stamps else None,
    }


def _rollup(events: Sequence[Event], keys: tuple[str, ...], counted: str | None) -> list[dict[str, Any]]:
    groups: dict[tuple[str, ...], list[Event]] = {}
    for event in events:
        groups.setdefault(tuple(getattr(event, key) for key in keys), []).append(event)
    rows: list[dict[str, Any]] = []
    for names, members in sorted(groups.items()):
        row = {**dict(zip(keys, names, strict=True)), **_summarize(members)}
        if counted is not None:
            row[counted + "s"] = len({getattr(member, counted) for member in members})
        rows.append(row)
    assert sum(row["events"] for row in rows) == len(events)
    return rows


def _flags(row: Mapping[str, Any], limits: Limits) -> list[str]:
    return sorted(
        flag for flag, key, name in LIMIT_FLAGS
        if getattr(limits, name) is not None and row[key] > getattr(limits, name)
    )


def build_report(path: Path, limits: Limits = NO_LIMITS, seat: str | None = None, model: str | None = None,
                 max_records: int = MAX_RECORDS) -> dict[str, Any]:
    telemetry = load_events(path, seat, model, max_records)
    cells = _rollup(telemetry.events, ("seat", "model"), None)
    for cell in cells:
        cell["flags"] = _flags(cell, limits)
    flagged = sum(1 for cell in cells if cell["flags"])
    return {
        "schema": SCHEMA, "limits": dataclasses.asdict(limits), "files": telemetry.files,
        "records": telemetry.records, "invalid_records": telemetry.invalid, "findings": list(telemetry.findings),
        "events": len(telemetry.events), "totals": _summarize(telemetry.events), "cells": cells,
        "seats": _rollup(telemetry.events, ("seat",), "model"),
        "models": _rollup(telemetry.events, ("model",), "seat"),
        "flagged_cells": flagged, "ok": not (telemetry.invalid or flagged),
    }


def _text(value: Any) -> str:
    if isinstance(value, list):
        return ",".join(value) or "none"
    return "none" if value is None else str(value)


def _pairs(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    return " ".join(f"{key}={_text(row[key])}" for key in keys if key in row)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [_pairs(report, HEAD_TEXT), f"totals {_pairs(report['totals'], ROW_TEXT)}"]
    for label, key in ROLLUPS:
        lines.extend(f"{label} {_pairs(row, ROW_TEXT)}" for row in report[key])
    lines.extend(f"finding {finding}" for finding in report["findings"])
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        sys.stdout.write(rendered + "\n")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        limits = Limits(args.max_rate_limits, args.max_timeouts, args.max_backoff_ms)
        return _emit(args, build_report(args.events, limits, seat=args.seat, model=args.model))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_seat(rng: random.Random, seat: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    clock = rng.uniform(0.0, 1.0)
    for _ in range(DST_REQUESTS):
        model = rng.choice(DST_MODELS)
        base: dict[str, Any] = {"run": "dst", "seat": seat, "model": model}
        if seat != DST_SEATS[-1]:
            base["provider"] = model.partition("/")[0]
        clock += rng.uniform(0.5, 2.0)
        for attempt in range(rng.choice((0, 0, 1, 2, 3))):
            fault = rng.choice(("rate_limit", "timeout"))
            row = {**base, "ts": clock, "kind": fault}
            if fault == "timeout":
                row["elapsed_ms"] = rng.choice((5000.0, 30000.0))
                clock += row["elapsed_ms"] / 1000.0
            elif rng.random() < 0.7:
                row["retry_after_ms"] = round(rng.uniform(100.0, 3000.0), 3)
            wait = round(min(30000.0, 500.0 * 2 ** attempt) * rng.uniform(0.5, 1.0), 3)
            rows.extend((row, {**base, "ts": clock, "kind": "backoff", "wait_ms": wait}))
            clock += wait / 1000.0
    return rows


def _dst_write(path: Path, lines: Sequence[bytes], tail: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(line + b"\n" for line in lines) + tail)
    return path


def _dst_encode(rows: Sequence[Mapping[str, Any]]) -> list[bytes]:
    return [json.dumps(row, sort_keys=True).encode("utf-8") for row in rows]


def _dst_oracle(rows: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    cells: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        cell = cells.setdefault((row["seat"], row["model"]), {"rate_limit": 0, "timeout": 0, "backoff": 0, "waits": []})
        cell[row["kind"]] += 1
        if row["kind"] == "backoff":
            cell["waits"].append(row["wait_ms"])
    return cells


def _dst_check(report: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> None:
    oracle = _dst_oracle(rows)
    cells = report["cells"]
    assert [(cell["seat"], cell["model"]) for cell in cells] == sorted(oracle)
    for cell in cells:
        want = oracle[(cell["seat"], cell["model"])]
        waits = want["waits"]
        counts = (cell["rate_limits"], cell["timeouts"], cell["backoffs"])
        assert counts == (want["rate_limit"], want["timeout"], want["backoff"]), cell
        assert cell["events"] == sum(counts) and cell["backoffs"] == cell["rate_limits"] + cell["timeouts"]
        assert cell["backoff_ms_total"] == round(math.fsum(waits), 3) and cell["backoff_ms_max"] == max(waits)
        assert cell["backoff_ms_p95"] in waits and cell["backoff_ms_p95"] <= cell["backoff_ms_max"]
        assert sum(1 for wait in waits if wait <= cell["backoff_ms_p95"]) >= 0.95 * len(waits)
        unknown = cell["seat"] == DST_SEATS[-1]
        assert cell["providers"] == [UNKNOWN_PROVIDER if unknown else cell["model"].partition("/")[0]]
        assert cell["runs"] == 1 and cell["first_ts"] <= cell["last_ts"] and cell["flags"] == []
    totals = report["totals"]
    for key in ("seats", "models", "cells"):
        for name in ("events", "rate_limits", "timeouts", "backoffs"):
            assert sum(row[name] for row in report[key]) == totals[name], (key, name)
    assert totals["events"] == report["events"] == report["records"] == len(rows)
    assert totals["first_ts"] == round(min(row["ts"] for row in rows), 3)
    assert all(row["models"] == sum(1 for seat, _ in oracle if seat == row["seat"]) for row in report["seats"])
    assert all(row["seats"] == sum(1 for _, model in oracle if model == row["model"]) for row in report["models"])
    assert report["ok"] and report["invalid_records"] == report["flagged_cells"] == 0


def _dst_limits(directory: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    oracle = _dst_oracle(rows)
    for flag, kind, name in (("rate_limit_budget", "rate_limit", "max_rate_limits"),
                             ("timeout_budget", "timeout", "max_timeouts")):
        peak = max(cell[kind] for cell in oracle.values())
        assert peak > 0
        report = build_report(directory, Limits(**{name: peak - 1}))
        flagged = sorted(key for key, cell in oracle.items() if cell[kind] >= peak)
        assert [(cell["seat"], cell["model"]) for cell in report["cells"] if cell["flags"]] == flagged
        assert all(cell["flags"] in ([], [flag]) for cell in report["cells"])
        assert report["flagged_cells"] == len(flagged) > 0 and not report["ok"]
        assert build_report(directory, Limits(**{name: peak}))["ok"]
    report = build_report(directory, Limits(0, 0, 0.0))
    assert report["flagged_cells"] == len(oracle) and report["limits"]["max_backoff_ms"] == 0.0
    assert all(cell["flags"] == sorted(flag for flag, _, _ in LIMIT_FLAGS) for cell in report["cells"])
    budget = max(round(math.fsum(cell["waits"]), 3) for cell in oracle.values())
    assert build_report(directory, Limits(max_backoff_ms=budget))["ok"]


def _dst_seed(root: Path, seed: int) -> tuple[Path, Path, dict[str, Any]]:
    rng = random.Random(seed)
    per_seat = {seat: _dst_seat(rng, seat) for seat in DST_SEATS}
    rows = [row for seat_rows in per_seat.values() for row in seat_rows]
    directory = root / f"seed-{seed}"
    for seat, seat_rows in per_seat.items():
        _dst_write(directory / f"{seat}.jsonl", _dst_encode(seat_rows))
    report = build_report(directory)
    assert canon(report) == canon(build_report(directory)) and report["files"] == len(DST_SEATS)
    _dst_check(report, rows)
    _dst_limits(directory, rows)
    merged = _dst_encode(rows)
    rng.shuffle(merged)
    shuffled = _dst_write(root / f"shuffled-{seed}.jsonl", merged)
    assert canon({**build_report(shuffled), "files": len(DST_SEATS)}) == canon(report)
    return directory, shuffled, report


def _dst_fault_lines() -> tuple[bytes, ...]:
    base = '"ts": 1, "seat": "x", "model": "m"'
    tails = ('"kind": "retry"', '"kind": ["backoff"]', '"kind": "backoff"', '"kind": "backoff", "wait_ms": -1',
             '"kind": "backoff", "wait_ms": 1e12', '"kind": "backoff", "wait_ms": "5"',
             '"kind": "rate_limit", "retry_after_ms": NaN', '"kind": "timeout", "elapsed_ms": false',
             '"kind": "timeout", "provider": 7', '"kind": "timeout", "run": ""')
    heads = ('"ts": NaN', '"ts": 1e999', '"ts": true', '"ts": -1')
    return (b'{"ts": 1', b"[]", b"\xff\xfe\x00", b"[" * 60_000, b"x" * (MAX_LINE_BYTES * 2 + 7),
            b'{"ts": 1, "seat": "x", "kind": "timeout"}',
            b'{"ts": 1, "seat": "", "model": "m", "kind": "timeout"}',
            b'{"ts": 1, "seat": "x", "model": "' + b"m" * (MAX_NAME_CHARS + 1) + b'", "kind": "timeout"}',
            *(f'{{{head}, "seat": "x", "model": "m", "kind": "timeout"}}'.encode() for head in heads),
            *(f"{{{base}, {tail}}}".encode() for tail in tails))


def _dst_faults(root: Path, shuffled: Path, clean: Mapping[str, Any]) -> Path:
    rng = random.Random(0x5EED)
    lines = shuffled.read_bytes().splitlines()
    faults = _dst_fault_lines()
    for fault in (*faults, b"", b"   "):
        lines.insert(rng.randrange(len(lines) + 1), fault)
    path = _dst_write(root / "faults" / "events.jsonl", lines, b'{"ts": 3, "seat": "torn"')
    report = build_report(path)
    assert report["invalid_records"] == len(faults) + 1 and not report["ok"] and report["flagged_cells"] == 0
    assert report["records"] == report["events"] + report["invalid_records"]
    assert len(report["findings"]) == MAX_FINDINGS < len(faults)
    assert all(finding.startswith("events.jsonl:") for finding in report["findings"])
    for key in ("events", "totals", "cells", "seats", "models"):
        assert report[key] == clean[key], key
    assert "finding events.jsonl:" in format_text(report)
    try:
        build_report(shuffled, max_records=5)
    except ValueError as exc:
        assert "exceeds 5 records" in str(exc)
    else:
        raise AssertionError("record bound must fail")
    return path


def _dst_literal(root: Path) -> None:
    rows = _dst_encode([
        {"ts": 1.0, "seat": "a", "model": "m", "kind": "rate_limit", "retry_after_ms": 1500},
        {"ts": 1.0, "seat": "a", "model": "m", "kind": "backoff", "wait_ms": 1500},
        {"ts": 2.5, "seat": "a", "model": "m", "kind": "timeout", "elapsed_ms": 30000},
        {"ts": 32.5, "seat": "a", "model": "m", "kind": "backoff", "wait_ms": 250.5},
        {"ts": 40, "seat": "b", "model": "m", "kind": "rate_limit", "provider": "alpha"},
    ])
    _dst_write(root / "literal" / "first.jsonl", rows[:3])
    _dst_write(root / "literal" / "second.jsonl", rows[3:])
    report = build_report(root / "literal")
    assert report["cells"][0] == {
        "seat": "a", "model": "m", "events": 4, "runs": 2, "providers": [UNKNOWN_PROVIDER],
        "rate_limits": 1, "timeouts": 1, "backoffs": 2, "retry_after_ms_max": 1500.0,
        "timeout_ms_total": 30000.0, "backoff_ms_total": 1750.5, "backoff_ms_p95": 1500.0,
        "backoff_ms_max": 1500.0, "first_ts": 1.0, "last_ts": 32.5, "flags": [],
    }
    quiet = report["cells"][1]
    assert quiet["retry_after_ms_max"] is None and quiet["backoff_ms_p95"] is None and quiet["backoff_ms_total"] == 0.0
    assert quiet["providers"] == ["alpha"] and quiet["runs"] == 1 and report["files"] == 2 and report["ok"]
    assert [row["models"] for row in report["seats"]] == [1, 1]
    assert len(report["models"]) == 1 and report["models"][0]["seats"] == 2 and report["models"][0]["runs"] == 2
    assert report["totals"]["providers"] == ["alpha", UNKNOWN_PROVIDER] and report["totals"]["last_ts"] == 40.0
    text = format_text(report).splitlines()
    assert text[0] == "schema=1 files=2 records=5 invalid_records=0 events=5 flagged_cells=0 ok=True"
    assert text[3].startswith("cell seat=b model=m events=1 runs=1 rate_limits=1 timeouts=0 backoffs=0 retry_after_ms_max=none")
    assert text[3].endswith("providers=alpha flags=none") and text[4].startswith("seat seat=a models=1 events=4")
    assert text[6].startswith("model model=m seats=2 events=5") and len(text) == 7
    assert _percentile((1.0, 2.0, 3.0, 4.0), 0.5) == 2.0 and _percentile((1.0,), 0.95) == 1.0
    assert _percentile(tuple(float(n) for n in range(1, 101)), 0.95) == 95.0


def _dst_usage(root: Path, directory: Path) -> None:
    empty = root / "empty"
    empty.mkdir(exist_ok=True)
    blank = _dst_write(root / "blank.jsonl", (b"", b"  "))
    events = ("--events", str(directory))
    blocked = str(blank / "nested" / "report.json")
    bad = ((), ("--events", str(root / "missing")), ("--events", str(empty)), ("--events", str(blank)),
           (*events, "--max-rate-limits", "-1"), (*events, "--max-timeouts", "1.5"),
           (*events, "--max-backoff-ms", "nan"), (*events, "--seat", "nobody"),
           (*events, "--model", "nobody"), (*events, "--out", blocked))
    for argv in bad:
        code, output, errors = retry_storm._capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = retry_storm._capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--max-rate-limits", "--json", "--strict", "--out"))


def _dst_cli(root: Path, directory: Path, faulty: Path, clean: Mapping[str, Any]) -> None:
    capture = retry_storm._capture
    events = ("--events", str(directory))
    code, output, errors = capture(lambda: main((*events, "--json", "--strict")))
    assert code == 0 and errors == "" and output == canon(clean) + "\n"
    code, output, errors = capture(lambda: main((*events, "--json", "--strict", "--max-backoff-ms", "0")))
    assert code == 1 and errors == "" and json.loads(output)["flagged_cells"] == len(clean["cells"])
    code, output, errors = capture(lambda: main((*events, "--max-rate-limits", "0", "--max-timeouts", "0")))
    assert code == 0 and errors == "" and "flags=rate_limit_budget,timeout_budget" in output
    code, output, errors = capture(lambda: main(("--events", str(faulty), "--strict")))
    assert code == 1 and errors == "" and "finding events.jsonl:" in output
    code, output, errors = capture(lambda: main(("--events", str(faulty))))
    assert code == 0 and errors == "" and "ok=False" in output
    seat, model = DST_SEATS[0], DST_MODELS[0]
    code, output, errors = capture(lambda: main((*events, "--strict", "--seat", seat)))
    assert code == 0 and f"cell seat={seat} " in output and f"seat={DST_SEATS[1]}" not in output
    code, output, errors = capture(lambda: main((*events, "--json", "--seat", seat, "--model", model)))
    filtered = json.loads(output)
    assert code == 0 and [(cell["seat"], cell["model"]) for cell in filtered["cells"]] == [(seat, model)]
    assert filtered["cells"][0] == next(cell for cell in clean["cells"] if (cell["seat"], cell["model"]) == (seat, model))
    target = root / "nested" / "telemetry.json"
    code, output, errors = capture(lambda: main((*events, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(clean) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    seeds = [_dst_seed(root, seed) for seed in range(DST_SEEDS)]
    assert len({canon(report) for _, _, report in seeds}) == DST_SEEDS
    directory, shuffled, clean = seeds[0]
    faulty = _dst_faults(root, shuffled, clean)
    _dst_literal(root)
    _dst_usage(root, directory)
    _dst_cli(root, directory, faulty, clean)
    args = build_parser().parse_args(("--events", str(directory)))
    assert Limits(args.max_rate_limits, args.max_timeouts, args.max_backoff_ms) == Limits()
    assert args.seat is None and args.model is None and args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

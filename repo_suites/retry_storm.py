from __future__ import annotations

import argparse
import dataclasses
import json
import math
import random
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import IO, Any

from .rt_common import canon

SCHEMA = 1
MAX_FILES = 256
MAX_RECORDS = 200_000
MAX_LINE_BYTES = 65_536
MAX_DRAIN_CHUNKS = 1 << 16
MAX_FINDINGS = 20
MAX_NAME_CHARS = 256
MAX_EXPONENT = 64
MAX_MS = 3_600_000.0
RETRYABLE = frozenset({0, 408, 425, 429})
FIELDS = ("ts", "seat", "provider", "request", "status")
COUNT_FLAGS = (("backoff_violations", "backoff_violation"), ("retry_after_ignored", "retry_after_ignored"),
               ("non_retryable_retries", "non_retryable_retry"), ("post_success_retries", "post_success_retry"))
HEAD_TEXT = ("schema", "files", "records", "invalid_records", "attempts", "flagged_cells", "flagged_providers", "ok")
CELL_TEXT = ("seat", "provider", "requests", "attempts", "retries", "amplification", "peak_burst",
             "backoff_violations", "retry_after_ignored", "min_gap_ms")
PROVIDER_TEXT = ("provider", "seats", "flagged_seats", "attempts", "amplification", "peak_burst")
SUM_KEYS = ("requests", "attempts", "retries", "throttled", "failures", *(key for key, _ in COUNT_FLAGS))
DST_SEATS = ("calm", "deaf", "storm", "stubborn")
DST_REQUESTS = 40
DST_SEEDS = 6


@dataclasses.dataclass(frozen=True)
class Policy:
    base_ms: float = 500.0
    multiplier: float = 2.0
    cap_ms: float = 30_000.0
    jitter: float = 0.5
    max_amplification: float = 2.0
    window_ms: float = 1000.0
    max_burst: int = 10

    def __post_init__(self) -> None:
        assert 0 <= self.base_ms <= self.cap_ms <= MAX_MS and 1 <= self.multiplier <= 16
        assert 0 <= self.jitter <= 1 and 1 <= self.max_amplification <= 1000
        assert 0 < self.window_ms <= MAX_MS and 1 <= self.max_burst <= 1_000_000


@dataclasses.dataclass(frozen=True)
class Attempt:
    run: str
    seat: str
    provider: str
    request: str
    ts: float
    status: int
    retry_after_ms: float | None
    order: int


@dataclasses.dataclass(frozen=True)
class Telemetry:
    files: int
    records: int
    invalid: int
    findings: tuple[str, ...]
    attempts: tuple[Attempt, ...]


def _bounded(low: float, high: float, *, open_low: bool = False, integer: bool = False) -> Callable[[str], float]:
    bracket = "(" if open_low else "["
    message = f"must be a finite {'integer' if integer else 'number'} in {bracket}{low:g}, {high:g}]"

    def parse(raw: str) -> float:
        try:
            value = int(raw) if integer else float(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(message) from exc
        if not math.isfinite(value) or not low <= value <= high or (open_low and value == low):
            raise argparse.ArgumentTypeError(message)
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    defaults = Policy()
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.retry_storm",
        description="Flag backoff violations and retry amplification per seat and provider.",
    )
    parser.add_argument("--events", type=Path, required=True, help="attempt telemetry .jsonl file or directory")
    parser.add_argument("--seat", help="analyze only this seat")
    parser.add_argument("--provider", help="analyze only this provider")
    parser.add_argument("--base-ms", type=_bounded(0, MAX_MS), default=defaults.base_ms)
    parser.add_argument("--multiplier", type=_bounded(1, 16), default=defaults.multiplier)
    parser.add_argument("--cap-ms", type=_bounded(0, MAX_MS), default=defaults.cap_ms)
    parser.add_argument("--jitter", type=_bounded(0, 1), default=defaults.jitter, help="fraction of the nominal delay that jitter may remove")
    parser.add_argument("--max-amplification", type=_bounded(1, 1000), default=defaults.max_amplification)
    parser.add_argument("--window-ms", type=_bounded(0, MAX_MS, open_low=True), default=defaults.window_ms)
    parser.add_argument("--max-burst", type=_bounded(1, 1_000_000, integer=True), default=defaults.max_burst, help="maximum retries inside one window")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any flag or invalid record")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _number(value: Any) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return float(value)


def _parse_fields(row: dict[str, Any]) -> tuple[float, tuple[str, str, str], int, float | None] | str:
    missing = [key for key in FIELDS if key not in row]
    if missing:
        return "missing " + ",".join(missing)
    ts = _number(row["ts"])
    if ts is None or ts < 0:
        return "ts must be a finite nonnegative number"
    names = tuple(row[key] for key in ("seat", "provider", "request"))
    if not all(isinstance(name, str) and 0 < len(name) <= MAX_NAME_CHARS for name in names):
        return "seat, provider and request must be nonempty strings"
    status = row["status"]
    if type(status) is not int or not 0 <= status <= 599:
        return "status must be an integer in 0..599"
    raw_after = row.get("retry_after")
    retry_after = None if raw_after is None else _number(raw_after)
    if raw_after is not None and (retry_after is None or retry_after < 0):
        return "retry_after must be a finite nonnegative number"
    return ts, names, status, None if retry_after is None else retry_after * 1000.0


def _parse_record(raw: bytes | None, run: str, order: int) -> Attempt | str:
    if raw is None:
        return f"line exceeds {MAX_LINE_BYTES} bytes"
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return "invalid JSON"
    if not isinstance(row, dict):
        return "record is not an object"
    fields = _parse_fields(row)
    if isinstance(fields, str):
        return fields
    run_value = row.get("run", run)
    if not isinstance(run_value, str) or not 0 < len(run_value) <= MAX_NAME_CHARS:
        return "run must be a nonempty string"
    ts, (seat, provider, request), status, retry_after_ms = fields
    return Attempt(run_value, seat, provider, request, ts, status, retry_after_ms, order)


def _event_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise ValueError(f"events path not found: {path}")
    files = sorted(item for item in islice(path.glob("*.jsonl"), MAX_FILES + 1) if item.is_file())
    if not 0 < len(files) <= MAX_FILES:
        raise ValueError(f"expected 1 to {MAX_FILES} .jsonl files in {path}")
    return files


def _drain(handle: IO[bytes]) -> None:
    for _ in range(MAX_DRAIN_CHUNKS):
        chunk = handle.readline(MAX_LINE_BYTES + 1)
        if not chunk or chunk.endswith(b"\n"):
            return
    raise ValueError(f"line exceeds {MAX_DRAIN_CHUNKS} chunks")


def _lines(file: Path, max_lines: int) -> Iterator[tuple[int, bytes | None]]:
    with file.open("rb") as handle:
        for number in range(1, max_lines + 2):
            raw = handle.readline(MAX_LINE_BYTES + 1)
            if not raw:
                return
            if len(raw) > MAX_LINE_BYTES and not raw.endswith(b"\n"):
                _drain(handle)
                yield number, None
            else:
                yield number, raw
    raise ValueError(f"{file.name}: more than {max_lines + 1} lines")


def load_attempts(path: Path, seat: str | None = None, provider: str | None = None,
                  max_records: int = MAX_RECORDS) -> Telemetry:
    assert isinstance(path, Path) and 0 < max_records <= MAX_RECORDS
    files = _event_files(path)
    attempts: list[Attempt] = []
    findings: list[str] = []
    records = invalid = 0
    for file in files:
        for number, raw in _lines(file, max_records):
            if raw is not None and not raw.strip():
                continue
            records += 1
            if records > max_records:
                raise ValueError(f"telemetry exceeds {max_records} records")
            parsed = _parse_record(raw, file.stem, records)
            if isinstance(parsed, str):
                invalid += 1
                if len(findings) < MAX_FINDINGS:
                    findings.append(f"{file.name}:{number}: {parsed}")
            elif seat in (None, parsed.seat) and provider in (None, parsed.provider):
                attempts.append(parsed)
    if records == 0:
        raise ValueError(f"no telemetry records in {path}")
    if (seat is not None or provider is not None) and not attempts:
        raise ValueError("no attempts match the --seat and --provider filters")
    assert invalid <= records and len(attempts) <= records - invalid
    return Telemetry(len(files), records, invalid, tuple(findings), tuple(attempts))


def _nominal_ms(policy: Policy, retry: int) -> float:
    assert retry >= 1
    return min(policy.cap_ms, policy.base_ms * policy.multiplier ** min(retry - 1, MAX_EXPONENT))


def _required_ms(policy: Policy, retry: int, retry_after_ms: float | None) -> float:
    floor = _nominal_ms(policy, retry) * (1.0 - policy.jitter)
    return floor if retry_after_ms is None else max(floor, retry_after_ms)


def _status_class(status: int) -> str:
    assert 0 <= status <= 599
    if 200 <= status < 400:
        return "ok"
    if status in RETRYABLE or status >= 500:
        return "retryable"
    return "fatal"


def _new_cell(seat: str, provider: str) -> dict[str, Any]:
    return {"seat": seat, "provider": provider, "max_attempts": 0, "min_gap_ms": None, **dict.fromkeys(SUM_KEYS, 0)}


def _judge_retry(cell: dict[str, Any], previous: Attempt, gap_ms: float, retry: int, policy: Policy) -> None:
    kind = _status_class(previous.status)
    if kind == "ok":
        cell["post_success_retries"] += 1
    elif kind == "fatal":
        cell["non_retryable_retries"] += 1
    elif gap_ms < _required_ms(policy, retry, previous.retry_after_ms):
        cell["backoff_violations"] += 1
        if previous.retry_after_ms is not None and gap_ms < previous.retry_after_ms:
            cell["retry_after_ignored"] += 1


def _walk_request(attempts: Sequence[Attempt], policy: Policy, cell: dict[str, Any]) -> list[float]:
    assert 0 < len(attempts) <= MAX_RECORDS
    ordered = sorted(attempts, key=lambda attempt: (attempt.ts, attempt.order))
    times: list[float] = []
    for retry in range(1, len(ordered)):
        previous, current = ordered[retry - 1], ordered[retry]
        gap_ms = (current.ts - previous.ts) * 1000.0
        assert gap_ms >= 0
        low = cell["min_gap_ms"]
        cell["min_gap_ms"] = gap_ms if low is None else min(low, gap_ms)
        _judge_retry(cell, previous, gap_ms, retry, policy)
        times.append(current.ts)
    cell["requests"] += 1
    cell["attempts"] += len(ordered)
    cell["retries"] += len(ordered) - 1
    cell["max_attempts"] = max(cell["max_attempts"], len(ordered))
    cell["throttled"] += sum(1 for attempt in ordered if attempt.status == 429)
    cell["failures"] += sum(1 for attempt in ordered if _status_class(attempt.status) != "ok")
    return times


def _peak_burst(times: Sequence[float], window_ms: float) -> int:
    assert window_ms > 0
    ordered = sorted(times)
    peak = start = 0
    for end, ts in enumerate(ordered):
        for _ in range(end - start + 1):
            if (ts - ordered[start]) * 1000.0 < window_ms:
                break
            start += 1
        assert start <= end
        peak = max(peak, end - start + 1)
    assert peak <= len(ordered)
    return peak


def _flags(row: Mapping[str, Any], policy: Policy) -> list[str]:
    flags = [flag for key, flag in COUNT_FLAGS if row[key] > 0]
    if row["amplification"] > policy.max_amplification:
        flags.append("amplification")
    if row["peak_burst"] > policy.max_burst:
        flags.append("retry_burst")
    if row.get("flagged_seats", 0) >= 2:
        flags.append("correlated_storm")
    return sorted(flags)


def _finish_cell(cell: dict[str, Any], times: Sequence[float], policy: Policy) -> None:
    assert cell["requests"] > 0 and cell["attempts"] == cell["requests"] + cell["retries"]
    cell["amplification"] = round(cell["attempts"] / cell["requests"], 6)
    cell["peak_burst"] = _peak_burst(times, policy.window_ms)
    if cell["min_gap_ms"] is not None:
        cell["min_gap_ms"] = round(cell["min_gap_ms"], 6)
    cell["flags"] = _flags(cell, policy)


def _provider_row(provider: str, cells: Sequence[Mapping[str, Any]], times: Sequence[float],
                  policy: Policy) -> dict[str, Any]:
    assert cells and all(cell["provider"] == provider for cell in cells)
    row: dict[str, Any] = {key: sum(cell[key] for cell in cells) for key in SUM_KEYS}
    row.update({
        "provider": provider,
        "seats": len(cells),
        "flagged_seats": sum(1 for cell in cells if cell["flags"]),
        "amplification": round(row["attempts"] / row["requests"], 6),
        "peak_burst": _peak_burst(times, policy.window_ms),
    })
    row["flags"] = _flags(row, policy)
    return row


def analyze(attempts: Sequence[Attempt], policy: Policy) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    assert len(attempts) <= MAX_RECORDS
    groups: dict[tuple[str, str], dict[tuple[str, str], list[Attempt]]] = {}
    for attempt in attempts:
        requests = groups.setdefault((attempt.seat, attempt.provider), {})
        requests.setdefault((attempt.run, attempt.request), []).append(attempt)
    cells: list[dict[str, Any]] = []
    provider_times: dict[str, list[float]] = {}
    for (seat, provider), requests in sorted(groups.items()):
        cell = _new_cell(seat, provider)
        times: list[float] = []
        for key in sorted(requests):
            times.extend(_walk_request(requests[key], policy, cell))
        _finish_cell(cell, times, policy)
        provider_times.setdefault(provider, []).extend(times)
        cells.append(cell)
    providers = [
        _provider_row(provider, [cell for cell in cells if cell["provider"] == provider], times, policy)
        for provider, times in sorted(provider_times.items())
    ]
    assert sum(cell["attempts"] for cell in cells) == len(attempts)
    return cells, providers


def build_report(path: Path, policy: Policy, seat: str | None = None, provider: str | None = None,
                 max_records: int = MAX_RECORDS) -> dict[str, Any]:
    telemetry = load_attempts(path, seat, provider, max_records)
    cells, providers = analyze(telemetry.attempts, policy)
    flagged_cells = sum(1 for cell in cells if cell["flags"])
    flagged_providers = sum(1 for row in providers if row["flags"])
    return {
        "schema": SCHEMA, "policy": dataclasses.asdict(policy), "files": telemetry.files,
        "records": telemetry.records, "invalid_records": telemetry.invalid, "findings": list(telemetry.findings),
        "attempts": len(telemetry.attempts), "cells": cells, "providers": providers,
        "flagged_cells": flagged_cells, "flagged_providers": flagged_providers,
        "ok": not (telemetry.invalid or flagged_cells or flagged_providers),
    }


def _pairs(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    flags = f" flags={','.join(row['flags']) or 'none'}" if "flags" in row else ""
    return " ".join(f"{key}={row[key]}" for key in keys) + flags


def format_text(report: Mapping[str, Any]) -> str:
    lines = [_pairs(report, HEAD_TEXT)]
    lines.extend(f"cell {_pairs(cell, CELL_TEXT)}" for cell in report["cells"])
    lines.extend(f"provider {_pairs(row, PROVIDER_TEXT)}" for row in report["providers"])
    lines.extend(f"finding {finding}" for finding in report["findings"])
    return "\n".join(lines)


def _policy(args: argparse.Namespace) -> Policy:
    if args.cap_ms < args.base_ms:
        raise ValueError("--cap-ms must be at least --base-ms")
    return Policy(args.base_ms, args.multiplier, args.cap_ms, args.jitter,
                  args.max_amplification, args.window_ms, args.max_burst)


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
        report = build_report(args.events, _policy(args), seat=args.seat, provider=args.provider)
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_plan(rng: random.Random, seat: str, policy: Policy) -> tuple[list[int], list[float], float | None]:
    if seat == "calm":
        failures = rng.choice((0, 0, 0, 1))
        statuses = [rng.choice((429, 503, 0)) for _ in range(failures)]
        delays = [max(_nominal_ms(policy, n) * rng.uniform(1.05 - policy.jitter, 1.0), 105.0) for n in range(1, failures + 1)]
        return [*statuses, 200], delays, 0.1
    if seat == "deaf":
        return [429, 200], [_nominal_ms(policy, 1) * rng.uniform(0.6, 1.0)], 3.0
    if seat == "storm":
        failures = rng.randint(3, 5)
        statuses = [rng.choice((429, 500, 502, 503, 0)) for _ in range(failures)]
        return [*statuses, 200], [rng.uniform(1.0, 5.0) for _ in range(failures)], None
    assert seat == "stubborn"
    return [400, 200], [1000.0], None


def _dst_seat(rng: random.Random, seat: str, policy: Policy) -> list[dict[str, Any]]:
    provider = "alpha" if seat in ("calm", "deaf") else "beta"
    rows: list[dict[str, Any]] = []
    clock = rng.uniform(0.0, 1.0)
    for index in range(DST_REQUESTS):
        clock += rng.uniform(0.05, 0.1) if seat == "storm" else rng.uniform(0.5, 2.0)
        statuses, delays, retry_after = _dst_plan(rng, seat, policy)
        assert len(delays) == len(statuses) - 1
        for attempt, status in enumerate(statuses):
            row = {"run": "dst", "seat": seat, "provider": provider, "request": f"{seat}-{index}",
                   "ts": clock, "status": status}
            if status == 429 and retry_after is not None:
                row["retry_after"] = retry_after
            rows.append(row)
            clock += delays[attempt] / 1000.0 if attempt < len(delays) else 0.0
    return rows


def _dst_write(path: Path, lines: Sequence[bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(line + b"\n" for line in lines))
    return path


def _dst_encode(rows: Sequence[Mapping[str, Any]]) -> list[bytes]:
    return [json.dumps(row, sort_keys=True).encode("utf-8") for row in rows]


def _dst_invariants(report: Mapping[str, Any]) -> None:
    cells = report["cells"]
    for cell in cells:
        assert cell["attempts"] == cell["requests"] + cell["retries"]
        judged = cell["backoff_violations"] + cell["non_retryable_retries"] + cell["post_success_retries"]
        assert judged <= cell["retries"] and cell["retry_after_ignored"] <= cell["backoff_violations"]
        assert cell["amplification"] >= 1.0 and cell["peak_burst"] <= cell["retries"]
        assert cell["flags"] == sorted(cell["flags"]) and cell["throttled"] <= cell["failures"]
    for row in report["providers"]:
        members = [cell for cell in cells if cell["provider"] == row["provider"]]
        assert row["seats"] == len(members) and row["attempts"] == sum(cell["attempts"] for cell in members)
        assert row["peak_burst"] >= max(cell["peak_burst"] for cell in members)
    assert report["attempts"] == sum(cell["attempts"] for cell in cells)
    flagged = report["invalid_records"] or report["flagged_cells"] or report["flagged_providers"]
    assert report["ok"] == (not flagged)


def _dst_expectations(report: Mapping[str, Any]) -> None:
    flags = {cell["seat"]: set(cell["flags"]) for cell in report["cells"]}
    assert flags["calm"] == set() and "amplification" not in flags["deaf"], flags
    assert {"backoff_violation", "retry_after_ignored"} <= flags["deaf"], flags
    assert {"amplification", "backoff_violation", "retry_burst"} <= flags["storm"], flags
    assert flags["stubborn"] == {"non_retryable_retry"}, flags
    providers = {row["provider"]: set(row["flags"]) for row in report["providers"]}
    assert "correlated_storm" in providers["beta"] and "retry_burst" in providers["beta"]
    assert "correlated_storm" not in providers["alpha"] and "retry_burst" not in providers["alpha"]
    assert not report["ok"] and report["invalid_records"] == 0


def _dst_seed(root: Path, seed: int, policy: Policy) -> tuple[Path, dict[str, Any]]:
    rng = random.Random(seed)
    per_seat = {seat: _dst_seat(rng, seat, policy) for seat in DST_SEATS}
    directory = root / f"seed-{seed}"
    for seat, rows in per_seat.items():
        _dst_write(directory / f"{seat}.jsonl", _dst_encode(rows))
    report = build_report(directory, policy)
    assert canon(report) == canon(build_report(directory, policy))
    assert report["files"] == len(DST_SEATS) and report["records"] == report["attempts"]
    _dst_invariants(report)
    _dst_expectations(report)
    merged = _dst_encode([row for rows in per_seat.values() for row in rows])
    rng.shuffle(merged)
    shuffled = build_report(_dst_write(root / f"shuffled-{seed}.jsonl", merged), policy)
    assert shuffled["cells"] == report["cells"] and shuffled["providers"] == report["providers"]
    return directory, report


def _dst_fault_lines() -> tuple[bytes, ...]:
    base = '"seat": "x", "provider": "p", "request": "r"'
    templated = (('"ts": NaN', '"status": 200'), ('"ts": 1e999', '"status": 200'), ('"ts": true', '"status": 200'),
                 ('"ts": 1', '"status": "429"'), ('"ts": 1', '"status": 700'),
                 ('"ts": 1', '"status": 429, "retry_after": -1'), ('"ts": 1', '"status": 200, "run": ""'))
    return (b'{"ts": 1', b"[]", b"\xff\xfe\x00", b"[" * 60_000, b"x" * (MAX_LINE_BYTES * 2 + 7),
            b'{"ts": 1, "seat": "x", "request": "r", "status": 200}',
            b'{"ts": 1, "seat": "", "provider": "p", "request": "r", "status": 200}',
            *(f"{{{head}, {base}, {tail}}}".encode() for head, tail in templated))


def _dst_faults(root: Path, seed: int, policy: Policy) -> None:
    rng = random.Random(seed ^ 0x5EED)
    lines = _dst_encode(_dst_seat(rng, "storm", policy) + _dst_seat(rng, "calm", policy))
    faults = _dst_fault_lines()
    for fault in (*faults, b"", b"   "):
        lines.insert(rng.randrange(len(lines) + 1), fault)
    report = build_report(_dst_write(root / "faults" / "events.jsonl", lines), policy)
    _dst_invariants(report)
    assert report["invalid_records"] == len(faults) and not report["ok"]
    assert report["records"] == report["attempts"] + len(faults)
    assert len(report["findings"]) == min(len(faults), MAX_FINDINGS)
    assert all(finding.startswith("events.jsonl:") for finding in report["findings"])
    assert any(f"exceeds {MAX_LINE_BYTES}" in finding for finding in report["findings"])
    assert {cell["seat"] for cell in report["cells"]} == {"calm", "storm"} and report["files"] == 1
    try:
        build_report(root / "faults" / "events.jsonl", policy, max_records=5)
    except ValueError as exc:
        assert "exceeds 5 records" in str(exc)
    else:
        raise AssertionError("record bound must fail")


def _dst_usage(root: Path, directory: Path) -> None:
    empty = root / "empty"
    empty.mkdir(exist_ok=True)
    events = ("--events", str(directory))
    bad = ((), ("--events", str(root / "missing")), ("--events", str(empty)), (*events, "--multiplier", "0.5"),
           (*events, "--jitter", "2"), (*events, "--window-ms", "0"), (*events, "--max-burst", "0"),
           (*events, "--base-ms", "nan"), (*events, "--cap-ms", "10"), (*events, "--seat", "nobody"))
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-amplification" in output and errors == ""


def _dst_cli(root: Path, directory: Path, clean: Mapping[str, Any]) -> None:
    events = ("--events", str(directory))
    code, output, errors = _capture(lambda: main((*events, "--json")))
    assert code == 0 and errors == "" and output == canon(clean) + "\n"
    code, output, errors = _capture(lambda: main((*events, "--json", "--strict")))
    assert code == 1 and errors == "" and not json.loads(output)["ok"]
    code, output, errors = _capture(lambda: main((*events, "--strict", "--seat", "calm")))
    assert code == 0 and errors == "" and "seat=calm" in output and "seat=storm" not in output
    code, output, errors = _capture(lambda: main((*events, "--strict", "--json", "--provider", "alpha")))
    filtered = json.loads(output)
    assert code == 1 and {cell["seat"] for cell in filtered["cells"]} == {"calm", "deaf"}
    code, output, errors = _capture(lambda: main((*events, "--seat", "deaf", "--jitter", "1", "--json", "--strict")))
    assert code == 1 and "retry_after_ignored" in json.loads(output)["cells"][0]["flags"]
    lenient = (*events, "--json", "--max-amplification", "10", "--max-burst", "1000", "--base-ms", "0", "--seat", "storm")
    code, output, errors = _capture(lambda: main(lenient))
    assert code == 0 and json.loads(output)["cells"][0]["flags"] == []
    target = root / "nested" / "storm.json"
    code, output, errors = _capture(lambda: main((*events, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(clean) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    policy = Policy()
    reports = [_dst_seed(root, seed, policy) for seed in range(DST_SEEDS)]
    assert len({canon(report) for _, report in reports}) == DST_SEEDS
    directory, clean = reports[0]
    _dst_faults(root, 0, policy)
    _dst_usage(root, directory)
    _dst_cli(root, directory, clean)
    assert _peak_burst((), 1.0) == 0 and _peak_burst((0.0, 0.0005, 0.002), 1.0) == 2
    assert _required_ms(policy, 1, None) == 250.0 and _required_ms(policy, 1, 900.0) == 900.0
    assert _nominal_ms(policy, 10_000) == policy.cap_ms
    twice = [Attempt("r", "s", "p", "q", float(order), 200, None, order) for order in range(2)]
    assert analyze(twice, policy)[0][0]["flags"] == ["post_success_retry"]
    args = build_parser().parse_args(("--events", str(directory)))
    assert _policy(args) == policy and not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())

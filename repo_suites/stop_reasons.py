from __future__ import annotations

import argparse
import dataclasses
import json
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
MAX_ERROR_CHARS = 4096
MAX_EXIT_CODE = 1 << 31
MAX_QUANTITY = 1e12
DEFAULT_PASS_THRESHOLD = 1.0
REASONS = ("self_yield", "turn_cap", "wall_clock_cap", "context_overflow", "crash", "unknown")
SOURCES = ("explicit", "refined", "inferred")
ALIASES = {
    **dict.fromkeys(("self_yield", "end_turn", "stop", "yield", "done", "completed"), "self_yield"),
    **dict.fromkeys(("turn_cap", "max_turns", "turn_limit", "max_steps"), "turn_cap"),
    **dict.fromkeys(("wall_clock_cap", "timeout", "agent_timeout", "wall_clock"), "wall_clock_cap"),
    **dict.fromkeys(("context_overflow", "context_length_exceeded", "max_context", "context_window"),
                    "context_overflow"),
    **dict.fromkeys(("crash", "error", "exception", "killed"), "crash"),
}
CAUSES = (
    ("context_overflow", "context_tokens", "context_limit",
     ("context_length", "context window", "maximum context", "prompt is too long", "contextwindowexceeded")),
    ("wall_clock_cap", "wall_seconds", "max_wall_seconds", ("agenttimeout", "wall clock", "wall-clock", "wall_clock")),
    ("turn_cap", "turns", "max_turns", ("max_turns", "maxturns", "turn limit", "turn_limit")),
)
CAUSE_NAMES = tuple(cause for cause, _, _, _ in CAUSES)
QUANTITIES = tuple(key for _, used, limit, _ in CAUSES for key in (used, limit))
LIMIT_KEYS = frozenset(limit for _, _, limit, _ in CAUSES)
NAMES = ("suite", "seat", "model")
RATE_FLAGS = (("crash_rate", "crash", "max_crash_rate"), ("unknown_rate", "unknown", "max_unknown_rate"))
HEAD_TEXT = ("schema", "files", "records", "invalid_records", "seat_runs", "conflicts", "flagged_cells", "ok")
ROW_TEXT = ("suite", "model", "seat_runs", "runs", "seats", "measured", "passed", "pass_rate", "conflicts")
ROLLUPS = (("cell", "cells", ("suite", "model")), ("suite", "suites", ("suite",)), ("model", "models", ("model",)))
DST_SUITES = ("api", "queue", "saga")
DST_MODELS = ("alpha/large", "beta/small")
DST_SEATS = ("planner", "coder")
DST_TRIALS = 10
DST_SEEDS = 4


@dataclasses.dataclass(frozen=True)
class Limits:
    max_crash_rate: float | None = None
    max_unknown_rate: float | None = None

    def __post_init__(self) -> None:
        for rate in (self.max_crash_rate, self.max_unknown_rate):
            assert rate is None or 0 <= rate <= 1


@dataclasses.dataclass(frozen=True)
class SeatRun:
    where: str
    run: str
    suite: str
    seat: str
    model: str
    reason: str
    source: str
    inferred: str
    reward: float | None

    def __post_init__(self) -> None:
        assert self.reason in REASONS and self.inferred in REASONS and self.source in SOURCES
        assert self.reward is None or 0 <= self.reward <= 1

    @property
    def conflict(self) -> bool:
        return self.source == "explicit" and self.inferred not in ("unknown", "self_yield", self.reason)


@dataclasses.dataclass(frozen=True)
class Census:
    files: int
    records: int
    invalid: int
    findings: tuple[str, ...]
    seat_runs: tuple[SeatRun, ...]


NO_LIMITS = Limits()


def build_parser() -> argparse.ArgumentParser:
    rate = retry_storm._bounded(0, 1)
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.stop_reasons",
        description="Classify how each seat run ended and report the census and pass rate per stop reason.",
    )
    parser.add_argument("--runs", type=Path, required=True, help="seat-run .jsonl file or directory")
    parser.add_argument("--suite", help="census only this suite")
    parser.add_argument("--model", help="census only this model")
    parser.add_argument("--pass-threshold", type=retry_storm._bounded(0, 1, open_low=True),
                        default=DEFAULT_PASS_THRESHOLD, help="lowest reward that counts as a pass")
    parser.add_argument("--max-crash-rate", type=rate, help="flag a suite and model cell above this crash share")
    parser.add_argument("--max-unknown-rate", type=rate, help="flag a suite and model cell above this unknown share")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any flag, conflict or invalid record")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_NAME_CHARS


def infer_reason(quantities: Mapping[str, float | None], exit_code: int | None, error: str) -> str:
    text = error.lower()
    for cause, used, limit, markers in CAUSES:
        value, cap = quantities.get(used), quantities.get(limit)
        if (value is not None and cap is not None and value >= cap) or any(mark in text for mark in markers):
            return cause
    if text or (exit_code is not None and exit_code != 0):
        return "crash"
    return "unknown" if exit_code is None else "self_yield"


def _quantities(row: Mapping[str, Any]) -> dict[str, float | None] | str:
    values: dict[str, float | None] = {}
    for key in QUANTITIES:
        raw = row.get(key)
        value = None if raw is None else retry_storm._number(raw)
        if raw is not None and (value is None or not 0 <= value <= MAX_QUANTITY):
            return f"{key} must be a finite number in [0, {MAX_QUANTITY:g}]"
        if key in LIMIT_KEYS and value == 0:
            return f"{key} must be positive"
        values[key] = value
    return values


def _scalars(row: Mapping[str, Any]) -> tuple[str | None, int | None, str, float | None] | str:
    label, exit_code, error, reward = (row.get(key) for key in ("stop_reason", "exit_code", "error", "reward"))
    if label is not None and (not isinstance(label, str) or label.strip().lower() not in ALIASES):
        return "stop_reason must be one of " + ",".join(sorted(ALIASES))
    if exit_code is not None and (type(exit_code) is not int or abs(exit_code) > MAX_EXIT_CODE):
        return "exit_code must be an integer"
    if error is not None and (not isinstance(error, str) or len(error) > MAX_ERROR_CHARS):
        return f"error must be a string of at most {MAX_ERROR_CHARS} characters"
    score = None if reward is None else retry_storm._number(reward)
    if reward is not None and (score is None or not 0 <= score <= 1):
        return "reward must be a finite number in [0, 1]"
    canonical = None if label is None else ALIASES[label.strip().lower()]
    return canonical, exit_code, error or "", score


def _parse_row(row: dict[str, Any], run: str, where: str) -> SeatRun | str:
    missing = [key for key in NAMES if key not in row]
    if missing:
        return "missing " + ",".join(missing)
    names = {key: row[key] for key in NAMES} | {"run": row.get("run", run)}
    bad = sorted(key for key, value in names.items() if not _is_name(value))
    if bad:
        return f"{','.join(bad)} must be nonempty strings of at most {MAX_NAME_CHARS} characters"
    quantities = _quantities(row)
    if isinstance(quantities, str):
        return quantities
    scalars = _scalars(row)
    if isinstance(scalars, str):
        return scalars
    label, exit_code, error, reward = scalars
    inferred = infer_reason(quantities, exit_code, error)
    if label is None:
        reason, source = inferred, "inferred"
    elif label == "crash" and inferred in CAUSE_NAMES:
        reason, source = inferred, "refined"
    else:
        reason, source = label, "explicit"
    return SeatRun(where, names["run"], names["suite"], names["seat"], names["model"],
                   reason, source, inferred, reward)


def _parse_record(raw: bytes | None, run: str, where: str) -> SeatRun | str:
    if raw is None:
        return f"line exceeds {MAX_LINE_BYTES} bytes"
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return "invalid JSON"
    if not isinstance(row, dict):
        return "record is not an object"
    return _parse_row(row, run, where)


def load_seat_runs(path: Path, suite: str | None = None, model: str | None = None,
                   max_records: int = MAX_RECORDS) -> Census:
    assert isinstance(path, Path) and 0 < max_records <= MAX_RECORDS
    files = retry_storm._event_files(path)
    kept: list[SeatRun] = []
    findings: list[str] = []
    seen: set[tuple[str, str]] = set()
    records = invalid = 0
    for file in files:
        for number, raw in retry_storm._lines(file, max_records):
            if raw is not None and not raw.strip():
                continue
            records += 1
            if records > max_records:
                raise ValueError(f"census exceeds {max_records} records")
            where = f"{file.name}:{number}"
            parsed = _parse_record(raw, file.stem, where)
            if not isinstance(parsed, str) and (parsed.run, parsed.seat) in seen:
                parsed = f"duplicate seat run {parsed.run}/{parsed.seat}"
            if isinstance(parsed, str):
                invalid += 1
                if len(findings) < MAX_FINDINGS:
                    findings.append(f"{where}: {parsed}")
                continue
            seen.add((parsed.run, parsed.seat))
            if suite in (None, parsed.suite) and model in (None, parsed.model):
                kept.append(parsed)
    if records == 0:
        raise ValueError(f"no seat-run records in {path}")
    if (suite is not None or model is not None) and not kept:
        raise ValueError("no seat runs match the --suite and --model filters")
    assert invalid <= records and len(kept) <= records - invalid
    return Census(len(files), records, invalid, tuple(findings), tuple(kept))


def _rate(numerator: int, denominator: int) -> float | None:
    assert 0 <= numerator <= denominator
    return round(numerator / denominator, 6) if denominator else None


def _summarize(runs: Sequence[SeatRun], threshold: float) -> dict[str, Any]:
    assert len(runs) <= MAX_RECORDS and 0 < threshold <= 1
    counts = dict.fromkeys(REASONS, 0)
    measured = dict.fromkeys(REASONS, 0)
    passed = dict.fromkeys(REASONS, 0)
    for run in runs:
        counts[run.reason] += 1
        if run.reward is not None:
            measured[run.reason] += 1
            passed[run.reason] += int(run.reward >= threshold)
    total, scored, wins = len(runs), sum(measured.values()), sum(passed.values())
    assert wins <= scored <= total == sum(counts.values())
    return {
        "seat_runs": total, "runs": len({run.run for run in runs}), "seats": len({run.seat for run in runs}),
        "measured": scored, "passed": wins, "pass_rate": _rate(wins, scored),
        "conflicts": sum(1 for run in runs if run.conflict),
        "sources": {source: sum(1 for run in runs if run.source == source) for source in SOURCES},
        "counts": counts, "shares": {reason: _rate(counts[reason], total) for reason in REASONS},
        "measured_by_reason": measured, "passed_by_reason": passed,
        "pass_rate_by_reason": {reason: _rate(passed[reason], measured[reason]) for reason in REASONS},
    }


def _rollup(runs: Sequence[SeatRun], keys: tuple[str, ...], threshold: float) -> list[dict[str, Any]]:
    groups: dict[tuple[str, ...], list[SeatRun]] = {}
    for run in runs:
        groups.setdefault(tuple(getattr(run, key) for key in keys), []).append(run)
    rows: list[dict[str, Any]] = [{**dict(zip(keys, names, strict=True)), **_summarize(members, threshold)}
                                  for names, members in sorted(groups.items())]
    assert sum(row["seat_runs"] for row in rows) == len(runs)
    return rows


def _flags(row: Mapping[str, Any], limits: Limits) -> list[str]:
    return sorted(
        flag for flag, reason, name in RATE_FLAGS
        if getattr(limits, name) is not None and (row["shares"][reason] or 0.0) > getattr(limits, name)
    )


def build_report(path: Path, limits: Limits = NO_LIMITS, suite: str | None = None, model: str | None = None,
                 threshold: float = DEFAULT_PASS_THRESHOLD, max_records: int = MAX_RECORDS) -> dict[str, Any]:
    census = load_seat_runs(path, suite, model, max_records)
    runs = census.seat_runs
    rollups = {key: _rollup(runs, keys, threshold) for _, key, keys in ROLLUPS}
    for cell in rollups["cells"]:
        cell["flags"] = _flags(cell, limits)
    flagged = sum(1 for cell in rollups["cells"] if cell["flags"])
    conflicts = [f"{run.where}: explicit={run.reason} inferred={run.inferred}" for run in runs if run.conflict]
    return {
        "schema": SCHEMA, "pass_threshold": threshold, "limits": dataclasses.asdict(limits),
        "reasons": list(REASONS), "files": census.files, "records": census.records,
        "invalid_records": census.invalid, "findings": list(census.findings), "seat_runs": len(runs),
        "totals": _summarize(runs, threshold), **rollups, "conflicts": len(conflicts),
        "conflict_findings": conflicts[:MAX_FINDINGS], "flagged_cells": flagged,
        "ok": not (census.invalid or conflicts or flagged),
    }


def _text(value: Any) -> str:
    if isinstance(value, list):
        return ",".join(value) or "none"
    return "none" if value is None else str(value)


def _row_text(label: str, row: Mapping[str, Any]) -> str:
    fields = [f"{key}={_text(row[key])}" for key in ROW_TEXT if key in row]
    fields.extend(f"{reason}={row['counts'][reason]}:{_text(row['pass_rate_by_reason'][reason])}" for reason in REASONS)
    if "flags" in row:
        fields.append(f"flags={_text(row['flags'])}")
    return f"{label} " + " ".join(fields)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [" ".join(f"{key}={_text(report[key])}" for key in HEAD_TEXT), _row_text("totals", report["totals"])]
    for label, key, _ in ROLLUPS:
        lines.extend(_row_text(label, row) for row in report[key])
    lines.extend(f"finding {finding}" for finding in report["findings"])
    lines.extend(f"conflict {finding}" for finding in report["conflict_findings"])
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
        limits = Limits(args.max_crash_rate, args.max_unknown_rate)
        report = build_report(args.runs, limits, args.suite, args.model, args.pass_threshold)
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_signals(rng: random.Random, reason: str) -> dict[str, Any]:
    if reason == "unknown":
        return {}
    row: dict[str, Any] = {
        "max_turns": 50, "max_wall_seconds": 1800.0, "context_limit": 200_000, "exit_code": 0,
        "turns": rng.randrange(1, 50), "wall_seconds": round(rng.uniform(10.0, 1700.0), 3),
        "context_tokens": rng.randrange(1000, 190_000),
    }
    textual = rng.random() < 0.4
    if reason == "self_yield" and textual:
        row = {"exit_code": 0}
    elif reason == "turn_cap":
        row.update({"error": "MaxTurnsExceeded: turn limit"} if textual else {"turns": 50 + rng.randrange(2)})
    elif reason == "wall_clock_cap":
        row.update({"exit_code": 1, "error": "AgentTimeoutError: wall clock spent"} if textual
                   else {"exit_code": 137, "wall_seconds": round(1800.0 + rng.uniform(0.0, 5.0), 3)})
    elif reason == "context_overflow":
        row.update({"exit_code": 1, "error": "ContextWindowExceededError: prompt is too long"} if textual
                   else {"context_tokens": 200_000 + rng.randrange(5000)})
    elif reason == "crash":
        row.update({"exit_code": rng.choice((1, -11))} if textual else {"error": "RuntimeError: tool server died"})
    return row


def _dst_rows(rng: random.Random) -> list[tuple[str, dict[str, Any]]]:
    labels = {reason: tuple(alias for alias, target in ALIASES.items() if target == reason) for reason in REASONS}
    rows: list[tuple[str, dict[str, Any]]] = []
    for suite in DST_SUITES:
        for model in DST_MODELS:
            for trial in range(DST_TRIALS):
                reward = None if rng.random() < 0.15 else rng.choice((0.0, 0.5, 1.0, 1))
                for seat in DST_SEATS:
                    reason = rng.choice(REASONS)
                    row = {"run": f"{suite}-{model}-{trial}", "suite": suite, "seat": seat, "model": model,
                           "reward": reward, **_dst_signals(rng, reason)}
                    if reward is None and rng.random() < 0.5:
                        del row["reward"]
                    if reason != "unknown" and rng.random() < 0.5:
                        label = rng.choice(labels[reason])
                        row["stop_reason"] = label.upper() if rng.random() < 0.2 else label
                    rows.append((reason, row))
    return rows


def _dst_write(path: Path, lines: Sequence[bytes], tail: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(line + b"\n" for line in lines) + tail)
    return path


def _dst_encode(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> list[bytes]:
    return [json.dumps(row, sort_keys=True).encode("utf-8") for _, row in rows]


def _dst_oracle(rows: Sequence[tuple[str, Mapping[str, Any]]], threshold: float) -> dict[tuple[str, str], Any]:
    cells: dict[tuple[str, str], Any] = {}
    for reason, row in rows:
        cell = cells.setdefault((row["suite"], row["model"]), {key: dict.fromkeys(REASONS, 0) for key in "cmp"})
        cell["c"][reason] += 1
        if row.get("reward") is not None:
            cell["m"][reason] += 1
            cell["p"][reason] += int(row["reward"] >= threshold)
    return cells


def _dst_invariants(report: Mapping[str, Any]) -> None:
    totals = report["totals"]
    for _, key, _ in ROLLUPS:
        for name in ("seat_runs", "measured", "passed", "conflicts"):
            assert sum(row[name] for row in report[key]) == totals[name], (key, name)
        for reason in REASONS:
            assert sum(row["counts"][reason] for row in report[key]) == totals["counts"][reason]
    for row in (totals, *report["cells"], *report["suites"], *report["models"]):
        assert sum(row["counts"].values()) == sum(row["sources"].values()) == row["seat_runs"]
        assert row["passed"] <= row["measured"] <= row["seat_runs"]
        for reason in REASONS:
            assert row["pass_rate_by_reason"][reason] == _rate(row["passed_by_reason"][reason],
                                                               row["measured_by_reason"][reason])
        assert abs(sum(share or 0.0 for share in row["shares"].values()) - 1.0) < 1e-4 or not row["seat_runs"]
    assert totals["seat_runs"] == report["seat_runs"] and totals["conflicts"] == report["conflicts"]


def _dst_check(report: Mapping[str, Any], rows: Sequence[tuple[str, Mapping[str, Any]]], threshold: float) -> None:
    oracle = _dst_oracle(rows, threshold)
    assert [(cell["suite"], cell["model"]) for cell in report["cells"]] == sorted(oracle)
    for cell in report["cells"]:
        want = oracle[(cell["suite"], cell["model"])]
        assert cell["counts"] == want["c"], (cell, want)
        assert cell["measured_by_reason"] == want["m"] and cell["passed_by_reason"] == want["p"]
        assert cell["seats"] == len(DST_SEATS) and cell["runs"] == DST_TRIALS and cell["flags"] == []
    _dst_invariants(report)
    assert report["seat_runs"] == report["records"] == len(rows) and report["conflicts"] == 0
    assert report["ok"] and report["invalid_records"] == report["flagged_cells"] == 0


def _dst_seed(root: Path, seed: int) -> tuple[Path, Path, dict[str, Any]]:
    rng = random.Random(seed)
    rows = _dst_rows(rng)
    directory = root / f"seed-{seed}"
    for suite in DST_SUITES:
        _dst_write(directory / f"{suite}.jsonl", _dst_encode([item for item in rows if item[1]["suite"] == suite]))
    report = build_report(directory)
    assert canon(report) == canon(build_report(directory)) and report["files"] == len(DST_SUITES)
    _dst_check(report, rows, DEFAULT_PASS_THRESHOLD)
    _dst_check(build_report(directory, threshold=0.5), rows, 0.5)
    crashy = max(cell["shares"]["crash"] for cell in report["cells"])
    assert crashy > 0
    limited = build_report(directory, Limits(max_crash_rate=crashy - 1e-6, max_unknown_rate=1.0))
    flagged = [cell for cell in limited["cells"] if cell["flags"]]
    assert flagged and all(cell["flags"] == ["crash_rate"] for cell in flagged) and not limited["ok"]
    assert build_report(directory, Limits(max_crash_rate=crashy))["ok"]
    merged = _dst_encode(rows)
    rng.shuffle(merged)
    shuffled = _dst_write(root / f"shuffled-{seed}.jsonl", merged)
    assert canon({**build_report(shuffled), "files": len(DST_SUITES)}) == canon(report)
    return directory, shuffled, report


def _dst_fault_lines(original: bytes) -> tuple[bytes, ...]:
    base = '"suite": "s", "seat": "x", "model": "m"'
    tails = ('"stop_reason": "vanished"', '"stop_reason": 3', '"reward": 2', '"reward": "1"',
             '"reward": NaN', '"reward": true', '"exit_code": true', '"exit_code": 1.5',
             '"exit_code": 9999999999', '"error": 7', '"error": "' + "e" * (MAX_ERROR_CHARS + 1) + '"',
             '"turns": -1', '"max_turns": 0', '"context_tokens": 1e13', '"wall_seconds": Infinity',
             '"run": ""')
    return (b'{"suite": "s"', b"[]", b"\xff\xfe\x00", b"[" * 60_000, b"x" * (MAX_LINE_BYTES * 2 + 7),
            b'{"suite": "s", "seat": "x"}', b'{"suite": "s", "seat": "", "model": "m"}',
            b'{"suite": "s", "seat": "x", "model": "' + b"m" * (MAX_NAME_CHARS + 1) + b'"}',
            *(f"{{{base}, {tail}}}".encode() for tail in tails), original)


def _dst_faults(root: Path, shuffled: Path, clean: Mapping[str, Any]) -> Path:
    rng = random.Random(0x5EED)
    lines = shuffled.read_bytes().splitlines()
    faults = _dst_fault_lines(lines[rng.randrange(len(lines))])
    for fault in (*faults, b"", b"   "):
        lines.insert(rng.randrange(len(lines) + 1), fault)
    path = _dst_write(root / "faults" / "runs.jsonl", lines, b'{"suite": "torn", "seat"')
    report = build_report(path)
    assert report["invalid_records"] == len(faults) + 1 and not report["ok"] and report["flagged_cells"] == 0
    assert report["records"] == report["seat_runs"] + report["invalid_records"]
    assert len(report["findings"]) == MAX_FINDINGS < len(faults)
    assert all(finding.startswith("runs.jsonl:") for finding in report["findings"])
    for key in ("seat_runs", "totals", "cells", "suites", "models"):
        assert report[key] == clean[key], key
    try:
        build_report(shuffled, max_records=5)
    except ValueError as exc:
        assert "exceeds 5 records" in str(exc)
    else:
        raise AssertionError("record bound must fail")
    return path


def _dst_literal(root: Path) -> None:
    rows = [("context_overflow", {"seat": "a", "stop_reason": " Error ", "error": "ContextWindowExceededError", "reward": 1}),
            ("self_yield", {"seat": "b", "stop_reason": "end_turn", "turns": 50, "max_turns": 50, "reward": 0}),
            ("self_yield", {"seat": "c", "exit_code": 0, "reward": 1.0}),
            ("wall_clock_cap", {"seat": "d", "exit_code": 137, "wall_seconds": 1800, "max_wall_seconds": 1800, "reward": 0.5}),
            ("unknown", {"seat": "e", "reward": None}), ("crash", {"seat": "f", "exit_code": -9})]
    rows = [(reason, {"suite": "lit", "model": "m", **row}) for reason, row in rows]
    path = _dst_write(root / "literal" / "trial-1.jsonl", _dst_encode(rows))
    report = build_report(path)
    totals = report["totals"]
    assert totals["counts"] == {"self_yield": 2, "turn_cap": 0, "wall_clock_cap": 1, "context_overflow": 1,
                                "crash": 1, "unknown": 1}
    assert totals["sources"] == {"explicit": 1, "refined": 1, "inferred": 4} and totals["runs"] == 1
    assert totals["measured"] == 4 and totals["passed"] == 2 and totals["pass_rate"] == 0.5
    assert totals["pass_rate_by_reason"]["self_yield"] == 0.5 and totals["pass_rate_by_reason"]["crash"] is None
    assert report["conflict_findings"] == ["trial-1.jsonl:2: explicit=self_yield inferred=turn_cap"]
    assert report["conflicts"] == 1 and not report["ok"] and report["invalid_records"] == 0
    assert build_report(path, threshold=0.5)["totals"]["pass_rate_by_reason"]["wall_clock_cap"] == 1.0
    text = format_text(report).splitlines()
    assert text[0] == "schema=1 files=1 records=6 invalid_records=0 seat_runs=6 conflicts=1 flagged_cells=0 ok=False"
    assert text[1].startswith("totals seat_runs=6 runs=1 seats=6 measured=4 passed=2 pass_rate=0.5 conflicts=1 self_yield=2:0.5")
    assert text[2].endswith("crash=1:none unknown=1:none flags=none") and text[2].startswith("cell suite=lit model=m")
    assert text[-1] == "conflict trial-1.jsonl:2: explicit=self_yield inferred=turn_cap" and len(text) == 6
    flagged = build_report(path, Limits(max_crash_rate=0.0, max_unknown_rate=0.0))
    assert flagged["cells"][0]["flags"] == ["crash_rate", "unknown_rate"] and flagged["flagged_cells"] == 1
    assert infer_reason({}, None, "") == "unknown" and infer_reason({}, 0, "") == "self_yield"
    assert infer_reason({"turns": 9.0, "max_turns": 9.0, "context_tokens": 5.0, "context_limit": 5.0}, 1, "") == "context_overflow"
    assert infer_reason({"turns": 8.0, "max_turns": 9.0}, 0, "boom") == "crash"


def _dst_usage(root: Path, directory: Path) -> None:
    empty = root / "empty"
    empty.mkdir(exist_ok=True)
    blank = _dst_write(root / "blank.jsonl", (b"", b"  "))
    runs = ("--runs", str(directory))
    blocked = str(blank / "nested" / "report.json")
    bad = ((), ("--runs", str(root / "missing")), ("--runs", str(empty)), ("--runs", str(blank)),
           (*runs, "--max-crash-rate", "-0.1"), (*runs, "--max-unknown-rate", "1.5"),
           (*runs, "--pass-threshold", "0"), (*runs, "--pass-threshold", "nan"),
           (*runs, "--suite", "nobody"), (*runs, "--model", "nobody"), (*runs, "--out", blocked))
    for argv in bad:
        code, output, errors = retry_storm._capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = retry_storm._capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--max-crash-rate", "--pass-threshold", "--json", "--strict", "--out"))


def _dst_cli(root: Path, directory: Path, faulty: Path, clean: Mapping[str, Any]) -> None:
    capture = retry_storm._capture
    runs = ("--runs", str(directory))
    code, output, errors = capture(lambda: main((*runs, "--json", "--strict")))
    assert code == 0 and errors == "" and output == canon(clean) + "\n"
    code, output, errors = capture(lambda: main((*runs, "--json", "--strict", "--max-unknown-rate", "0")))
    assert code == 1 and errors == "" and json.loads(output)["flagged_cells"] == len(clean["cells"])
    code, output, errors = capture(lambda: main((*runs, "--max-crash-rate", "0", "--max-unknown-rate", "0")))
    assert code == 0 and errors == "" and "flags=crash_rate,unknown_rate" in output
    code, output, errors = capture(lambda: main(("--runs", str(faulty), "--strict")))
    assert code == 1 and errors == "" and "finding runs.jsonl:" in output
    code, output, errors = capture(lambda: main(("--runs", str(faulty))))
    assert code == 0 and errors == "" and "ok=False" in output
    suite, model = DST_SUITES[0], DST_MODELS[0]
    code, output, errors = capture(lambda: main((*runs, "--strict", "--suite", suite)))
    assert code == 0 and f"cell suite={suite} " in output and f"suite={DST_SUITES[1]}" not in output
    code, output, errors = capture(lambda: main((*runs, "--json", "--suite", suite, "--model", model)))
    filtered = json.loads(output)
    assert code == 0 and [(cell["suite"], cell["model"]) for cell in filtered["cells"]] == [(suite, model)]
    assert filtered["cells"][0] == next(cell for cell in clean["cells"] if (cell["suite"], cell["model"]) == (suite, model))
    target = root / "nested" / "stop-reasons.json"
    code, output, errors = capture(lambda: main((*runs, "--json", "--out", str(target))))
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
    args = build_parser().parse_args(("--runs", str(directory)))
    assert Limits(args.max_crash_rate, args.max_unknown_rate) == NO_LIMITS
    assert args.pass_threshold == DEFAULT_PASS_THRESHOLD and args.suite is None and args.model is None
    assert args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

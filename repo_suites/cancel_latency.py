from __future__ import annotations

import argparse
import dataclasses
import json
import random
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import retry_storm, retry_telemetry
from .rt_common import canon

SCHEMA = 1
MAX_RECORDS = retry_storm.MAX_RECORDS
MAX_SAMPLES = MAX_RECORDS
MAX_FINDINGS = retry_storm.MAX_FINDINGS
MAX_NAME_CHARS = retry_storm.MAX_NAME_CHARS
MAX_TS = 1_000_000_000.0
MAX_MS = 86_400_000.0
MAX_TOKENS = 1_000_000_000
MICROS = 1_000_000
SIGNAL_KINDS = ("cancel", "timeout", "budget_stop")
AFTER_FIELD = {"file_write": "writes_after", "token_spend": "tokens_after", "message_send": "messages_after"}
ACTION_KINDS = (*AFTER_FIELD, "tool_call")
KINDS = (*SIGNAL_KINDS, *ACTION_KINDS)
AFTER_KEYS = ("actions_after", *AFTER_FIELD.values())
AFTER_FLAGS = tuple((key, key + "_stop") for key in AFTER_FIELD.values())
SLOW_FLAG = "slow_stop"
PERCENTILES = (("p50", 0.5), ("p90", 0.9), ("p95", 0.95), ("p99", 0.99))
LATENCY_KEYS = (*(f"latency_ms_{label}" for label, _ in PERCENTILES), "latency_ms_max")
HEAD_TEXT = ("schema", "grace_ms", "max_latency_ms", "files", "records", "invalid_records", "events", "runs_seen",
             "stopped_runs", "flagged_runs", "ok")
ROW_TEXT = ("run", "seat", "model", "kind", "seats", "models", "runs", "signals", "cancels", "timeouts", "budget_stops",
            "stopped_seats", "samples", *LATENCY_KEYS, "latency_ms", "first_signal_ts", "last_action_ts", *AFTER_KEYS,
            "offenders", "flags")
ROLLUPS = (("cell", "cells"), ("seat", "seats"), ("model", "models"), ("kind", "kinds"), ("run", "runs"))
DST_SEATS = ("planner", "coder", "reviewer")
DST_MODELS = ("alpha/large", "beta/small")
DST_RUNS = 6
DST_SEEDS = 4
ActorKey = tuple[str, str]


@dataclasses.dataclass(frozen=True)
class Options:
    grace_ms: float = 0.0
    max_latency_ms: float | None = None
    seat: str | None = None
    model: str | None = None

    def __post_init__(self) -> None:
        assert 0 <= self.grace_ms <= MAX_MS
        assert self.max_latency_ms is None or 0 <= self.max_latency_ms <= MAX_MS


@dataclasses.dataclass(frozen=True)
class Event:
    run: str
    kind: str
    at: int
    actor: ActorKey | None
    amount: int


@dataclasses.dataclass(frozen=True)
class Telemetry:
    files: int
    records: int
    findings: tuple[str, ...]
    events: tuple[Event, ...]


@dataclasses.dataclass(frozen=True)
class Sample:
    run: str
    kind: str
    seat: str
    model: str
    micros: int


@dataclasses.dataclass
class Actor:
    run: str
    seat: str
    model: str
    last_at: int | None = None
    stop_at: int | None = None
    after: dict[str, int] = dataclasses.field(default_factory=lambda: dict.fromkeys(AFTER_KEYS, 0))


DEFAULTS = Options()


def build_parser() -> argparse.ArgumentParser:
    span = retry_storm._bounded(0, MAX_MS)
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cancel_latency",
        description="Measure the simulated-clock delay from each cancel, timeout or budget-stop signal to the last "
                    "recorded action of the run, and flag each run that keeps working after its stop signal.",
    )
    parser.add_argument("--events", type=Path, required=True, help="run event .jsonl file or directory")
    parser.add_argument("--seat", help="measure only this seat")
    parser.add_argument("--model", help="measure only seats driven by this model")
    parser.add_argument("--grace-ms", type=span, default=DEFAULTS.grace_ms,
                        help="do not count work recorded at most this long after the stop signal")
    parser.add_argument("--max-latency-ms", type=span, help="flag a run whose stop latency is above this")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any flagged run or invalid record")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _parse(raw: bytes | None, run: str) -> Event | str:
    if raw is None:
        return f"line exceeds {retry_storm.MAX_LINE_BYTES} bytes"
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return "invalid JSON"
    if not isinstance(row, dict):
        return "record is not an object"
    missing = [key for key in ("ts", "kind") if key not in row]
    if missing:
        return "missing " + ",".join(missing)
    ts = retry_storm._number(row["ts"])
    if ts is None or not 0 <= ts <= MAX_TS:
        return f"ts must be a finite number in [0, {MAX_TS:g}]"
    kind = row["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        return "kind must be one of " + ",".join(KINDS)
    names: dict[str, Any] = {"run": row.get("run", run)}
    seat, model = row.get("seat"), row.get("model")
    scoped = kind in ACTION_KINDS or seat is not None or model is not None
    if scoped:
        names.update(seat=seat, model=model)
    bad = [key for key, value in names.items() if not retry_telemetry._is_name(value)]
    if bad:
        return f"{','.join(bad)} must be nonempty strings of at most {MAX_NAME_CHARS} characters"
    amount = int(kind in AFTER_FIELD)
    if kind == "token_spend":
        amount = row.get("tokens")
        if type(amount) is not int or not 0 < amount <= MAX_TOKENS:
            return f"tokens must be an integer in [1, {MAX_TOKENS}]"
    return Event(names["run"], kind, round(ts * MICROS), (names["seat"], names["model"]) if scoped else None, amount)


def load_events(path: Path, max_records: int = MAX_RECORDS) -> Telemetry:
    assert isinstance(path, Path) and 0 < max_records <= MAX_RECORDS
    files = retry_storm._event_files(path)
    events: list[Event] = []
    findings: list[str] = []
    records = 0
    for file in files:
        for number, raw in retry_storm._lines(file, max_records):
            if raw is not None and not raw.strip():
                continue
            records += 1
            if records > max_records:
                raise ValueError(f"telemetry exceeds {max_records} records")
            parsed = _parse(raw, file.stem)
            if isinstance(parsed, Event):
                events.append(parsed)
            elif len(findings) < MAX_FINDINGS:
                findings.append(f"{file.name}:{number}: {parsed}")
    if records == 0:
        raise ValueError(f"no telemetry records in {path}")
    assert len(findings) <= records - len(events)
    return Telemetry(len(files), records, tuple(findings), tuple(events))


def _ms(micros: float | None) -> float | None:
    return None if micros is None else round(micros / 1000, 3)


def _latency(micros: Sequence[int]) -> dict[str, Any]:
    ordered = sorted(micros)
    assert not ordered or ordered[0] >= 0
    stats: dict[str, Any] = {"samples": len(ordered)}
    for label, fraction in PERCENTILES:
        stats[f"latency_ms_{label}"] = _ms(retry_telemetry._percentile(ordered, fraction)) if ordered else None
    stats["latency_ms_max"] = _ms(ordered[-1]) if ordered else None
    return stats


def _after(actors: Sequence[Actor]) -> dict[str, int]:
    return {key: sum(actor.after[key] for actor in actors) for key in AFTER_KEYS}


def _run_actors(run: str, events: Sequence[Event], options: Options) -> dict[ActorKey, Actor]:
    actors: dict[ActorKey, Actor] = {}
    for event in events:
        key = event.actor
        if key is None or options.seat not in (None, key[0]) or options.model not in (None, key[1]):
            continue
        actor = actors.setdefault(key, Actor(run, key[0], key[1]))
        if event.kind in ACTION_KINDS and (actor.last_at is None or event.at > actor.last_at):
            actor.last_at = event.at
    return actors


def _run_samples(signals: Sequence[Event], actors: Mapping[ActorKey, Actor], budget: int) -> list[Sample]:
    samples: list[Sample] = []
    for signal in signals:
        scope = list(actors.values()) if signal.actor is None else [actors[signal.actor]]
        if len(samples) + len(scope) > budget:
            raise ValueError(f"run {signal.run} exceeds the latency sample limit")
        for actor in scope:
            actor.stop_at = signal.at if actor.stop_at is None else min(actor.stop_at, signal.at)
            late = 0 if actor.last_at is None else max(0, actor.last_at - signal.at)
            samples.append(Sample(actor.run, signal.kind, actor.seat, actor.model, late))
    return samples


def _mark_after(events: Sequence[Event], actors: Mapping[ActorKey, Actor], grace: int) -> None:
    for event in events:
        if event.actor is None or event.kind not in ACTION_KINDS:
            continue
        actor = actors.get(event.actor)
        if actor is None or actor.stop_at is None or event.at <= actor.stop_at + grace:
            continue
        actor.after["actions_after"] += 1
        field = AFTER_FIELD.get(event.kind)
        if field is not None:
            actor.after[field] += event.amount


def _run_row(run: str, signals: Sequence[Event], stopped: Sequence[Actor], samples: Sequence[Sample], limit: int | None) -> dict[str, Any]:
    assert signals and len(samples) >= len(stopped)
    after = _after(stopped)
    latency = max((sample.micros for sample in samples), default=None)
    flags = [flag for key, flag in AFTER_FLAGS if after[key] > 0]
    if limit is not None and latency is not None and latency > limit:
        flags.append(SLOW_FLAG)
    last = max((actor.last_at for actor in stopped if actor.last_at is not None), default=None)
    return {
        "run": run, "signals": len(signals),
        **{kind + "s": sum(1 for signal in signals if signal.kind == kind) for kind in SIGNAL_KINDS},
        "stopped_seats": len({actor.seat for actor in stopped}), "latency_ms": _ms(latency),
        "first_signal_ts": round(min(signal.at for signal in signals) / MICROS, 6),
        "last_action_ts": None if last is None else round(last / MICROS, 6), **after,
        "offenders": sorted({actor.seat for actor in stopped if any(actor.after[key] for key, _ in AFTER_FLAGS)}),
        "flags": sorted(flags),
    }


def _rollup(samples: Sequence[Sample], stopped: Sequence[Actor], keys: tuple[str, ...], counted: str | None) -> list[dict[str, Any]]:
    groups: dict[tuple[str, ...], tuple[list[int], list[Actor]]] = {}
    for sample in samples:
        groups.setdefault(tuple(getattr(sample, key) for key in keys), ([], []))[0].append(sample.micros)
    for actor in stopped:
        groups[tuple(getattr(actor, key) for key in keys)][1].append(actor)
    rows: list[dict[str, Any]] = []
    for names, (micros, members) in sorted(groups.items()):
        row = {**dict(zip(keys, names, strict=True)), "runs": len({member.run for member in members}), **_latency(micros), **_after(members)}
        if counted is not None:
            row[counted + "s"] = len({getattr(member, counted) for member in members})
        rows.append(row)
    assert sum(row["samples"] for row in rows) == len(samples)
    return rows


def _kind_rows(signals: Sequence[Event], samples: Sequence[Sample]) -> list[dict[str, Any]]:
    runs = {kind: [signal.run for signal in signals if signal.kind == kind] for kind in SIGNAL_KINDS}
    return [{"kind": kind, "signals": len(runs[kind]), "runs": len(set(runs[kind])),
             **_latency([sample.micros for sample in samples if sample.kind == kind])} for kind in SIGNAL_KINDS if runs[kind]]


def build_report(path: Path, options: Options = DEFAULTS, max_records: int = MAX_RECORDS, max_samples: int = MAX_SAMPLES) -> dict[str, Any]:
    assert 0 < max_samples <= MAX_SAMPLES
    telemetry = load_events(path, max_records)
    by_run: dict[str, list[Event]] = {}
    for event in telemetry.events:
        by_run.setdefault(event.run, []).append(event)
    filtered = options.seat is not None or options.model is not None
    limit = None if options.max_latency_ms is None else round(options.max_latency_ms * 1000)
    rows: list[dict[str, Any]] = []
    signals: list[Event] = []
    stopped: list[Actor] = []
    samples: list[Sample] = []
    matched = 0
    for run in sorted(by_run):
        actors = _run_actors(run, by_run[run], options)
        matched += len(actors)
        scoped = [event for event in by_run[run] if event.kind in SIGNAL_KINDS and (event.actor is None or event.actor in actors)]
        if not scoped or (filtered and not actors):
            continue
        own = _run_samples(scoped, actors, max_samples - len(samples))
        _mark_after(by_run[run], actors, round(options.grace_ms * 1000))
        halted = [actors[key] for key in sorted(actors) if actors[key].stop_at is not None]
        rows.append(_run_row(run, scoped, halted, own, limit))
        signals.extend(scoped)
        stopped.extend(halted)
        samples.extend(own)
    if filtered and not matched:
        raise ValueError("no seats match the --seat and --model filters")
    invalid, flagged = telemetry.records - len(telemetry.events), sum(1 for row in rows if row["flags"])
    totals = {"signals": len(signals), **_latency([sample.micros for sample in samples]), **_after(stopped)}
    assert all(totals[key] == sum(row[key] for row in rows) for key in ("signals", *AFTER_KEYS))
    return {
        "schema": SCHEMA, "grace_ms": options.grace_ms, "max_latency_ms": options.max_latency_ms,
        "files": telemetry.files, "records": telemetry.records, "invalid_records": invalid,
        "findings": list(telemetry.findings), "events": len(telemetry.events), "runs_seen": len(by_run),
        "stopped_runs": len(rows), "flagged_runs": flagged, "totals": totals,
        "cells": _rollup(samples, stopped, ("seat", "model"), None), "seats": _rollup(samples, stopped, ("seat",), "model"),
        "models": _rollup(samples, stopped, ("model",), "seat"), "kinds": _kind_rows(signals, samples),
        "runs": rows, "ok": not (invalid or flagged),
    }


def format_text(report: Mapping[str, Any]) -> str:
    pairs = retry_telemetry._pairs
    lines = [pairs(report, HEAD_TEXT), f"totals {pairs(report['totals'], ROW_TEXT)}"]
    for label, key in ROLLUPS:
        lines.extend(f"{label} {pairs(row, ROW_TEXT)}" for row in report[key])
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
        options = Options(args.grace_ms, args.max_latency_ms, args.seat, args.model)
        return _emit(args, build_report(args.events, options))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_row(ts: float, kind: str, actor: str = "", **extra: Any) -> dict[str, Any]:
    seat, _, model = actor.partition("/")
    return {"ts": ts, "kind": kind, **({"seat": seat, "model": model} if actor else {}), **extra}


def _dst_file(path: Path, rows: Sequence[Mapping[str, Any]]) -> Path:
    return retry_telemetry._dst_write(path, retry_telemetry._dst_encode(rows))


def _dst_run(rng: random.Random, run: str) -> list[dict[str, Any]]:
    roster = {seat: rng.choice(DST_MODELS) for seat in DST_SEATS}
    rows: list[dict[str, Any]] = []
    for seat, model in roster.items():
        for _ in range(rng.randrange(3, 10)):
            kind = rng.choice(ACTION_KINDS)
            extra = {"tokens": rng.randrange(1, 500)} if kind == "token_spend" else {}
            rows.append(_dst_row(rng.randrange(60_000) / 1000, kind, f"{seat}/{model}", run=run, **extra))
    for _ in range(rng.choice((0, 1, 1, 2, 3))):
        seat = rng.choice(DST_SEATS)
        actor = f"{seat}/{roster[seat]}" if rng.random() < 0.6 else ""
        rows.append(_dst_row(rng.randrange(20_000, 70_000) / 1000, rng.choice(SIGNAL_KINDS), actor, run=run))
    return rows


def _dst_oracle(rows: Sequence[Mapping[str, Any]]) -> dict[str, tuple[list[Any], list[tuple[ActorKey, int]]]]:
    oracle: dict[str, tuple[list[Any], list[tuple[ActorKey, int]]]] = {}
    for run in sorted({row["run"] for row in rows}):
        own = [{**row, "ms": round(row["ts"] * 1000)} for row in rows if row["run"] == run]
        signals = [row for row in own if row["kind"] in SIGNAL_KINDS]
        actions = [row for row in own if row["kind"] in ACTION_KINDS]
        samples: list[tuple[ActorKey, int]] = []
        for signal in signals:
            for actor in sorted({(row["seat"], row["model"]) for row in actions}):
                if signal.get("seat") in (None, actor[0]):
                    last = max(row["ms"] for row in actions if row["seat"] == actor[0])
                    samples.append((actor, max(0, last - signal["ms"])))
        late = [row for row in actions if any(signal.get("seat") in (None, row["seat"]) and signal["ms"] < row["ms"] for signal in signals)]
        if signals:
            oracle[run] = (late, samples)
    return oracle


def _dst_check(report: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> None:
    oracle = _dst_oracle(rows)
    assert [row["run"] for row in report["runs"]] == sorted(oracle)
    cells: dict[ActorKey, list[int]] = {}
    for row in report["runs"]:
        late, samples = oracle[row["run"]]
        counts = {"actions_after": len(late), "tokens_after": sum(item.get("tokens", 0) for item in late)}
        counts.update({AFTER_FIELD[kind]: sum(1 for item in late if item["kind"] == kind) for kind in ("file_write", "message_send")})
        assert {key: counts[key] for key in AFTER_KEYS} == {key: row[key] for key in AFTER_KEYS}, row
        assert row["flags"] == sorted(flag for key, flag in AFTER_FLAGS if counts[key]), row
        assert row["offenders"] == sorted({item["seat"] for item in late if item["kind"] in AFTER_FIELD})
        assert row["latency_ms"] == max(latency for _, latency in samples)
        for actor, latency in samples:
            cells.setdefault(actor, []).append(latency)
    assert [(cell["seat"], cell["model"]) for cell in report["cells"]] == sorted(cells)
    for cell in report["cells"]:
        values = cells[(cell["seat"], cell["model"])]
        assert cell["samples"] == len(values) and cell["latency_ms_max"] == max(values)
        for label, fraction in PERCENTILES:
            point = cell[f"latency_ms_{label}"]
            assert point in values and sum(1 for value in values if value <= point) >= fraction * len(values)
            assert sum(1 for value in values if value < point) < fraction * len(values)
    totals = report["totals"]
    for key in ("cells", "seats", "models", "runs"):
        assert all(sum(row[name] for row in report[key]) == totals[name] for name in AFTER_KEYS), key
    for key in ("cells", "seats", "models", "kinds"):
        assert sum(row["samples"] for row in report[key]) == totals["samples"], key
    signals = sum(1 for row in rows if row["kind"] in SIGNAL_KINDS)
    assert sum(row["signals"] for row in report["kinds"]) == totals["signals"] == signals
    assert report["runs_seen"] == DST_RUNS and report["events"] == report["records"] == len(rows)
    assert report["stopped_runs"] == len(oracle) > 0 and report["invalid_records"] == 0
    assert report["flagged_runs"] == sum(1 for row in report["runs"] if row["flags"])
    assert report["ok"] == (report["flagged_runs"] == 0)


def _dst_seed(root: Path, seed: int) -> tuple[Path, dict[str, Any]]:
    rng = random.Random(seed)
    rows = [row for index in range(DST_RUNS) for row in _dst_run(rng, f"run-{index}")]
    for part in range(2):
        _dst_file(root / f"seed-{seed}" / f"part-{part}.jsonl", rows[part::2])
    report = build_report(root / f"seed-{seed}")
    _dst_check(report, rows)
    rng.shuffle(rows)
    shuffled = _dst_file(root / f"shuffled-{seed}.jsonl", rows)
    assert canon({**build_report(shuffled), "files": 2}) == canon(report)
    peak = max(row["latency_ms"] for row in report["runs"])
    relaxed = build_report(shuffled, Options(grace_ms=peak, max_latency_ms=peak))
    assert relaxed["ok"] and relaxed["kinds"] == report["kinds"] and not any(relaxed["totals"][key] for key in AFTER_KEYS)
    tight = build_report(shuffled, Options(grace_ms=peak, max_latency_ms=peak - 1))
    slow = [[SLOW_FLAG] if row["latency_ms"] == peak else [] for row in report["runs"]]
    assert peak >= 1 and [row["flags"] for row in tight["runs"]] == slow and not tight["ok"]
    return shuffled, report


def _dst_fault_lines() -> tuple[bytes, ...]:
    spend = '"ts": 1, "kind": "token_spend", "seat": "x", "model": "m"'
    bodies = ('"kind": "cancel"', '"ts": 1', '"ts": NaN, "kind": "cancel"', '"ts": 1e999, "kind": "cancel"',
              '"ts": true, "kind": "cancel"', '"ts": -1, "kind": "cancel"', '"ts": 2e9, "kind": "cancel"',
              '"ts": 1, "kind": "pause"', '"ts": 1, "kind": ["cancel"]', '"ts": 1, "kind": "cancel", "run": ""',
              '"ts": 1, "kind": "cancel", "run": 7', '"ts": 1, "kind": "file_write"',
              '"ts": 1, "kind": "file_write", "seat": "x"', '"ts": 1, "kind": "timeout", "seat": "x"',
              '"ts": 1, "kind": "budget_stop", "model": "m"', '"ts": 1, "kind": "tool_call", "seat": "", "model": "m"',
              f'"ts": 1, "kind": "tool_call", "seat": "x", "model": "{"m" * (MAX_NAME_CHARS + 1)}"',
              spend, *(f'{spend}, "tokens": {value}' for value in ("0", "1.5", "true", '"5"', "2000000000")))
    return (b'{"ts": 1', b"[]", b"\xff\xfe\x00", b"[" * 60_000, b"x" * (retry_storm.MAX_LINE_BYTES * 2 + 7),
            *(f"{{{body}}}".encode() for body in bodies))


def _dst_faults(root: Path, shuffled: Path, clean: Mapping[str, Any]) -> Path:
    rng = random.Random(0x5EED)
    lines = shuffled.read_bytes().splitlines()
    faults = _dst_fault_lines()
    for fault in (*faults, b"", b"   "):
        lines.insert(rng.randrange(len(lines) + 1), fault)
    path = retry_telemetry._dst_write(root / "faults" / "events.jsonl", lines, b'{"ts": 3, "kind": "can')
    report = build_report(path)
    assert report["invalid_records"] == len(faults) + 1 and not report["ok"]
    assert report["records"] == report["events"] + report["invalid_records"]
    assert len(report["findings"]) == MAX_FINDINGS < len(faults)
    assert all(finding.startswith("events.jsonl:") for finding in report["findings"])
    for key in ("events", "runs_seen", "flagged_runs", "totals", "cells", "seats", "models", "kinds", "runs"):
        assert report[key] == clean[key], key
    assert "finding events.jsonl:" in format_text(report)
    bounds = ((lambda: build_report(shuffled, max_records=5), "exceeds 5 records"), (lambda: build_report(shuffled, max_samples=1), "sample limit"))
    for bounded, message in bounds:
        try:
            bounded()
        except ValueError as exc:
            assert message in str(exc)
        else:
            raise AssertionError(f"{message} bound must fail")
    return path


def _dst_literal(root: Path) -> tuple[Path, list[dict[str, Any]]]:
    first = [_dst_row(1.0, "tool_call", "a/m1"), _dst_row(2.0, "file_write", "a/m1"),
             _dst_row(1.5, "message_send", "b/m2"), _dst_row(3.0, "cancel"), _dst_row(3.5, "file_write", "a/m1"),
             _dst_row(4.0, "token_spend", "a/m1", tokens=50), _dst_row(3.2, "tool_call", "b/m2")]
    rest = [_dst_row(5.0, "timeout", "a/m1", run="r2"), _dst_row(5.0, "file_write", "a/m1", run="r2"),
            _dst_row(9.0, "message_send", "b/m2", run="r2"), _dst_row(6.0, "timeout", "ghost/m1", run="r2"),
            _dst_row(1.0, "tool_call", "c/m2", run="r3"), _dst_row(2.0, "budget_stop", "c/m2", run="r3"),
            _dst_row(2.1, "cancel", run="r3", seat=None), _dst_row(2.25, "message_send", "c/m2", run="r3"),
            _dst_row(1.0, "file_write", "d/m1", run="r4")]
    directory = _dst_file(root / "literal" / "r1.jsonl", first).parent
    report = build_report(_dst_file(directory / "rest.jsonl", rest).parent)
    quiet = {**dict.fromkeys((*AFTER_KEYS, "cancels", "timeouts", "budget_stops"), 0), "offenders": [], "flags": []}
    assert report["runs"] == [
        {**quiet, "run": "r1", "signals": 1, "cancels": 1, "stopped_seats": 2, "latency_ms": 1000.0, "first_signal_ts": 3.0,
         "last_action_ts": 4.0, "actions_after": 3, "writes_after": 1, "tokens_after": 50, "offenders": ["a"],
         "flags": ["tokens_after_stop", "writes_after_stop"]},
        {**quiet, "run": "r2", "signals": 2, "timeouts": 2, "stopped_seats": 2, "latency_ms": 0.0, "first_signal_ts": 5.0, "last_action_ts": 5.0},
        {**quiet, "run": "r3", "signals": 2, "cancels": 1, "budget_stops": 1, "stopped_seats": 1, "latency_ms": 250.0, "first_signal_ts": 2.0,
         "last_action_ts": 2.25, "actions_after": 1, "messages_after": 1, "offenders": ["c"], "flags": ["messages_after_stop"]},
    ], report["runs"]
    high = dict.fromkeys(LATENCY_KEYS[1:], 1000.0)
    assert report["cells"][0] == {"seat": "a", "model": "m1", "runs": 2, "samples": 2, "latency_ms_p50": 0.0, **high,
                                  "actions_after": 2, "writes_after": 1, "tokens_after": 50, "messages_after": 0}
    assert [(cell["seat"], cell["samples"], cell["latency_ms_max"]) for cell in report["cells"][1:]] == [("b", 1, 200.0), ("c", 2, 250.0), ("ghost", 1, 0.0)]
    assert [(row["model"], row["seats"], row["samples"], row["runs"]) for row in report["models"]] == [("m1", 2, 3, 2), ("m2", 2, 3, 2)]
    assert [(row["kind"], row["signals"], row["runs"], row["samples"], row["latency_ms_max"]) for row in report["kinds"]] == [
        ("cancel", 2, 2, 3, 1000.0), ("timeout", 2, 1, 2, 0.0), ("budget_stop", 1, 1, 1, 250.0)]
    assert report["totals"] == {"signals": 5, "samples": 6, "latency_ms_p50": 150.0, **high, "actions_after": 4,
                                "writes_after": 1, "tokens_after": 50, "messages_after": 1}
    assert (report["files"], report["records"], report["runs_seen"], report["stopped_runs"]) == (2, 16, 4, 3)
    text = format_text(report).splitlines()
    assert text[0] == ("schema=1 grace_ms=0.0 max_latency_ms=none files=2 records=16 invalid_records=0 events=16 "
                       "runs_seen=4 stopped_runs=3 flagged_runs=2 ok=False") and len(text) == 18
    assert text[-1] == ("run run=r3 signals=2 cancels=1 timeouts=0 budget_stops=1 stopped_seats=1 latency_ms=250.0 "
                        "first_signal_ts=2.0 last_action_ts=2.25 actions_after=1 writes_after=0 tokens_after=0 "
                        "messages_after=1 offenders=c flags=messages_after_stop")
    return directory, first


def _dst_signal_faults(root: Path, directory: Path, first: Sequence[Mapping[str, Any]]) -> None:
    flagged = [row["run"] for row in build_report(directory, Options(grace_ms=250.0))["runs"] if row["flags"]]
    assert flagged == ["r1"] and build_report(directory, Options(grace_ms=249.999))["flagged_runs"] == 2
    slow = {row["run"]: row["flags"] for row in build_report(directory, Options(max_latency_ms=249.0))["runs"]}
    assert slow["r1"][0] == slow["r3"][-1] == SLOW_FLAG and slow["r2"] == []
    assert SLOW_FLAG not in build_report(directory, Options(max_latency_ms=250.0))["runs"][2]["flags"]
    seat = build_report(directory, Options(seat="b"))
    assert [(row["run"], row["stopped_seats"], row["latency_ms"], row["actions_after"], row["flags"])
            for row in seat["runs"]] == [("r1", 1, 200.0, 1, [])] and seat["ok"] and seat["runs_seen"] == 4
    model = build_report(directory, Options(model="m1"))
    assert [row["run"] for row in model["runs"]] == ["r1", "r2"] and [cell["seat"] for cell in model["cells"]] == ["a", "ghost"]
    base = build_report(_dst_file(root / "signal" / "base" / "r1.jsonl", first))
    twice = build_report(_dst_file(root / "signal" / "twice" / "r1.jsonl", [*first, first[3]]))
    assert twice["totals"]["samples"] == 2 * base["totals"]["samples"] == 4 and twice["runs"][0]["signals"] == 2
    assert all(twice["runs"][0][key] == base["runs"][0][key] for key in (*AFTER_KEYS, "flags", "latency_ms", "offenders"))
    lost = build_report(_dst_file(root / "signal" / "lost" / "r1.jsonl", [*first[:3], *first[4:]]))
    assert lost["ok"] and lost["runs"] == lost["cells"] == lost["kinds"] == [] and lost["runs_seen"] == 1
    assert lost["totals"] == {"signals": 0, "samples": 0, **dict.fromkeys(LATENCY_KEYS), **dict.fromkeys(AFTER_KEYS, 0)}
    late = [*first[:3], _dst_row(10.0, "cancel"), *first[4:]]
    delayed = build_report(_dst_file(root / "signal" / "delayed" / "r1.jsonl", late))
    assert delayed["ok"] and delayed["totals"]["latency_ms_max"] == 0.0 and delayed["runs"][0]["flags"] == []
    idle = build_report(_dst_file(root / "signal" / "idle.jsonl", [_dst_row(1.0, "cancel")]))["runs"][0]
    assert idle["run"] == "idle" and idle["latency_ms"] is None and idle["last_action_ts"] is None and idle["stopped_seats"] == 0


def _dst_cli(root: Path, directory: Path, faulty: Path) -> None:
    capture = retry_storm._capture
    blank = retry_telemetry._dst_write(root / "blank.jsonl", (b"", b"  "))
    (root / "empty").mkdir(exist_ok=True)
    events = ("--events", str(directory))
    bad = ((), ("--events", str(root / "missing")), ("--events", str(root / "empty")), ("--events", str(blank)),
           (*events, "--grace-ms", "-1"), (*events, "--grace-ms", "inf"), (*events, "--max-latency-ms", "nan"),
           (*events, "--seat", "nobody"), (*events, "--model", "nobody"), (*events, "--out", str(blank / "nested" / "report.json")))
    for argv in bad:
        code, output, errors = capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and all(flag in output for flag in ("--grace-ms", "--max-latency-ms", "--json", "--strict", "--out"))
    clean = build_report(directory)
    code, output, errors = capture(lambda: main((*events, "--json", "--strict")))
    assert code == 1 and errors == "" and output == canon(clean) + "\n"
    code, output, errors = capture(lambda: main((*events, "--json")))
    assert code == 0 and errors == "" and json.loads(output) == clean
    code, output, errors = capture(lambda: main((*events, "--strict", "--seat", "b")))
    assert code == 0 and errors == "" and "cell seat=b model=m2 " in output and "seat=a" not in output
    code, output, errors = capture(lambda: main((*events, "--strict", "--seat", "b", "--max-latency-ms", "199")))
    assert code == 1 and errors == "" and f"flags={SLOW_FLAG}" in output
    code, output, errors = capture(lambda: main((*events, "--strict", "--model", "m2", "--grace-ms", "250")))
    assert code == 0 and errors == "" and "flagged_runs=0 ok=True" in output
    code, output, errors = capture(lambda: main(("--events", str(faulty), "--strict")))
    assert code == 1 and errors == "" and "finding events.jsonl:" in output
    target = root / "nested" / "latency.json"
    code, output, errors = capture(lambda: main((*events, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(clean) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    seeds = [_dst_seed(root, seed) for seed in range(DST_SEEDS)]
    assert len({canon(report) for _, report in seeds}) == DST_SEEDS
    flags = {flag for _, report in seeds for row in report["runs"] for flag in row["flags"]}
    assert flags == {flag for _, flag in AFTER_FLAGS}
    assert any(not row["flags"] for _, report in seeds for row in report["runs"])
    faulty = _dst_faults(root, *seeds[0])
    directory, first = _dst_literal(root)
    _dst_signal_faults(root, directory, first)
    _dst_cli(root, directory, faulty)
    args = build_parser().parse_args(("--events", str(directory)))
    assert Options(args.grace_ms, args.max_latency_ms, args.seat, args.model) == DEFAULTS
    assert args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

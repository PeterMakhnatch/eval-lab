from __future__ import annotations

import argparse
import json
import math
import sqlite3
import tempfile
from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Any, NamedTuple

from . import harbor_import, store, trace_audit
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 4096
MAX_SAMPLES = 1_000_000
MAX_TRACE_BYTES = 32 << 20
MAX_TOTAL_BYTES = 512 << 20
BUCKETS = (0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0)
PERCENTILES = (50, 90, 95, 99)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROS_PER_SECOND = 1_000_000


class Step(NamedTuple):
    micros: int | None
    phase: str


class Run(NamedTuple):
    key: str
    path: Path
    mode: str


class Samples:
    def __init__(self) -> None:
        self.all: list[float] = []
        self.seats: dict[str, list[float]] = {}
        self.phases: dict[str, list[float]] = {}
        self.seat_phases: dict[str, dict[str, list[float]]] = {}
        self.steps = 0
        self.missing_timestamps = 0
        self.invalid_intervals = 0
        self.unmeasured_sources = 0
        self.unmeasured_runs = 0
        self.trace_bytes = 0

    def add(self, seat: str, phase: str, seconds: float) -> None:
        assert phase in trace_audit.PHASES and math.isfinite(seconds) and seconds >= 0
        assert seat and len(self.all) < MAX_SAMPLES
        self.all.append(seconds)
        self.seats.setdefault(seat, []).append(seconds)
        self.phases.setdefault(phase, []).append(seconds)
        self.seat_phases.setdefault(seat, {}).setdefault(phase, []).append(seconds)

    def collect(self, seat: str, steps: Iterable[Step]) -> None:
        previous: Step | None = None
        before = len(self.all)
        for index, step in enumerate(islice(steps, trace_audit.MAX_STEPS + 1)):
            if index >= trace_audit.MAX_STEPS:
                raise ValueError("source exceeds step limit")
            self.steps += 1
            if self.steps > MAX_SAMPLES:
                raise ValueError(f"selection exceeds {MAX_SAMPLES} steps")
            if step.micros is None:
                self.missing_timestamps += 1
            if previous is not None and previous.micros is not None and step.micros is not None:
                elapsed = step.micros - previous.micros
                if elapsed < 0:
                    self.invalid_intervals += 1
                else:
                    self.add(seat, previous.phase, elapsed / MICROS_PER_SECOND)
            previous = step
        if len(self.all) == before:
            self.unmeasured_sources += 1


def _timestamp(raw: Any, *, millis: bool = False) -> int | None:
    if millis and type(raw) in (int, float):
        if not -62_135_596_800_000 <= raw <= 253_402_300_799_999:
            return None
        return round(raw * 1000)
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is None:
            return None
        delta = stamp - EPOCH
        return (delta.days * 86400 + delta.seconds) * MICROS_PER_SECOND + delta.microseconds
    except (ValueError, OverflowError, OSError):
        return None


def _phase(arguments: Any) -> str:
    command = arguments.get("command") if isinstance(arguments, Mapping) else None
    return trace_audit.classify_phase(command) if isinstance(command, str) else "other"


def _atif_steps(trajectory: Mapping[str, Any]) -> Iterable[Step]:
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or len(steps) > trace_audit.MAX_STEPS:
        raise ValueError("invalid or oversized trajectory steps")
    for step in steps:
        if not isinstance(step, Mapping):
            raise ValueError("invalid trajectory step")
        if step.get("source") != "agent":
            continue
        calls = step.get("tool_calls") or []
        if not isinstance(calls, list) or len(calls) > 64:
            raise ValueError("invalid or oversized step tool calls")
        phases = {_phase(call.get("arguments")) for call in calls if isinstance(call, Mapping)}
        phase = next(iter(phases)) if len(phases) == 1 else "other"
        yield Step(_timestamp(step.get("timestamp")), phase)


def _native_steps(text: str) -> Iterable[Step]:
    for number, line in enumerate(StringIO(text), 1):
        if number > trace_audit.MAX_LOG_LINES:
            raise ValueError("seat log exceeds line limit")
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, Mapping):
            raise ValueError("invalid seat log event")
        if event.get("type") == "tool_execution_start":
            yield Step(_timestamp(event.get("timestamp"), millis=True), _phase(event.get("args")))


def _read_trace(path: Path, samples: Samples) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or linked trace: {path}")
    with path.open("rb") as handle:
        data = handle.read(MAX_TRACE_BYTES + 1)
    if len(data) > MAX_TRACE_BYTES:
        raise ValueError(f"trace exceeds byte limit: {path}")
    samples.trace_bytes += len(data)
    if samples.trace_bytes > MAX_TOTAL_BYTES:
        raise ValueError("selection exceeds total trace byte limit")
    return data.decode("utf-8")


def _harbor_sources(run: Run, samples: Samples) -> None:
    trajectory = json.loads(_read_trace(run.path / "agent" / "trajectory.json", samples))
    if not isinstance(trajectory, dict):
        raise ValueError("trajectory must be an object")
    raw = trajectory.get("subagent_trajectories")
    if raw is not None and (not isinstance(raw, (list, dict)) or len(raw) > 64):
        raise ValueError("invalid or oversized subagent trajectories")
    samples.collect("main", _atif_steps(trajectory))
    seats = {"main"}
    subs = harbor_import._subagent_entries(raw)
    if raw is not None and len(subs) != len(raw):
        raise ValueError("invalid subagent trajectory")
    for index, (name, sub) in enumerate(subs, 1):
        seat = f"{name}-{index}" if name in seats else name
        if not seat or seat in seats:
            raise ValueError("invalid or duplicate seat name")
        seats.add(seat)
        samples.collect(seat, _atif_steps(sub))


def _native_sources(run: Run, samples: Samples) -> None:
    paths = sorted(islice(run.path.glob("*.stdout.log"), trace_audit.MAX_SOURCES + 1))
    if len(paths) > trace_audit.MAX_SOURCES:
        raise ValueError("run exceeds seat log limit")
    for path in paths:
        seat = path.name.removesuffix(".stdout.log")
        samples.collect(seat, _native_steps(_read_trace(path, samples)))
    if not paths:
        samples.unmeasured_sources += 1


def _runs(db: Path, task: str | None, mode: str | None, label: str | None) -> list[Run]:
    with closing(store._readonly(db)) as conn:
        rows = conn.execute(
            "SELECT run_key,path,mode FROM runs WHERE (? IS NULL OR task=?) "
            "AND (? IS NULL OR mode=?) AND (? IS NULL OR label=?) ORDER BY run_key LIMIT ?",
            (task, task, mode, mode, label, label, MAX_RUNS + 1),
        ).fetchall()
    if len(rows) > MAX_RUNS:
        raise ValueError(f"selection exceeds {MAX_RUNS} runs; narrow filters")
    result = []
    for key, path, run_mode in rows:
        if not all(isinstance(value, str) and value for value in (key, path, run_mode)):
            raise ValueError("run lacks source path or mode")
        result.append(Run(key, Path(path), run_mode))
    return result


def histogram(values: Sequence[float]) -> dict[str, Any]:
    assert len(values) <= MAX_SAMPLES
    ordered = sorted(values)
    counts = [0] * (len(BUCKETS) + 1)
    for value in ordered:
        assert math.isfinite(value) and value >= 0
        counts[bisect_left(BUCKETS, value)] += 1
    count = len(ordered)
    result = {f"p{p}": ordered[(p * count + 99) // 100 - 1] if count else None for p in PERCENTILES}
    assert sum(counts) == count
    return {"count": count, "min": ordered[0] if count else None, "max": ordered[-1] if count else None,
            **result, "bucket_counts": counts}


def analyze_latency(db: Path, task: str | None = None, mode: str | None = None,
                    label: str | None = None) -> dict[str, Any]:
    assert isinstance(db, Path)
    runs = _runs(db, task, mode, label)
    samples = Samples()
    for run in runs:
        before = len(samples.all)
        if run.mode in ("harbor", "harbor-multi"):
            _harbor_sources(run, samples)
        else:
            _native_sources(run, samples)
        samples.unmeasured_runs += int(len(samples.all) == before)
    ok = bool(samples.all) and not any((samples.missing_timestamps, samples.invalid_intervals,
                                        samples.unmeasured_sources, samples.unmeasured_runs))
    by_seat = {seat: histogram(values) for seat, values in sorted(samples.seats.items())}
    by_phase = {phase: histogram(values) for phase, values in sorted(samples.phases.items())}
    by_seat_phase = {seat: {phase: histogram(values) for phase, values in sorted(phases.items())}
                     for seat, phases in sorted(samples.seat_phases.items())}
    assert sum(row["count"] for row in by_seat.values()) == sum(row["count"] for row in by_phase.values()) == len(samples.all)
    return {"schema": SCHEMA, "ok": ok, "unit": "seconds", "metric": "adjacent step timestamp interval",
            "step_sources": {"harbor": "agent steps", "native": "tool_execution_start events"},
            "phase_attribution": "preceding step; mixed phases are other", "percentile_method": "nearest rank",
            "bucket_upper_bounds_inclusive": BUCKETS, "run_count": len(runs), "step_count": samples.steps,
            "missing_timestamps": samples.missing_timestamps, "invalid_intervals": samples.invalid_intervals,
            "unmeasured_sources": samples.unmeasured_sources, "unmeasured_runs": samples.unmeasured_runs,
            "overall": histogram(samples.all), "by_seat": by_seat, "by_phase": by_phase,
            "by_seat_phase": by_seat_phase}


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Step latency (seconds; nearest rank); ok={report['ok']} runs={report['run_count']}",
             "Adjacent Harbor agent steps or native tool starts; phase of preceding step.",
             f"steps={report['step_count']} missing_timestamps={report['missing_timestamps']} "
             f"invalid_intervals={report['invalid_intervals']} unmeasured_sources={report['unmeasured_sources']} "
             f"unmeasured_runs={report['unmeasured_runs']}",
             f"Bucket upper bounds (inclusive): {', '.join(map(str, BUCKETS))}, +inf",
             "Group | count | min | p50 | p90 | p95 | p99 | max | bucket counts"]
    groups = [("overall", report["overall"])]
    for dimension in ("by_seat", "by_phase"):
        groups.extend((f"{dimension}={name}", row) for name, row in report[dimension].items())
    for seat, phases in report["by_seat_phase"].items():
        groups.extend((f"seat={seat} phase={phase}", row) for phase, row in phases.items())
    for name, row in groups:
        values = [row[field] for field in ("count", "min", "p50", "p90", "p95", "p99", "max")]
        fields = ["n/a" if value is None else str(value) for value in values]
        lines.append(" | ".join([name, *fields, ",".join(map(str, row["bucket_counts"]))]))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.latency_hist",
                                     description="Measure adjacent step timestamp intervals from indexed run traces.")
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--label", help="filter by run label")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 for incomplete or absent timing evidence")
    parser.add_argument("--out", type=Path, help="write report to a new file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_latency(args.db, args.task, args.mode, args.label)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with args.out.open("x", encoding="utf-8") as handle:
                handle.write(text + "\n")
        return int(args.strict and not report["ok"])
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _step(second: int, command: str) -> dict[str, Any]:
    return {"source": "agent", "timestamp": f"2026-01-01T00:00:{second:02d}Z",
            "tool_calls": [{"arguments": {"command": command}}]}


def _fixture(root: Path) -> tuple[Path, Path]:
    trial = root / "trial"
    agent = trial / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    trace = agent / "trajectory.json"
    trace.write_text(canon({"steps": [_step(0, "ls"), _step(1, "pytest"), _step(6, "ls")],
                           "subagent_trajectories": {"reviewer": {"steps": [_step(0, "git add a"), _step(2, "rs status"), _step(4, "ls")]}}}), encoding="utf-8")
    native = root / "native"
    native.mkdir(exist_ok=True)
    events = [{"type": "tool_execution_start", "timestamp": stamp, "args": {"command": command}}
              for stamp, command in ((1000, "ls"), (1500, "rs status"), (3500, "pytest"))]
    (native / "alpha.stdout.log").write_text("\n".join(map(canon, events)), encoding="utf-8")
    db = root / "latency.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT OR REPLACE INTO runs(run_key,label,task,mode,path) VALUES (?,?,?,?,?)", (
            ("h", "harbor", "task-a", "harbor-multi", str(trial)),
            ("n", "native", "task-b", "team", str(native)),
        ))
    return db, trace


def _capture(argv: Sequence[str]) -> tuple[int | str | None, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_clean(db: Path, root: Path) -> None:
    report = analyze_latency(db)
    assert report["ok"] and report["step_count"] == 9 and report["run_count"] == 2
    overall = report["overall"]
    assert overall["count"] == 6 and overall["min"] == 0.5 and overall["max"] == 5
    assert overall["p50"] == 2 and overall["p95"] == overall["p99"] == 5
    assert overall["bucket_counts"] == [0, 1, 1, 3, 1, 0, 0, 0, 0, 0]
    assert report["by_seat"]["reviewer"]["count"] == 2
    assert report["by_phase"]["coord"]["p50"] == 2
    assert report["by_seat_phase"]["main"]["test"]["p95"] == 5
    assert analyze_latency(db, task="task-a")["overall"]["count"] == 4
    assert analyze_latency(db, mode="team")["overall"]["count"] == 2
    assert analyze_latency(db, label="native")["overall"]["count"] == 2
    prefix = ("--db", str(db), "--json", "--strict")
    code, output, errors = _capture(prefix)
    assert code == 0 and not errors and output == canon(report) + "\n"
    target = root / "reports" / "latency.json"
    code, output, errors = _capture((*prefix, "--out", str(target)))
    assert code == 0 and not output and not errors and target.read_text() == canon(report) + "\n"
    code, output, errors = _capture(("--db", str(db)))
    assert code == 0 and "p99" in output and not errors
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--strict" in output and not errors


def _dst_faults(db: Path, trace: Path) -> None:
    steps = [_step(5, "ls"), _step(2, "pytest"), _step(3, "ls"), _step(9, "ls"), _step(10, "ls")]
    del steps[3]["timestamp"]
    trace.write_text(canon({"steps": steps}), encoding="utf-8")
    report = analyze_latency(db, label="harbor")
    assert not report["ok"] and report["missing_timestamps"] == report["invalid_intervals"] == 1
    assert report["overall"]["count"] == 1 and report["by_phase"]["test"]["p99"] == 1
    prefix = ("--db", str(db), "--label", "harbor", "--json")
    for flags, expected in (((), 0), (("--strict",), 1)):
        code, output, errors = _capture((*prefix, *flags))
        assert code == expected and not errors and not json.loads(output)["ok"]
    empty = analyze_latency(db, label="absent")
    assert not empty["ok"] and empty["overall"]["p99"] is None
    code, output, errors = _capture(("--db", str(db), "--label", "absent", "--strict"))
    assert code == 1 and output and not errors
    original = db.read_bytes()
    code, output, errors = _capture((*prefix, "--out", str(db)))
    assert code == 2 and not output and "error:" in errors and db.read_bytes() == original
    trace.write_text("{broken", encoding="utf-8")
    code, output, errors = _capture(prefix)
    assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        case = Path(temporary)
        db, trace = _fixture(case)
        _dst_clean(db, case)
        _dst_faults(db, trace)
    assert histogram([])["count"] == 0
    single = histogram([0.0])
    assert single["p99"] == 0 and single["bucket_counts"][0] == 1
    assert _timestamp("2026-01-01T00:00:00") is None
    assert _timestamp(float("nan"), millis=True) is None
    for millis in (False, True):
        start = 1_767_225_600_000 if millis else "2026-01-01T00:00:00Z"
        end = 1_767_225_600_100 if millis else "2026-01-01T00:00:00.100Z"
        samples = Samples()
        samples.collect("seat", (Step(_timestamp(value, millis=millis), "search") for value in (start, end)))
        assert samples.all == [0.1] and histogram(samples.all)["bucket_counts"][0] == 1


if __name__ == "__main__":
    raise SystemExit(main())

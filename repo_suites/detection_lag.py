from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA = 1
DEFAULT_STEPS, DEFAULT_WINDOW, DEFAULT_FAULTS = 48, 8, 12
DEFAULT_STEP_MS, DEFAULT_SEEDS = 100.0, (3, 17)
MAX_SEED, MAX_SEEDS, MAX_STEPS, MAX_WINDOW, MAX_FAULTS = (1 << 63) - 1, 64, 4096, 1024, 256
MAX_FAULTS_TOTAL = MAX_FAULTS * MAX_SEEDS
MIN_STEP_MS, MAX_STEP_MS = 0.001, 1_000_000.0
MAX_FAULT_ID, MAX_SCHEDULE_BYTES, MAX_TEXT_ROWS = 64, 1 << 20, 64
STEP_FACTORS = (1, 2, 1, 3, 2)
SEATS = ("alpha", "beta", "gamma")
FAULT_KINDS = (
    "stale_read", "dup_commit", "dropped_ack", "clock_jump", "partial_write", "lost_fence", "split_brain",
)
UNCOVERED = ("split_brain",)
RANK_BY = ("median_steps", "worst_steps", "median_ms", "worst_ms", "name")
_ID_EXTRA = ":._-"


class Fault(NamedTuple):
    fault_id: str
    seed: int
    seat: str
    kind: str
    step: int


class Invariant(NamedTuple):
    name: str
    kinds: frozenset[str]
    min_delay: int
    period: int
    offset: int


INVARIANTS = (
    Invariant("monotonic_clock", frozenset({"clock_jump"}), 1, 1, 0),
    Invariant("single_writer", frozenset({"dup_commit"}), 1, 4, 0),
    Invariant("ack_receipt", frozenset({"dropped_ack"}), 2, 3, 1),
    Invariant("fresh_read", frozenset({"stale_read"}), 1, 5, 2),
    Invariant("fence_held", frozenset({"lost_fence", "dup_commit"}), 3, 6, 0),
    Invariant("write_complete", frozenset({"partial_write"}), 2, 8, 3),
    Invariant("quorum_ack", frozenset({"dropped_ack", "lost_fence"}), 6, 4, 2),
)


def _int_arg(low: int, high: int) -> Callable[[str], int]:
    message = f"must be an integer in [{low}, {high}]"

    def parse(raw: str) -> int:
        if not raw.isascii() or not raw.isdigit():
            raise argparse.ArgumentTypeError(message)
        value = int(raw)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(message)
        return value

    return parse


def _step_ms(raw: str) -> float:
    message = f"must be a finite number in [{MIN_STEP_MS}, {MAX_STEP_MS}]"
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not math.isfinite(value) or not MIN_STEP_MS <= value <= MAX_STEP_MS:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.detection_lag",
        description="Measure simulated steps and clock time from each injected fault to the first invariant that reports it.",
    )
    parser.add_argument("--seed", dest="seeds", type=_int_arg(0, MAX_SEED), action="append")
    parser.add_argument("--steps", type=_int_arg(1, MAX_STEPS), default=DEFAULT_STEPS)
    parser.add_argument("--window", type=_int_arg(1, MAX_WINDOW), default=DEFAULT_WINDOW)
    parser.add_argument("--faults", type=_int_arg(1, MAX_FAULTS), default=None)
    parser.add_argument("--step-ms", type=_step_ms, default=DEFAULT_STEP_MS)
    parser.add_argument("--max-lag-steps", type=_int_arg(1, MAX_WINDOW), default=None)
    parser.add_argument("--schedule", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _check_catalog() -> None:
    names = [row.name for row in INVARIANTS]
    assert len(names) == len(set(names)) and 0 < len(INVARIANTS) <= 32
    covered: set[str] = set()
    for row in INVARIANTS:
        assert row.name and row.min_delay >= 1 and row.period >= 1 and 0 <= row.offset < row.period
        assert row.kinds and row.kinds <= set(FAULT_KINDS)
        covered |= set(row.kinds)
    assert set(FAULT_KINDS) - covered == set(UNCOVERED)
    assert all(type(item) is int and item > 0 for item in STEP_FACTORS)
    assert len(SEATS) == len(set(SEATS)) and len(FAULT_KINDS) == len(set(FAULT_KINDS))


def _bounds(steps: int, window: int, step_ms: float, max_lag_steps: int | None) -> None:
    if type(steps) is not int or not 1 <= steps <= MAX_STEPS:
        raise ValueError(f"steps must be an integer in [1, {MAX_STEPS}]")
    if type(window) is not int or not 1 <= window <= MAX_WINDOW:
        raise ValueError(f"window must be an integer in [1, {MAX_WINDOW}]")
    if isinstance(step_ms, bool) or not isinstance(step_ms, int | float) or not math.isfinite(float(step_ms)):
        raise ValueError("step_ms must be a finite positive number")
    if not MIN_STEP_MS <= float(step_ms) <= MAX_STEP_MS:
        raise ValueError("step_ms must be a finite positive number")
    if max_lag_steps is not None and (type(max_lag_steps) is not int or not 1 <= max_lag_steps <= MAX_WINDOW):
        raise ValueError(f"max_lag_steps must be an integer in [1, {MAX_WINDOW}]")


def _clocks(limit: int, step_ms: float) -> tuple[float, ...]:
    assert 0 < limit <= MAX_STEPS + MAX_WINDOW
    clocks = [0.0]
    total = 0.0
    for step in range(1, limit + 1):
        total += step_ms * STEP_FACTORS[(step - 1) % len(STEP_FACTORS)]
        assert math.isfinite(total) and total > clocks[-1]
        clocks.append(total)
    assert len(clocks) == limit + 1
    return tuple(clocks)


def _valid_id(value: str) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_FAULT_ID:
        return False
    return all(char.isascii() and (char.isalnum() or char in _ID_EXTRA) for char in value)


def _validate_fault(fault: Fault, steps: int) -> None:
    if not isinstance(fault, Fault) or not _valid_id(fault.fault_id):
        raise ValueError(f"invalid fault id: {getattr(fault, 'fault_id', fault)!r}")
    if type(fault.seed) is not int or not 0 <= fault.seed <= MAX_SEED or fault.seat not in SEATS:
        raise ValueError(f"invalid fault seed or seat: {fault.fault_id}")
    if fault.kind not in FAULT_KINDS:
        raise ValueError(f"unknown fault kind: {fault.kind}")
    if type(fault.step) is not int or not 1 <= fault.step <= steps:
        raise ValueError(f"fault {fault.fault_id} step is outside 1..{steps}")


def _ordered(faults: Sequence[Fault], steps: int) -> tuple[Fault, ...]:
    if not 0 < len(faults) <= MAX_FAULTS_TOTAL:
        raise ValueError(f"expected 1..{MAX_FAULTS_TOTAL} faults")
    seen: set[str] = set()
    for fault in faults:
        _validate_fault(fault, steps)
        if fault.fault_id in seen:
            raise ValueError(f"duplicate fault id: {fault.fault_id}")
        seen.add(fault.fault_id)
    return tuple(sorted(faults, key=lambda fault: (fault.step, fault.fault_id)))


def inject_faults(seed: int, count: int, steps: int) -> tuple[Fault, ...]:
    assert type(seed) is int and 0 <= seed <= MAX_SEED
    assert type(count) is int and 1 <= count <= MAX_FAULTS
    assert type(steps) is int and 1 <= steps <= MAX_STEPS
    rng = random.Random(seed)
    faults: list[Fault] = []
    for index in range(count):
        kind = FAULT_KINDS[index if index < len(FAULT_KINDS) else rng.randrange(len(FAULT_KINDS))]
        faults.append(Fault(f"{seed}:{index}", seed, SEATS[rng.randrange(len(SEATS))], kind, 1 + rng.randrange(steps)))
    assert len({row.fault_id for row in faults}) == count
    return tuple(faults)


def _first_violation(fault: Fault, window: int) -> tuple[Invariant, int] | None:
    assert fault.kind in FAULT_KINDS and window >= 1
    limit = fault.step + window
    best_step, best_index, best = limit + 1, len(INVARIANTS), None
    for index, invariant in enumerate(INVARIANTS):
        if fault.kind not in invariant.kinds:
            continue
        earliest = fault.step + invariant.min_delay
        if earliest > limit:
            continue
        step = earliest + (invariant.offset - earliest % invariant.period) % invariant.period
        if step > limit or step > best_step or (step == best_step and index >= best_index):
            continue
        best_step, best_index, best = step, index, invariant
    if best is None:
        return None
    lag = best_step - fault.step
    assert best.min_delay <= lag <= window and best_step % best.period == best.offset
    return best, best_step


def _hit_row(fault: Fault, invariant: Invariant, step: int, clocks: Sequence[float]) -> dict[str, Any]:
    lag_steps = step - fault.step
    inject_ms, detect_ms = clocks[fault.step], clocks[step]
    lag_ms = round(detect_ms - inject_ms, 6)
    assert lag_steps >= 1 and lag_ms > 0
    return {
        "fault_id": fault.fault_id, "seed": fault.seed, "seat": fault.seat, "kind": fault.kind,
        "invariant": invariant.name, "inject_step": fault.step, "detect_step": step,
        "lag_steps": lag_steps, "inject_ms": inject_ms, "detect_ms": detect_ms, "lag_ms": lag_ms,
    }


def _miss_row(fault: Fault, clocks: Sequence[float]) -> dict[str, Any]:
    covered = any(fault.kind in row.kinds for row in INVARIANTS)
    return {
        "fault_id": fault.fault_id, "seed": fault.seed, "seat": fault.seat, "kind": fault.kind,
        "inject_step": fault.step, "inject_ms": clocks[fault.step],
        "reason": "window" if covered else "uncovered",
    }


def _rank(violations: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[tuple[int, float]]] = {row.name: [] for row in INVARIANTS}
    for item in violations:
        grouped[str(item["invariant"])].append((int(item["lag_steps"]), float(item["lag_ms"])))
    rows: list[dict[str, Any]] = []
    for invariant in INVARIANTS:
        lags = grouped[invariant.name]
        row: dict[str, Any] = {"name": invariant.name, "detections": len(lags)}
        if lags:
            steps = [step for step, _ in lags]
            millis = [value for _, value in lags]
            row.update(
                median_steps=float(statistics.median(steps)), worst_steps=max(steps),
                median_ms=float(statistics.median(millis)), worst_ms=max(millis),
            )
            assert row["worst_steps"] >= row["median_steps"] and row["worst_ms"] + 1e-9 >= row["median_ms"]
        else:
            row.update(median_steps=None, worst_steps=None, median_ms=None, worst_ms=None)
        rows.append(row)
    rows.sort(key=lambda item: (
        item["detections"] == 0, item["median_steps"] or 0.0, item["worst_steps"] or 0,
        item["median_ms"] or 0.0, item["worst_ms"] or 0.0, item["name"],
    ))
    for index, row in enumerate(rows, 1):
        row["rank"] = index
    assert [row["rank"] for row in rows] == list(range(1, len(INVARIANTS) + 1))
    return rows


def _over_budget(ranked: Sequence[Mapping[str, Any]], max_lag_steps: int | None) -> bool:
    if max_lag_steps is None:
        return False
    return any(row["worst_steps"] is not None and int(row["worst_steps"]) > max_lag_steps for row in ranked)


def build_report(
    faults: Sequence[Fault],
    *,
    steps: int,
    window: int,
    step_ms: float = DEFAULT_STEP_MS,
    max_lag_steps: int | None = None,
) -> dict[str, Any]:
    _check_catalog()
    _bounds(steps, window, step_ms, max_lag_steps)
    ordered = _ordered(faults, steps)
    clocks = _clocks(steps + window, float(step_ms))
    violations: list[dict[str, Any]] = []
    undetected: list[dict[str, Any]] = []
    for fault in ordered:
        hit = _first_violation(fault, window)
        if hit is None:
            undetected.append(_miss_row(fault, clocks))
            continue
        invariant, detect_step = hit
        assert detect_step <= steps + window
        violations.append(_hit_row(fault, invariant, detect_step, clocks))
    violations.sort(key=lambda row: (row["detect_step"], row["invariant"], row["fault_id"]))
    undetected.sort(key=lambda row: (row["seed"], row["fault_id"]))
    ranked = _rank(violations)
    assert len(violations) + len(undetected) == len(ordered)
    assert all(1 <= int(row["lag_steps"]) <= window for row in violations)
    return {
        "schema": SCHEMA,
        "ok": not undetected and not _over_budget(ranked, max_lag_steps),
        "clock": "end_of_step",
        "rank_by": list(RANK_BY),
        "silent_last": True,
        "seeds": sorted({fault.seed for fault in ordered}),
        "steps": steps,
        "window": window,
        "step_ms": float(step_ms),
        "step_factors": list(STEP_FACTORS),
        "max_lag_steps": max_lag_steps,
        "fault_count": len(ordered),
        "detected_count": len(violations),
        "undetected_count": len(undetected),
        "uncovered_kinds": list(UNCOVERED),
        "invariants": ranked,
        "violations": violations,
        "undetected": undetected,
    }


def _item_fault(item: Any, steps: int, index: int) -> Fault:
    if not isinstance(item, dict):
        raise ValueError(f"schedule item {index} must be an object")
    extra = set(item) - {"id", "kind", "step", "seat", "seed"}
    if extra:
        raise ValueError(f"schedule item {index} has unknown fields: {', '.join(sorted(extra))}")
    ident, kind, seat = item.get("id"), item.get("kind"), item.get("seat", SEATS[0])
    step, seed = item.get("step"), item.get("seed", 0)
    if not isinstance(ident, str) or not isinstance(kind, str) or not isinstance(seat, str):
        raise ValueError(f"schedule item {index} needs string id, kind, and seat")
    if type(step) is not int or type(seed) is not int:
        raise ValueError(f"schedule item {index} has a non-integer step or seed")
    fault = Fault(ident, seed, seat, kind, step)
    _validate_fault(fault, steps)
    return fault


def load_schedule(path: Path, steps: int) -> tuple[Fault, ...]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"schedule not found: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"schedule unreadable: {exc}") from exc
    if len(raw) > MAX_SCHEDULE_BYTES:
        raise ValueError("schedule exceeds 1 MiB")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"schedule unreadable: {exc}") from exc
    if not isinstance(parsed, list) or not 0 < len(parsed) <= MAX_FAULTS_TOTAL:
        raise ValueError(f"schedule must be a JSON list of 1..{MAX_FAULTS_TOTAL} faults")
    return tuple(_item_fault(item, steps, index) for index, item in enumerate(parsed, 1))


def _show(value: object) -> str:
    return "none" if value is None else str(value)


def format_text(report: Mapping[str, Any]) -> str:
    seeds = ",".join(str(seed) for seed in report["seeds"])
    uncovered = ",".join(report["uncovered_kinds"]) or "none"
    lines = [
        f"detection lag schema={report['schema']} ok={str(report['ok']).lower()} seeds={seeds} "
        f"steps={report['steps']} window={report['window']} step_ms={report['step_ms']} "
        f"faults={report['fault_count']} detected={report['detected_count']} "
        f"undetected={report['undetected_count']} uncovered={uncovered}",
    ]
    lines.extend(
        f"rank={row['rank']} invariant={row['name']} detections={row['detections']} "
        f"median_steps={_show(row['median_steps'])} worst_steps={_show(row['worst_steps'])} "
        f"median_ms={_show(row['median_ms'])} worst_ms={_show(row['worst_ms'])}"
        for row in report["invariants"]
    )
    shown = report["violations"][:MAX_TEXT_ROWS]
    lines.extend(
        f"violation invariant={item['invariant']} fault={item['fault_id']} kind={item['kind']} "
        f"lag_steps={item['lag_steps']} lag_ms={item['lag_ms']}"
        for item in shown
    )
    missed = report["undetected"][:MAX_TEXT_ROWS]
    lines.extend(
        f"undetected seed={miss['seed']} fault={miss['fault_id']} seat={miss['seat']} "
        f"kind={miss['kind']} inject_step={miss['inject_step']} reason={miss['reason']}"
        for miss in missed
    )
    if len(report["violations"]) > len(shown):
        lines.append(f"omitted_violations={len(report['violations']) - len(shown)}")
    if len(report["undetected"]) > len(missed):
        lines.append(f"omitted_undetected={len(report['undetected']) - len(missed)}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        print(rendered, end="")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
    return int(args.strict and not report["ok"])


def _run(args: argparse.Namespace) -> dict[str, Any]:
    if args.schedule is not None and (args.seeds or args.faults is not None):
        raise ValueError("--schedule excludes --seed and --faults")
    if args.schedule is not None:
        faults: Sequence[Fault] = load_schedule(args.schedule, args.steps)
    else:
        seeds = tuple(dict.fromkeys(args.seeds)) if args.seeds else DEFAULT_SEEDS
        if not 0 < len(seeds) <= MAX_SEEDS:
            raise ValueError(f"expected 1..{MAX_SEEDS} seeds")
        count = DEFAULT_FAULTS if args.faults is None else args.faults
        faults = tuple(fault for seed in seeds for fault in inject_faults(seed, count, args.steps))
    assert 0 < len(faults) <= MAX_FAULTS_TOTAL
    return build_report(
        faults, steps=args.steps, window=args.window, step_ms=args.step_ms, max_lag_steps=args.max_lag_steps,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _emit(args, _run(args))
    except (OSError, UnicodeError, ValueError) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _at(kind: str, step: int, fault_id: str = "f", seat: str = "alpha") -> Fault:
    return Fault(fault_id, 3, seat, kind, step)


def _one(fault: Fault, window: int, steps: int = 32) -> dict[str, Any]:
    return build_report((fault,), steps=steps, window=window, step_ms=100.0)


def _walk(fault: Fault, window: int) -> tuple[str, int] | None:
    step = fault.step
    while step < fault.step + window:
        step += 1
        for invariant in INVARIANTS:
            lag = step - fault.step
            if fault.kind in invariant.kinds and lag >= invariant.min_delay and step % invariant.period == invariant.offset:
                return invariant.name, step
    return None


def _dst_measure() -> None:
    jump = _one(_at("clock_jump", 1, "jump"), 1, 4)
    hit = jump["violations"][0]
    assert jump["ok"] and (hit["invariant"], hit["lag_steps"]) == ("monotonic_clock", 1)
    assert (hit["inject_ms"], hit["detect_ms"], hit["lag_ms"]) == (100.0, 300.0, 200.0)
    assert canon(jump) == canon(_one(_at("clock_jump", 1, "jump"), 1, 4))
    gap = _one(_at("split_brain", 1, "gap", "beta"), 8)
    assert not gap["ok"] and gap["undetected"][0]["reason"] == "uncovered"
    writer = _one(_at("dup_commit", 3, "dup"), 8)["violations"][0]
    assert (writer["invariant"], writer["detect_step"], writer["lag_ms"]) == ("single_writer", 4, 300.0)
    tied = _one(_at("dup_commit", 8, "both"), 8, 12)["violations"][0]
    assert (tied["invariant"], tied["detect_step"]) == ("single_writer", 12)
    assert _one(_at("lost_fence", 1, "fence", "gamma"), 4)["undetected"][0]["reason"] == "window"
    caught = _one(_at("lost_fence", 1, "fence", "gamma"), 5)["violations"][0]
    assert (caught["invariant"], caught["lag_steps"], caught["lag_ms"]) == ("fence_held", 5, 900.0)
    assert _one(_at("partial_write", 2, "part"), 8)["undetected"][0]["reason"] == "window"
    wider = _one(_at("partial_write", 2, "part"), 9, 16)["violations"][0]
    assert (wider["invariant"], wider["lag_steps"]) == ("write_complete", 9)
    assert not _one(_at("dropped_ack", 1, "ack"), 2)["ok"]
    acked = _one(_at("dropped_ack", 1, "ack"), 3)["violations"][0]
    assert (acked["invariant"], acked["detect_step"], acked["lag_ms"]) == ("ack_receipt", 4, 600.0)
    faults = (
        Fault("sw1", 3, "alpha", "dup_commit", 6), Fault("sw2", 3, "beta", "dup_commit", 2),
        Fault("wc1", 3, "alpha", "partial_write", 1), Fault("wc2", 3, "beta", "partial_write", 9),
    )
    report = build_report(faults, steps=16, window=8, step_ms=100.0)
    flipped = build_report(tuple(reversed(faults)), steps=16, window=8, step_ms=100.0)
    assert report["ok"] and canon(report) == canon(flipped)
    assert [row["name"] for row in report["invariants"]] == ["write_complete", "single_writer", "ack_receipt", "fence_held", "fresh_read", "monotonic_clock", "quorum_ack"]
    ranked = {row["name"]: row for row in report["invariants"]}
    assert ranked["write_complete"]["median_steps"] == ranked["single_writer"]["median_steps"] == 2.0
    assert ranked["write_complete"]["median_ms"] == 300.0 and ranked["single_writer"]["median_ms"] == 350.0
    assert ranked["write_complete"]["worst_steps"] == ranked["single_writer"]["worst_steps"] == 2
    assert not build_report(faults, steps=16, window=8, step_ms=100.0, max_lag_steps=1)["ok"]
    assert build_report(faults, steps=16, window=8, step_ms=100.0, max_lag_steps=2)["ok"]
    for fault in faults:
        assert _walk(fault, 8) == next(
            (row["invariant"], row["detect_step"]) for row in report["violations"] if row["fault_id"] == fault.fault_id
        )


def _dst_inject() -> None:
    first = inject_faults(3, 12, 48)
    assert first == inject_faults(3, 12, 48) and first != inject_faults(17, 12, 48)
    assert [fault.kind for fault in first[:len(FAULT_KINDS)]] == list(FAULT_KINDS)
    assert [fault.fault_id for fault in first] == [f"3:{index}" for index in range(12)]
    report = build_report(first, steps=48, window=8, step_ms=100.0)
    again = build_report(inject_faults(3, 12, 48), steps=48, window=8, step_ms=100.0)
    assert canon(report) == canon(again) and not report["ok"] and report["fault_count"] == 12
    missed = {row["fault_id"]: row for row in report["undetected"]}
    hits = {row["fault_id"]: row for row in report["violations"]}
    assert missed["3:6"]["kind"] == "split_brain" and missed["3:6"]["reason"] == "uncovered"
    assert hits["3:3"]["invariant"] == "monotonic_clock" and hits["3:3"]["lag_steps"] == 1
    for fault in first:
        expected = _walk(fault, 8)
        if expected is None:
            assert fault.fault_id in missed and missed[fault.fault_id]["reason"] in {"uncovered", "window"}
            continue
        assert (hits[fault.fault_id]["invariant"], hits[fault.fault_id]["detect_step"]) == expected


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(())
    assert code == 0 and errors == "" and output.startswith("detection lag ") and "ok=false" in output
    assert "rank=1 " in output and "undetected " in output and "reason=uncovered" in output
    code, output, errors = _capture(("--help",))
    flags = ("--json", "--strict", "--out", "--window", "--schedule", "--seed", "--max-lag-steps")
    assert code == 0 and errors == "" and all(flag in output for flag in flags)
    happy, gap, lost = root / "happy.json", root / "gap.json", root / "lost.json"
    happy.write_text(json.dumps([{"id": "jump", "kind": "clock_jump", "step": 1, "seat": "alpha", "seed": 3}]), encoding="utf-8")
    gap.write_text(json.dumps([{"id": "gap", "kind": "split_brain", "step": 1}]), encoding="utf-8")
    lost.write_text(json.dumps([{"id": "fence", "kind": "lost_fence", "step": 1}]), encoding="utf-8")
    code, output, errors = _capture(("--schedule", str(happy), "--steps", "8", "--window", "1", "--json", "--strict"))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["violations"][0]["lag_steps"] == 1
    text = _capture(("--schedule", str(happy), "--steps", "8", "--window", "1"))
    assert text[0] == 0 and "rank=1 invariant=monotonic_clock" in text[1] and "lag_steps=1" in text[1]
    strict = _capture(("--schedule", str(gap), "--steps", "8", "--window", "4", "--strict"))
    assert strict == (1, strict[1], "") and "reason=uncovered" in strict[1]
    assert _capture(("--schedule", str(gap), "--steps", "8", "--window", "4"))[0] == 0
    target = root / "nested" / "lag.json"
    code, output, errors = _capture((
        "--schedule", str(gap), "--steps", "8", "--window", "4", "--json", "--strict", "--out", str(target),
    ))
    assert code == 1 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    assert _capture(("--schedule", str(lost), "--steps", "8", "--window", "4", "--strict"))[0] == 1
    assert _capture(("--schedule", str(lost), "--steps", "8", "--window", "5", "--strict"))[0] == 0
    code, output, errors = _capture((
        "--seed", "3", "--seed", "3", "--faults", "7", "--steps", "16", "--window", "8", "--json", "--strict",
    ))
    report = json.loads(output)
    assert code == 1 and errors == "" and report["seeds"] == [3] and report["fault_count"] == 7
    assert any(row["kind"] == "split_brain" for row in report["undetected"])
    rejected = (
        ("--window", "0"), ("--steps", "0"), ("--faults", "0"), ("--step-ms", "nan"), ("--step-ms", "0"),
        ("--step-ms", "-1"), ("--seed", "-1"), ("--max-lag-steps", "0"), ("--schedule", str(root / "missing")),
        ("--schedule", str(happy), "--seed", "3"), ("--schedule", str(happy), "--faults", "2"), ("--steps", "x"),
    )
    for argv in rejected:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv


def _dst_rejects(root: Path) -> None:
    happy = root / "happy.json"
    link = root / "link.json"
    link.symlink_to(happy)
    (root / "bad.json").write_text("{", encoding="utf-8")
    (root / "late.json").write_text(json.dumps([{"id": "jump", "kind": "clock_jump", "step": 9}]), encoding="utf-8")
    (root / "kind.json").write_text(json.dumps([{"id": "jump", "kind": "nope", "step": 1}]), encoding="utf-8")
    (root / "dup.json").write_text(json.dumps([
        {"id": "jump", "kind": "clock_jump", "step": 1}, {"id": "jump", "kind": "clock_jump", "step": 2},
    ]), encoding="utf-8")
    (root / "empty.json").write_text("[]", encoding="utf-8")
    (root / "scalar.json").write_text("[1]", encoding="utf-8")
    (root / "extra.json").write_text(json.dumps([{"id": "jump", "kind": "clock_jump", "step": 1, "note": "x"}]), encoding="utf-8")
    more = (
        ("--schedule", str(link), "--steps", "8"), ("--schedule", str(root / "bad.json"), "--steps", "8"),
        ("--schedule", str(root / "late.json"), "--steps", "4"), ("--schedule", str(root / "kind.json"), "--steps", "4"),
        ("--schedule", str(root / "dup.json"), "--steps", "4"), ("--schedule", str(root / "empty.json"), "--steps", "4"),
        ("--schedule", str(root / "scalar.json"), "--steps", "4"), ("--schedule", str(root / "extra.json"), "--steps", "4"),
    )
    for argv in more:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    overflow = tuple(item for seed in range(MAX_SEEDS + 1) for item in ("--seed", str(seed)))
    assert _capture(overflow)[0] == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _check_catalog()
    _dst_measure()
    _dst_inject()
    _dst_cli(root)
    _dst_rejects(root)
    args = build_parser().parse_args(())
    assert args.seeds is None and args.schedule is None and args.out is None
    assert not args.strict and not args.json and args.faults is None and args.max_lag_steps is None
    assert args.steps == DEFAULT_STEPS and args.window == DEFAULT_WINDOW and args.step_ms == DEFAULT_STEP_MS
    assert _int_arg(1, 4)("1") == 1 and _step_ms("100") == 100.0


if __name__ == "__main__":
    raise SystemExit(main())

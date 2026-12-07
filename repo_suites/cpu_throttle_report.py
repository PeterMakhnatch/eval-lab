from __future__ import annotations

import argparse
import errno
import json
import math
import os
import random
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import count, islice
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA = 1
STAT_FILE = "cpu.stat"
QUOTA_FILE = "cpu.max"
REQUIRED_COUNTERS = ("nr_periods", "nr_throttled", "throttled_usec")
STATUSES = ("measured", "zero_periods", "counter_reset", "inconsistent", "invalid")
TIMED_STATUSES = ("measured", "zero_periods")
MAX_SNAPSHOT_BYTES = 64 * 1024
MAX_COUNTER = 2**64 - 1
MAX_COUNTER_DIGITS = 20
MAX_INTERVALS = 4096
MAX_SCAN_DIRS = 20_000
MAX_DIR_ENTRIES = 4096
DEFAULT_MAX_THROTTLED_RATIO = 0.25
Reader = Callable[[Path], str]


class Snapshot(NamedTuple):
    counters: dict[str, int]
    quota_kind: str
    quota_usec: int | None
    period_usec: int | None


class Pair(NamedTuple):
    label: str
    before: Path
    after: Path


class Limits(NamedTuple):
    max_throttled_ratio: float = DEFAULT_MAX_THROTTLED_RATIO
    max_throttled_usec: int | None = None
    require_periods: bool = False


DEFAULT_LIMITS = Limits()


def _counter(raw: str) -> int | None:
    if not (raw.isascii() and raw.isdigit() and len(raw) <= MAX_COUNTER_DIGITS):
        return None
    value = int(raw)
    return value if value <= MAX_COUNTER else None


def _ratio_arg(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def _usec_arg(raw: str) -> int:
    value = _counter(raw)
    if value is None:
        raise argparse.ArgumentTypeError("must be an unsigned integer of microseconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cpu_throttle_report",
        description="Report throttled CPU quota periods and throttled time, each on its own, from paired cgroup v2 snapshots.",
    )
    parser.add_argument("root", nargs="?", type=Path, help="directory to scan for intervals that hold a before and an after snapshot")
    parser.add_argument("--before", type=Path, help="one before snapshot: a cpu.stat file or a directory with cpu.stat")
    parser.add_argument("--after", type=Path, help="one after snapshot: a cpu.stat file or a directory with cpu.stat")
    parser.add_argument("--label", default="pair", help="label of the --before/--after interval")
    parser.add_argument("--before-name", default="before", help="name of the before snapshot in a scanned interval")
    parser.add_argument("--after-name", default="after", help="name of the after snapshot in a scanned interval")
    parser.add_argument("--max-throttled-ratio", type=_ratio_arg, default=DEFAULT_MAX_THROTTLED_RATIO,
                        help="largest allowed share of elapsed quota periods that were throttled")
    parser.add_argument("--max-throttled-usec", type=_usec_arg, help="largest allowed throttled time in one interval; no limit by default")
    parser.add_argument("--require-periods", action="store_true", help="count zero-period intervals as failures")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the report is not ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def read_bounded(path: Path) -> str:
    with path.open("rb") as handle:
        data = handle.read(MAX_SNAPSHOT_BYTES + 1)
    if len(data) > MAX_SNAPSHOT_BYTES or not data.isascii():
        raise ValueError(f"{path.name}: not ASCII text of at most {MAX_SNAPSHOT_BYTES} bytes")
    return data.decode("ascii")


def parse_cpu_stat(text: str) -> dict[str, int]:
    assert len(text) <= MAX_SNAPSHOT_BYTES
    if text and not text.endswith("\n"):
        raise ValueError(f"{STAT_FILE}: last line is truncated")
    counters: dict[str, int] = {}
    for number, line in enumerate(text.splitlines(), 1):
        parts = line.split(" ")
        value = _counter(parts[1]) if len(parts) == 2 and parts[0] else None
        if value is None:
            raise ValueError(f"{STAT_FILE} line {number}: expected '<name> <unsigned integer>'")
        if parts[0] in counters:
            raise ValueError(f"{STAT_FILE} line {number}: duplicate counter")
        counters[parts[0]] = value
    missing = [name for name in REQUIRED_COUNTERS if name not in counters]
    if missing:
        raise ValueError(f"{STAT_FILE}: missing {', '.join(missing)}")
    return counters


def parse_cpu_max(text: str) -> tuple[str, int | None, int]:
    parts = text.split(" ") if text.endswith("\n") else []
    period = _counter(parts[1].removesuffix("\n")) if len(parts) == 2 else None
    unlimited = len(parts) == 2 and parts[0] == "max"
    quota = None if unlimited or len(parts) != 2 else _counter(parts[0])
    if not period or not (unlimited or quota):
        raise ValueError(f"{QUOTA_FILE}: expected '<quota|max> <period>' in microseconds")
    return ("unlimited" if unlimited else "limited", quota, period)


def load_snapshot(path: Path, reader: Reader = read_bounded) -> Snapshot:
    if path.is_symlink():
        raise ValueError("symlinked snapshot")
    is_dir = path.is_dir()
    counters = parse_cpu_stat(reader(path / STAT_FILE if is_dir else path))
    quota_path = path / QUOTA_FILE
    if not is_dir or not quota_path.is_file():
        return Snapshot(counters, "unknown", None, None)
    kind, quota, period = parse_cpu_max(reader(quota_path))
    return Snapshot(counters, kind, quota, period)


def discover_pairs(root: Path, before_name: str = "before", after_name: str = "after") -> list[Pair]:
    names = (before_name, after_name)
    if before_name == after_name or any(name in ("", ".", "..") or "/" in name or os.sep in name for name in names):
        raise ValueError("--before-name and --after-name must be 2 different plain names")
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    pairs: list[Pair] = []
    stack = [root]
    visited = 0
    while stack:
        directory = stack.pop()
        visited += 1
        if visited > MAX_SCAN_DIRS:
            raise ValueError(f"more than {MAX_SCAN_DIRS} directories under {root}")
        with os.scandir(directory) as entries:
            children = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in islice(entries, MAX_DIR_ENTRIES + 1)]
        if len(children) > MAX_DIR_ENTRIES:
            raise ValueError(f"more than {MAX_DIR_ENTRIES} entries in {directory}")
        if any(name in names for name, _ in children):
            label = directory.relative_to(root).as_posix()
            pairs.append(Pair(label, directory / before_name, directory / after_name))
        else:
            stack.extend(directory / name for name, is_dir in children if is_dir)
    return sorted(pairs)


def _blank_row(label: str, status: str, error: str | None = None) -> dict[str, Any]:
    return {
        "label": label, "status": status, "error": error,
        "reset_fields": [], "flags": [], "breaches": [],
        "quota": {"kind": "unknown", "quota_usec": None, "period_usec": None},
        "periods": {"elapsed": None, "throttled": None, "throttled_ratio": None},
        "time": {"throttled_usec": None, "usage_usec": None, "throttled_usec_per_throttled_period": None},
    }


def measure_interval(label: str, before: Snapshot, after: Snapshot, limits: Limits) -> dict[str, Any]:
    shared = sorted(before.counters.keys() & after.counters.keys())
    assert set(REQUIRED_COUNTERS) <= set(shared), shared
    delta = {name: after.counters[name] - before.counters[name] for name in shared}
    row = _blank_row(label, "measured")
    row["quota"] = {"kind": after.quota_kind, "quota_usec": after.quota_usec, "period_usec": after.period_usec}
    if "unknown" not in (before.quota_kind, after.quota_kind) and before[1:] != after[1:]:
        row["flags"].append("quota_changed")
    row["reset_fields"] = [name for name in shared if delta[name] < 0]
    if row["reset_fields"]:
        row["status"] = "counter_reset"
        return row
    elapsed, throttled, usec = (delta[name] for name in REQUIRED_COUNTERS)
    if throttled > elapsed:
        row["status"] = "inconsistent"
        row["error"] = f"nr_throttled grew by {throttled} but nr_periods grew by {elapsed}"
        return row
    row["status"] = "measured" if elapsed else "zero_periods"
    ratio = round(throttled / elapsed, 6) if elapsed else None
    row["periods"] = {"elapsed": elapsed, "throttled": throttled, "throttled_ratio": ratio}
    per_period = round(usec / throttled, 3) if throttled else None
    row["time"] = {"throttled_usec": usec, "usage_usec": delta.get("usage_usec"), "throttled_usec_per_throttled_period": per_period}
    if usec and not throttled:
        row["flags"].append("throttled_time_without_throttled_period")
    if elapsed and throttled > limits.max_throttled_ratio * elapsed:
        row["breaches"].append("throttled_period_ratio")
    if limits.max_throttled_usec is not None and usec > limits.max_throttled_usec:
        row["breaches"].append("throttled_usec")
    return row


def _measure_pair(pair: Pair, limits: Limits, reader: Reader) -> dict[str, Any]:
    snapshots: list[Snapshot] = []
    for role, path in (("before", pair.before), ("after", pair.after)):
        try:
            snapshots.append(load_snapshot(path, reader))
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) else str(exc)
            return _blank_row(pair.label, "invalid", f"{role}: {detail or type(exc).__name__}")
    return measure_interval(pair.label, snapshots[0], snapshots[1], limits)


def _assert_row(row: Mapping[str, Any]) -> None:
    status, periods, time = row["status"], row["periods"], row["time"]
    assert status in STATUSES, status
    timed = status in TIMED_STATUSES
    values = (periods["elapsed"], periods["throttled"], time["throttled_usec"])
    assert all((value is not None) == timed for value in values), row
    assert (periods["throttled_ratio"] is not None) == (status == "measured")
    assert bool(row["reset_fields"]) == (status == "counter_reset")
    assert (row["error"] is not None) == (status in ("inconsistent", "invalid"))
    assert timed or not row["breaches"]
    if timed:
        assert 0 <= periods["throttled"] <= periods["elapsed"] and time["throttled_usec"] >= 0
        assert (periods["elapsed"] > 0) == (status == "measured")
    assert status != "measured" or 0.0 <= periods["throttled_ratio"] <= 1.0


def summarize(rows: Sequence[Mapping[str, Any]], limits: Limits) -> dict[str, Any]:
    assert 0 < len(rows) <= MAX_INTERVALS
    for row in rows:
        _assert_row(row)
    counts = {status: sum(row["status"] == status for row in rows) for status in STATUSES}
    assert sum(counts.values()) == len(rows)
    measured = [row["periods"] for row in rows if row["status"] == "measured"]
    timed = [row["time"]["throttled_usec"] for row in rows if row["status"] in TIMED_STATUSES]
    elapsed = sum(periods["elapsed"] for periods in measured)
    throttled = sum(periods["throttled"] for periods in measured)
    ratio = round(throttled / elapsed, 6) if elapsed else None
    breaches = sum(len(row["breaches"]) for row in rows)
    unmeasured = len(rows) - counts["measured"] - (0 if limits.require_periods else counts["zero_periods"])
    return {
        "schema": SCHEMA,
        "ok": not (breaches or unmeasured),
        "limits": limits._asdict(),
        "counts": {"intervals": len(rows), **counts},
        "periods": {"intervals": len(measured), "elapsed": elapsed, "throttled": throttled, "throttled_ratio": ratio},
        "time": {"intervals": len(timed), "throttled_usec": sum(timed) if timed else None},
        "breach_count": breaches,
        "intervals": list(rows),
    }


def build_report(pairs: Sequence[Pair], limits: Limits = DEFAULT_LIMITS, reader: Reader = read_bounded) -> dict[str, Any]:
    if not 0 < len(pairs) <= MAX_INTERVALS:
        raise ValueError(f"expected 1 to {MAX_INTERVALS} snapshot pairs, found {len(pairs)}")
    assert len({pair.label for pair in pairs}) == len(pairs)
    assert math.isfinite(limits.max_throttled_ratio) and 0 <= limits.max_throttled_ratio <= 1
    assert limits.max_throttled_usec is None or limits.max_throttled_usec >= 0
    return summarize([_measure_pair(pair, limits, reader) for pair in pairs], limits)


def _show(value: Any) -> str:
    return "n/a" if value is None else str(value)


def _row_text(row: Mapping[str, Any]) -> str:
    quota, periods, time = row["quota"], row["periods"], row["time"]
    limit = "max" if quota["kind"] == "unlimited" else quota["quota_usec"]
    fields = {
        "label": json.dumps(row["label"]),
        "periods": _show(periods["elapsed"]),
        "throttled_periods": _show(periods["throttled"]),
        "throttled_ratio": _show(periods["throttled_ratio"]),
        "throttled_usec": _show(time["throttled_usec"]),
        "usage_usec": _show(time["usage_usec"]),
        "quota": "unknown" if quota["kind"] == "unknown" else f"{limit}/{quota['period_usec']}",
        **{name: ",".join(row[name]) or "none" for name in ("reset_fields", "flags", "breaches")},
    }
    if row["error"] is not None:
        fields["error"] = json.dumps(row["error"])
    return " ".join((row["status"], *(f"{name}={value}" for name, value in fields.items())))


def format_text(report: Mapping[str, Any]) -> str:
    counts, periods, time = report["counts"], report["periods"], report["time"]
    totals = " ".join(f"{name}={counts[name]}" for name in ("intervals", *STATUSES))
    lines = [
        f"cpu throttle report: {totals} breaches={report['breach_count']} ok={report['ok']}",
        f"quota periods: intervals={periods['intervals']} elapsed={periods['elapsed']} throttled={periods['throttled']} throttled_ratio={_show(periods['throttled_ratio'])}",
        f"throttled time: intervals={time['intervals']} throttled_usec={_show(time['throttled_usec'])}",
    ]
    return "\n".join((*lines, *(_row_text(row) for row in report["intervals"]))) + "\n"


def _pairs_from_args(args: argparse.Namespace) -> list[Pair]:
    explicit = args.before is not None or args.after is not None
    if explicit and (args.before is None or args.after is None):
        raise ValueError("--before and --after must be given together")
    if explicit == (args.root is not None):
        raise ValueError("give either a root directory or --before with --after")
    if explicit:
        return [Pair(args.label, args.before, args.after)]
    return discover_pairs(args.root, args.before_name, args.after_name)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    limits = Limits(args.max_throttled_ratio, args.max_throttled_usec, args.require_periods)
    try:
        report = build_report(_pairs_from_args(args), limits)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


_SIM_COUNTERS = ("usage_usec", "user_usec", "system_usec", "nr_periods", "nr_throttled", "throttled_usec", "nr_bursts", "burst_usec")
_SIM_PERIOD = 100_000
_DST_SEEDS = (0, 1, 7, 20261207)
_DST_STATUS = {
    "measured": "measured", "requota": "measured", "plain_files": "measured", "carryover": "measured",
    "idle": "zero_periods", "unlimited": "zero_periods", "slack": "zero_periods",
    "reset": "counter_reset", "partial_reset": "counter_reset", "inconsistent": "inconsistent",
}
_DST_STILL = ("carryover", "idle", "unlimited", "slack", "reset", "inconsistent")
_DST_INVALID = ("truncated", "garbage", "duplicate", "missing_key", "oversize", "non_ascii", "bad_quota", "missing_after", "missing_stat", "symlink")
_DST_KINDS = (*_DST_STATUS, *_DST_INVALID)
_DST_GARBAGE = ("nr_periods -5\n", "nr_periods 1.5\n", "nr_periods 1 2\n", "nr_periods\n", "\n", " 5\n", "nr_periods\t5\n", f"x {MAX_COUNTER + 1}\n", "x " + "9" * 21 + "\n")
_DST_BAD_QUOTAS = ("", "max\n", "0 100000\n", "50000 0\n", "abc 100000\n", "1 2 3\n", "50000 100000", "-1 100000\n")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _stat_text(counters: Mapping[str, int]) -> str:
    return "".join(f"{name} {value}\n" for name, value in counters.items())


def _sim_advance(rng: random.Random, start: Mapping[str, int], quota: int, ticks: int) -> dict[str, int]:
    assert 0 <= ticks <= 1024 and 0 < quota < _SIM_PERIOD
    counters = dict(start)
    for _ in range(ticks):
        demand = rng.randrange(2 * quota)
        counters["nr_periods"] += 1
        counters["usage_usec"] += min(demand, quota)
        if demand > quota:
            counters["nr_throttled"] += 1
            counters["throttled_usec"] += rng.randrange(1, _SIM_PERIOD)
    return counters


def _dst_counters(rng: random.Random, kind: str) -> tuple[dict[str, int], dict[str, int], int]:
    quota = rng.randrange(20_000, 80_000)
    zero = dict.fromkeys(_SIM_COUNTERS, 0)
    before = _sim_advance(rng, zero, quota, rng.randrange(1, 40))
    if kind == "reset":
        return before, zero, quota
    after = dict(before) if kind in _DST_STILL else _sim_advance(rng, before, quota, rng.randrange(1, 40))
    bumps = {
        "unlimited": {"usage_usec": rng.randrange(1, 10**6)},
        "slack": {"throttled_usec": rng.randrange(1, _SIM_PERIOD)},
        "carryover": {"nr_periods": rng.randrange(1, 9), "throttled_usec": rng.randrange(1, _SIM_PERIOD)},
        "partial_reset": {"nr_periods": before["nr_periods"] - after["nr_periods"] - 1},
        "inconsistent": {"nr_periods": 1, "nr_throttled": 2},
    }
    for name, bump in bumps.get(kind, {}).items():
        after[name] += bump
    return before, after, quota


def _dst_fault_text(rng: random.Random, kind: str, text: str) -> str:
    if kind == "truncated":
        return text[: rng.randrange(text.index("\nnr_bursts"))]
    if kind == "garbage":
        return rng.choice(_DST_GARBAGE) + text
    if kind == "duplicate":
        return text + "nr_throttled 0\n"
    if kind == "missing_key":
        drop = rng.choice(REQUIRED_COUNTERS) + " "
        return "".join(line for line in text.splitlines(keepends=True) if not line.startswith(drop))
    if kind == "oversize":
        return text + "0" * MAX_SNAPSHOT_BYTES
    return text.replace("usage_usec", "usage_\xb5sec", 1) if kind == "non_ascii" else text


def _dst_write(tree: Path, rng: random.Random, kind: str, index: int) -> tuple[dict[str, int], dict[str, int]]:
    before, after, quota = _dst_counters(rng, kind)
    base = tree / f"job-{index:02d}" / kind
    base.mkdir(parents=True, exist_ok=True)
    quotas = {"unlimited": f"max {_SIM_PERIOD}\n", "bad_quota": rng.choice(_DST_BAD_QUOTAS)}
    quota_text = quotas.get(kind, f"{quota} {_SIM_PERIOD}\n")
    texts = {"before": _stat_text(before), "after": _dst_fault_text(rng, kind, _stat_text(after))}
    for role, text in texts.items():
        target = base / role
        if kind == "plain_files":
            target.write_bytes(text.encode("latin-1"))
        elif kind == "symlink" and role == "after":
            if not target.is_symlink():
                target.symlink_to("before", target_is_directory=True)
        elif not (kind == "missing_after" and role == "after"):
            target.mkdir(exist_ok=True)
            if not (kind == "missing_stat" and role == "after"):
                (target / STAT_FILE).write_bytes(text.encode("latin-1"))
            requota = kind == "requota" and role == "before"
            (target / QUOTA_FILE).write_text(f"max {_SIM_PERIOD}\n" if requota else quota_text, encoding="ascii")
    return before, after


def _dst_check_row(row: Mapping[str, Any], kind: str, before: Mapping[str, int], after: Mapping[str, int]) -> None:
    status = _DST_STATUS.get(kind, "invalid")
    assert row["status"] == status, (kind, row)
    if status in TIMED_STATUSES:
        assert row["periods"]["elapsed"] == after["nr_periods"] - before["nr_periods"]
        assert row["periods"]["throttled"] == after["nr_throttled"] - before["nr_throttled"]
        assert row["time"]["throttled_usec"] == after["throttled_usec"] - before["throttled_usec"]
        assert row["time"]["usage_usec"] == after["usage_usec"] - before["usage_usec"]
    carried = "throttled_time_without_throttled_period" in row["flags"]
    assert carried == (kind in ("slack", "carryover")), (kind, row)
    assert ("quota_changed" in row["flags"]) == (kind == "requota")
    quota_kind = "unknown" if status == "invalid" or kind == "plain_files" else "limited"
    assert row["quota"]["kind"] == ("unlimited" if kind == "unlimited" else quota_kind)
    assert kind != "slack" or (row["periods"]["elapsed"] == 0 and row["time"]["throttled_usec"] > 0)
    assert status != "counter_reset" or "nr_periods" in row["reset_fields"]
    assert status != "invalid" or row["error"].startswith(("before: ", "after: ")), row


def _dst_tree(tree: Path, seed: int) -> dict[str, tuple[str, dict[str, int], dict[str, int]]]:
    rng = random.Random(seed)
    kinds = list(_DST_KINDS)
    rng.shuffle(kinds)
    return {f"job-{index:02d}/{kind}": (kind, *_dst_write(tree, rng, kind, index)) for index, kind in enumerate(kinds)}


def _dst_seed(root: Path, seed: int) -> None:
    cases = _dst_tree(root / f"seed-{seed}", seed)
    report = build_report(discover_pairs(root / f"seed-{seed}"))
    assert [row["label"] for row in report["intervals"]] == sorted(cases)
    for row in report["intervals"]:
        _dst_check_row(row, *cases[row["label"]])
    counts = report["counts"]
    assert not report["ok"] and counts["invalid"] == len(_DST_INVALID)
    assert (counts["measured"], counts["zero_periods"], counts["counter_reset"], counts["inconsistent"]) == (4, 3, 2, 1)
    _dst_tree(root / f"seed-{seed}-twin", seed)
    assert canon(build_report(discover_pairs(root / f"seed-{seed}-twin"))) == canon(report)


def _faulty_reader(fail_at: int, torn: bool, rng: random.Random) -> Reader:
    calls = count()

    def reader(path: Path) -> str:
        text = read_bounded(path)
        if next(calls) != fail_at:
            return text
        if torn:
            return text[: rng.randrange(len(text))]
        raise OSError(errno.EIO, "injected read fault")

    return reader


def _dst_reader_faults(root: Path) -> None:
    rng = random.Random(4242)
    for index in range(3):
        _dst_write(root / "reader-faults", rng, "measured", index)
    pairs = discover_pairs(root / "reader-faults")
    clean = build_report(pairs)
    assert clean["counts"]["measured"] == 3
    for fail_at in range(12):
        for torn in (False, True):
            report = build_report(pairs, reader=_faulty_reader(fail_at, torn, rng))
            hit = fail_at // 4
            for index, row in enumerate(report["intervals"]):
                same = row == clean["intervals"][index]
                assert same or (index == hit and row["status"] == "invalid"), (fail_at, torn, row)
            if not torn:
                assert report["intervals"][hit]["error"].endswith(": injected read fault")
                assert report["counts"]["invalid"] == 1 and not report["ok"]


def _dst_limits() -> None:
    before = Snapshot({"nr_periods": 100, "nr_throttled": 10, "throttled_usec": 5000}, "limited", 50_000, 100_000)
    after = before._replace(counters={"nr_periods": 200, "nr_throttled": 60, "throttled_usec": 9000})
    row = measure_interval("x", before, after, DEFAULT_LIMITS)
    assert row["periods"] == {"elapsed": 100, "throttled": 50, "throttled_ratio": 0.5}
    assert row["time"] == {"throttled_usec": 4000, "usage_usec": None, "throttled_usec_per_throttled_period": 80.0}
    assert row["breaches"] == ["throttled_period_ratio"]
    assert measure_interval("x", before, after, Limits(0.5, 4000))["breaches"] == []
    assert measure_interval("x", before, after, Limits(0.49, 3999))["breaches"] == ["throttled_period_ratio", "throttled_usec"]
    idle = [measure_interval("x", after, after, DEFAULT_LIMITS)]
    assert idle[0]["status"] == "zero_periods" and idle[0]["periods"]["throttled_ratio"] is None
    summary = summarize(idle, DEFAULT_LIMITS)
    assert summary["ok"] and summary["periods"]["throttled_ratio"] is None
    assert summary["time"] == {"intervals": 1, "throttled_usec": 0}
    assert not summarize(idle, Limits(require_periods=True))["ok"]
    reset = summarize([measure_interval("x", after, before, DEFAULT_LIMITS)], DEFAULT_LIMITS)
    assert not reset["ok"] and reset["time"]["throttled_usec"] is None
    assert reset["intervals"][0]["reset_fields"] == list(REQUIRED_COUNTERS)


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and "--max-throttled-ratio" in output and "--strict" in output
    tree = root / "cli"
    rng = random.Random(99)
    _dst_write(tree, rng, "carryover", 0)
    _dst_write(tree, rng, "unlimited", 1)
    code, output, errors = _capture(lambda: main((str(tree), "--strict", "--json")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert report["ok"] and report["counts"]["measured"] == report["counts"]["zero_periods"] == 1
    target = root / "out" / "nested" / "report.json"
    code, again, _ = _capture(lambda: main((str(tree), "--strict", "--json", "--out", str(target))))
    assert code == 0 and again == output == target.read_text(encoding="utf-8")
    code, text, _ = _capture(lambda: main((str(tree), "--strict")))
    assert code == 0 and "\nzero_periods label=" in text and "throttled_ratio=n/a" in text
    for extra in (("--require-periods",), ("--max-throttled-usec", "0")):
        code, _, errors = _capture(lambda extra=extra: main((str(tree), "--strict", *extra)))
        assert code == 1 and errors == "", extra
        assert _capture(lambda extra=extra: main((str(tree), *extra)))[0] == 0, extra
    pair = tree / "job-00" / "carryover"
    manual = ("--before", str(pair / "before" / STAT_FILE), "--after", str(pair / "after"), "--label", "manual")
    code, output, _ = _capture(lambda: main((*manual, "--json", "--strict")))
    row = json.loads(output)["intervals"][0]
    assert code == 0 and row["label"] == "manual" and row["status"] == "measured"
    renamed = root / "renamed" / "run"
    renamed.mkdir(parents=True, exist_ok=True)
    for name, role in (("start", "before"), ("end", "after")):
        (renamed / name).write_bytes((pair / role / STAT_FILE).read_bytes())
    names = (str(renamed.parent), "--before-name", "start", "--after-name", "end", "--json")
    code, output, _ = _capture(lambda: main(names))
    assert code == 0 and json.loads(output)["intervals"][0]["periods"] == row["periods"]
    faulty = str(root / f"seed-{_DST_SEEDS[0]}")
    code, text, errors = _capture(lambda: main((faulty, "--strict")))
    assert code == 1 and errors == "" and "\ncounter_reset label=" in text and "reset_fields=nr_periods" in text
    assert _capture(lambda: main((faulty,)))[0] == 0


def _dst_usage(root: Path) -> None:
    empty = root / "empty"
    empty.mkdir(exist_ok=True)
    tree = str(root / "cli")
    cases = (
        (), (tree, "--before", tree, "--after", tree), ("--before", tree), ("--after", tree),
        (str(root / "absent"),), (str(empty),), (tree, "--out", str(empty)),
        (tree, "--before-name", "same", "--after-name", "same"), (tree, "--before-name", "a/b"),
        *((tree, "--max-throttled-ratio", value) for value in ("nan", "inf", "-0.1", "1.1", "x")),
        *((tree, "--max-throttled-usec", value) for value in ("-1", "1.5", "x", "9" * 21)),
    )
    for argv in cases:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in _DST_SEEDS:
        _dst_seed(root, seed)
    _dst_reader_faults(root)
    _dst_limits()
    _dst_cli(root)
    _dst_usage(root)


if __name__ == "__main__":
    raise SystemExit(main())

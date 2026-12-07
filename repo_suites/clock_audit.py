from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import GENESIS, MAX_ROWS, canon, entry_hash, make_row, read_chain

SCHEMA = 1
DEFAULT_MAX_SKEW_MS = 1000.0
DEFAULT_TOLERANCE_MS = 0.0
DEFAULT_MAX_GAP_S = 3600.0
MAX_OPTION_VALUE = 1e9
MAX_RUNS = 512
MAX_CHILDREN = 4096
MAX_SOURCES = 128
MAX_FINDINGS = 64
MAX_TS = 1e11
HUB = "<hub>"
KINDS = ("bad_ts", "chain", "empty", "gap", "regression", "seat_regression", "skew", "too_many_sources")
DST_SEEDS = (3, 17, 101, 2026)
DST_SKEWS_MS = (1500, 2000, 2500)
MAX_SIM_STEP_MS = 250


@dataclass(frozen=True)
class Limits:
    max_skew_ms: float = DEFAULT_MAX_SKEW_MS
    tolerance_ms: float = DEFAULT_TOLERANCE_MS
    max_gap_ms: float = DEFAULT_MAX_GAP_S * 1000.0

    def __post_init__(self) -> None:
        for value in (self.max_skew_ms, self.tolerance_ms, self.max_gap_ms):
            assert math.isfinite(value) and value >= 0, value


@dataclass
class _Scan:
    limits: Limits
    findings: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(KINDS, 0))
    last_ts: float | None = None
    source_last: dict[str, float] = field(default_factory=dict)
    source_max: dict[str, float] = field(default_factory=dict)
    pair_skew: dict[tuple[str, str], float] = field(default_factory=dict)
    max_regression_ms: float = 0.0
    max_gap_ms: float = 0.0

    def flag(self, kind: str, seq: int | None, source: str | None, value_ms: float | None) -> None:
        assert kind in self.counts
        self.counts[kind] += 1
        if len(self.findings) < MAX_FINDINGS:
            self.findings.append({"kind": kind, "seq": seq, "source": source, "ms": value_ms})


def _option_value(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number") from exc
    if not math.isfinite(value) or not 0 <= value <= MAX_OPTION_VALUE:
        raise argparse.ArgumentTypeError(f"must be a finite number in [0, {MAX_OPTION_VALUE:g}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.clock_audit",
        description="Verify event timestamp monotonicity and cross-seat clock skew bounds.",
    )
    parser.add_argument("target", type=Path, help="run directory or directory of runs")
    parser.add_argument("--max-skew-ms", type=_option_value, default=DEFAULT_MAX_SKEW_MS,
                        help="largest allowed clock lag between two seats")
    parser.add_argument("--tolerance-ms", type=_option_value, default=DEFAULT_TOLERANCE_MS,
                        help="backward step allowed before a regression is reported")
    parser.add_argument("--max-gap-s", type=_option_value, default=DEFAULT_MAX_GAP_S,
                        help="largest allowed forward jump between consecutive events")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _valid_ts(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    stamp = float(value)
    if not math.isfinite(stamp) or not 0 <= stamp < MAX_TS:
        return None
    return stamp


def _ms(delta: float) -> float:
    return round(delta * 1000.0, 3)


def _observe_skew(scan: _Scan, source: str, stamp: float) -> None:
    assert len(scan.source_max) <= MAX_SOURCES
    for other, peak in scan.source_max.items():
        if other != source and peak > stamp:
            first, second = sorted((other, source))
            key = (first, second)
            scan.pair_skew[key] = max(scan.pair_skew.get(key, 0.0), _ms(peak - stamp))


def _observe(scan: _Scan, seq: int, source: str, stamp: float) -> None:
    tolerance = scan.limits.tolerance_ms
    if source not in scan.source_max and len(scan.source_max) >= MAX_SOURCES:
        scan.flag("too_many_sources", seq, source, None)
        return
    if scan.last_ts is not None:
        delta = _ms(stamp - scan.last_ts)
        if delta < -tolerance:
            scan.flag("regression", seq, source, -delta)
        if delta > scan.limits.max_gap_ms:
            scan.flag("gap", seq, source, delta)
        scan.max_regression_ms = max(scan.max_regression_ms, -delta)
        scan.max_gap_ms = max(scan.max_gap_ms, delta)
    previous = scan.source_last.get(source)
    if previous is not None and _ms(stamp - previous) < -tolerance:
        scan.flag("seat_regression", seq, source, _ms(previous - stamp))
    _observe_skew(scan, source, stamp)
    scan.last_ts = stamp
    scan.source_last[source] = stamp
    scan.source_max[source] = max(scan.source_max.get(source, stamp), stamp)


def audit_rows(rows: Sequence[Mapping[str, Any]], chain_error: str, limits: Limits) -> dict[str, Any]:
    assert len(rows) <= MAX_ROWS
    scan = _Scan(limits)
    for row in rows:
        source = HUB if row["seat"] is None else str(row["seat"])
        stamp = _valid_ts(row["ts"])
        if stamp is None:
            scan.flag("bad_ts", row["seq"], source, None)
        else:
            _observe(scan, row["seq"], source, stamp)
    if chain_error:
        scan.flag("chain", len(rows) + 1, None, None)
    elif not rows:
        scan.flag("empty", None, None, None)
    ranked = sorted(scan.pair_skew.items(), key=lambda item: (-item[1], item[0]))
    for (first, second), value in ranked:
        if value > limits.max_skew_ms:
            scan.flag("skew", None, f"{first}|{second}", value)
    total = sum(scan.counts.values())
    assert total >= len(scan.findings)
    return {
        "ok": total == 0,
        "rows": len(rows),
        "chain_error": chain_error,
        "sources": sorted(scan.source_max),
        "counts": dict(scan.counts),
        "finding_total": total,
        "findings": scan.findings,
        "max_regression_ms": scan.max_regression_ms,
        "max_gap_ms": scan.max_gap_ms,
        "max_skew_ms": ranked[0][1] if ranked else 0.0,
        "skew_pairs": [{"a": a, "b": b, "skew_ms": value} for (a, b), value in ranked[:MAX_FINDINGS]],
    }


def discover_runs(target: Path) -> list[Path]:
    assert isinstance(target, Path)
    if not target.exists():
        raise ValueError(f"missing path: {target}")
    if (target / "events.jsonl").is_file():
        return [target]
    if not target.is_dir():
        raise ValueError(f"not a run or directory: {target}")
    children = sorted(target.iterdir())
    if len(children) > MAX_CHILDREN:
        raise ValueError(f"too many entries under {target}")
    runs = [
        child for child in children
        if child.is_dir() and not child.is_symlink() and (child / "events.jsonl").is_file()
    ]
    if not runs:
        raise ValueError(f"no events.jsonl runs found under {target}")
    if len(runs) > MAX_RUNS:
        raise ValueError(f"more than {MAX_RUNS} runs under {target}")
    return runs


def _read_rows(path: Path) -> tuple[list[dict[str, Any]], str]:
    try:
        return read_chain(path)
    except ValueError:
        return [], "unreadable value"


def audit_path(target: Path, limits: Limits) -> dict[str, Any]:
    runs = discover_runs(target)
    reports: list[dict[str, Any]] = []
    for run_dir in runs:
        rows, error = _read_rows(run_dir / "events.jsonl")
        reports.append({"run": run_dir.name, **audit_rows(rows, error, limits)})
    total = sum(report["finding_total"] for report in reports)
    return {
        "schema": SCHEMA,
        "ok": total == 0,
        "runs_checked": len(reports),
        "finding_total": total,
        "limits": {
            "max_skew_ms": limits.max_skew_ms,
            "tolerance_ms": limits.tolerance_ms,
            "max_gap_ms": limits.max_gap_ms,
        },
        "runs": reports,
    }


def format_text(report: Mapping[str, Any]) -> str:
    limits = report["limits"]
    lines = [
        f"clock_audit ok={report['ok']} runs={report['runs_checked']} findings={report['finding_total']} "
        f"max_skew_ms={limits['max_skew_ms']} tolerance_ms={limits['tolerance_ms']} "
        f"max_gap_ms={limits['max_gap_ms']}"
    ]
    for run in report["runs"]:
        status = "PASS" if run["ok"] else "FAIL"
        lines.append(
            f"{status} run={run['run']} rows={run['rows']} sources={','.join(run['sources']) or 'none'} "
            f"max_regression_ms={run['max_regression_ms']} max_gap_ms={run['max_gap_ms']} "
            f"max_skew_ms={run['max_skew_ms']} findings={run['finding_total']} "
            f"chain={run['chain_error'] or 'ok'}"
        )
        for finding in run["findings"]:
            lines.append(
                f"  kind={finding['kind']} seq={finding['seq']} source={finding['source']} ms={finding['ms']}"
            )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    limits = Limits(args.max_skew_ms, args.tolerance_ms, args.max_gap_s * 1000.0)
    try:
        report = audit_path(args.target, limits)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _sim_rows(rng: random.Random, offsets: Mapping[str, int], count: int) -> list[dict[str, Any]]:
    assert 4 <= count <= 512 and len(offsets) >= 2
    seats = sorted(offsets)
    plan: list[str | None] = [None, seats[0], seats[1], *(rng.choice(seats) for _ in range(count - 4)), None]
    assert len(plan) == count
    clock_ms = 1_000_000
    rows: list[dict[str, Any]] = []
    prev = GENESIS
    for seq, seat in enumerate(plan, 1):
        clock_ms += rng.randint(1, MAX_SIM_STEP_MS)
        stamp = (clock_ms + (0 if seat is None else offsets[seat])) / 1000.0
        kind = "world_started" if seq == 1 else "world_closed" if seq == count else "push"
        row = make_row(prev, seq, stamp, kind, seat, {"n": seq})
        rows.append(row)
        prev = row["entry_hash"]
    return rows


def _raw_rows(specs: Sequence[tuple[Any, str | None]]) -> list[dict[str, Any]]:
    assert 0 < len(specs) <= 64
    rows: list[dict[str, Any]] = []
    prev = GENESIS
    for seq, (stamp, seat) in enumerate(specs, 1):
        row: dict[str, Any] = {"seq": seq, "ts": stamp, "kind": "push", "seat": seat, "data": {}, "prev_hash": prev}
        row["entry_hash"] = entry_hash(row)
        rows.append(row)
        prev = row["entry_hash"]
    return rows


def _write_run(directory: Path, rows: Sequence[Mapping[str, Any]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "events.jsonl"
    path.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _dst_happy(root: Path) -> None:
    offsets = {"alpha": 0, "beta": 0, "gamma": 0}
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        rows = _sim_rows(rng, offsets, rng.randint(40, 120))
        report = audit_rows(rows, "", Limits())
        assert report["ok"] and report["finding_total"] == 0 and report["rows"] == len(rows)
        assert report["sources"] == [HUB, "alpha", "beta", "gamma"]
        assert report["max_regression_ms"] == 0.0 and report["max_skew_ms"] == 0.0
        assert 0 < report["max_gap_ms"] <= MAX_SIM_STEP_MS
        _write_run(root / "happy" / f"seed-{seed}", rows)
    first = audit_path(root / "happy", Limits())
    second = audit_path(root / "happy", Limits())
    assert canon(first) == canon(second)
    assert first["ok"] and first["runs_checked"] == len(DST_SEEDS)


def _dst_skew(root: Path) -> None:
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        skew = rng.choice(DST_SKEWS_MS)
        rows = _sim_rows(rng, {"alpha": 0, "beta": -skew, "gamma": 0}, rng.randint(40, 120))
        report = audit_rows(rows, "", Limits())
        pairs = {(pair["a"], pair["b"]): pair["skew_ms"] for pair in report["skew_pairs"]}
        assert skew - MAX_SIM_STEP_MS <= pairs[("alpha", "beta")] <= skew + 0.002
        assert all(value <= skew + 0.002 for value in pairs.values())
        assert all(pair[0] == "beta" or pair[1] == "beta" for pair in pairs)
        assert report["counts"]["skew"] >= 1 and report["counts"]["regression"] >= 1
        assert report["counts"]["seat_regression"] == 0 and not report["ok"]
        relaxed = audit_rows(rows, "", Limits(max_skew_ms=skew, tolerance_ms=skew))
        assert relaxed["ok"] and relaxed["max_skew_ms"] == report["max_skew_ms"]
        _write_run(root / "skew" / f"seed-{seed}", rows)
    on_disk = audit_path(root / "skew", Limits())
    assert not on_disk["ok"] and on_disk["runs_checked"] == len(DST_SEEDS)


def _dst_exact_faults() -> None:
    rows = _raw_rows(((10.0, None), (10.5, "a"), (10.2, "a"), (11.0, "b"), (5000.0, "b")))
    report = audit_rows(rows, "", Limits())
    assert report["findings"] == [
        {"kind": "regression", "seq": 3, "source": "a", "ms": 300.0},
        {"kind": "seat_regression", "seq": 3, "source": "a", "ms": 300.0},
        {"kind": "gap", "seq": 5, "source": "b", "ms": 4989000.0},
    ]
    assert report["max_regression_ms"] == 300.0 and report["skew_pairs"] == []
    assert audit_rows(rows, "", Limits(tolerance_ms=300.0))["counts"]["gap"] == 1
    assert audit_rows(rows, "", Limits(tolerance_ms=300.0, max_gap_ms=5_000_000.0))["ok"]
    rows = _raw_rows(((10.0, None), (12.0, "a"), (11.25, "b"), (12.5, "a"), (12.6, "b")))
    report = audit_rows(rows, "", Limits())
    assert report["skew_pairs"] == [{"a": "a", "b": "b", "skew_ms": 750.0}]
    assert report["counts"]["regression"] == 1 and report["counts"]["skew"] == 0
    report = audit_rows(rows, "", Limits(max_skew_ms=500.0, tolerance_ms=1000.0))
    assert report["findings"] == [{"kind": "skew", "seq": None, "source": "a|b", "ms": 750.0}]
    rows = _raw_rows(((10.0, None), ("soon", "a"), (True, "b"), (-1.0, "b"), (11.0, "a")))
    report = audit_rows(rows, "", Limits())
    assert report["counts"]["bad_ts"] == 3 and report["finding_total"] == 3
    assert report["sources"] == [HUB, "a"]


def _dst_disk_faults(root: Path) -> None:
    rows = _sim_rows(random.Random(DST_SEEDS[0]), {"alpha": 0, "beta": 0}, 12)
    lines = [canon(row) for row in rows]
    lines[2] = lines[2].replace('"kind":"push"', '"kind":"pull"')
    assert lines[2] != canon(rows[2])
    _write_run(root / "faults" / "tamper", []).write_text("\n".join(lines) + "\n", encoding="utf-8")
    bad = {**rows[1], "ts": math.nan}
    text = canon(rows[0]) + "\n" + json.dumps(bad, sort_keys=True, separators=(",", ":")) + "\n"
    _write_run(root / "faults" / "nan", []).write_text(text, encoding="utf-8")
    _write_run(root / "faults" / "empty", [])
    report = audit_path(root / "faults", Limits())
    by_run = {run["run"]: run for run in report["runs"]}
    assert list(by_run) == ["empty", "nan", "tamper"] and not report["ok"]
    assert by_run["empty"]["counts"]["empty"] == 1 and by_run["empty"]["finding_total"] == 1
    assert by_run["nan"]["chain_error"] == "unreadable value" and by_run["nan"]["rows"] == 0
    assert by_run["tamper"]["chain_error"] == "line 3" and by_run["tamper"]["rows"] == 2
    assert by_run["tamper"]["findings"] == [{"kind": "chain", "seq": 3, "source": None, "ms": None}]
    single = audit_path(root / "faults" / "tamper", Limits())
    assert single["runs_checked"] == 1 and single["runs"][0]["run"] == "tamper"


def _dst_cli_errors(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and "--max-skew-ms" in output and "--strict" in output
    for option in ("--max-skew-ms", "--tolerance-ms", "--max-gap-s"):
        for value in ("-1", "nan", "inf", "x", "1e10"):
            code, output, errors = _capture(
                lambda option=option, value=value: main((str(root / "happy"), option, value))
            )
            assert code == 2 and output == "" and "error:" in errors
    for argv in ((), (str(root / "absent"),), (str(root / "happy" / f"seed-{DST_SEEDS[0]}" / "events.jsonl"),)):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    (root / "bare").mkdir(exist_ok=True)
    code, output, errors = _capture(lambda: main((str(root / "bare"),)))
    assert code == 2 and output == "" and "no events.jsonl" in errors


def _dst_cli(root: Path) -> None:
    target = root / "nested" / "clock.json"
    happy = (str(root / "happy"), "--json", "--strict")
    code, output, errors = _capture(lambda: main((*happy, "--out", str(target))))
    assert code == 0 and errors == ""
    assert output == canon(json.loads(output)) + "\n" == target.read_text(encoding="utf-8")
    assert json.loads(output) == audit_path(root / "happy", Limits())
    code, output, errors = _capture(lambda: main((str(root / "skew"), "--strict")))
    assert code == 1 and errors == "" and output.startswith("clock_audit ok=False")
    assert "FAIL run=seed-" in output and "kind=skew" in output
    code, output, _ = _capture(lambda: main((str(root / "skew"), "--json")))
    assert code == 0 and not json.loads(output)["ok"]
    relaxed = (str(root / "skew"), "--strict", "--max-skew-ms", "2500", "--tolerance-ms", "2500", "--max-gap-s", "10")
    code, output, errors = _capture(lambda: main(relaxed))
    assert code == 0 and errors == "" and "PASS run=seed-" in output and "FAIL" not in output
    code, output, _ = _capture(lambda: main((str(root / "skew"), "--strict", "--max-gap-s", "0.001", "--max-skew-ms", "1e9",
                                             "--tolerance-ms", "1e9")))
    assert code == 1 and "kind=gap" in output
    _dst_cli_errors(root)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_happy(root)
    _dst_skew(root)
    _dst_exact_faults()
    _dst_disk_faults(root)
    _dst_cli(root)
    args = build_parser().parse_args((str(root),))
    assert args.target == root and args.out is None and not args.strict and not args.json
    assert args.max_skew_ms == DEFAULT_MAX_SKEW_MS and args.tolerance_ms == DEFAULT_TOLERANCE_MS
    assert args.max_gap_s == DEFAULT_MAX_GAP_S
    assert Limits().max_gap_ms == DEFAULT_MAX_GAP_S * 1000.0


if __name__ == "__main__":
    raise SystemExit(main())

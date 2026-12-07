from __future__ import annotations

import argparse
import json
import math
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA = 1
MAX_TASKS, MAX_NAME, MAX_TASK_NAME, MAX_INPUT_BYTES = 1_024, 128, 256, 1 << 20
MAX_BETA_ITER, BETA_EPS, FPMIN, DEFAULT_ALPHA = 200, 3e-14, 1e-300, 0.05
PROTOCOL_KEYS = frozenset(("reference", "candidate", "margin", "alpha", "margin_declared_at"))
ROUTE_KEYS = frozenset(("name", "outcomes"))
OUTCOME_KEYS = frozenset(("task", "outcome", "cost_usd", "finished_at"))
ASSUMPTIONS = (
    "a higher outcome is better; each paired difference is candidate minus reference",
    "non-inferiority uses the two-sided (1-alpha) Student-t interval and requires its lower bound to be strictly above -margin",
    "margin and alpha come from the declaration and must be timestamped at or before every run finish",
    "a task present on either route without one outcome on both routes blocks the claim",
    "the candidate is cheaper only when its mean paired cost is strictly below the reference mean paired cost",
)


class Outcome(NamedTuple):
    task: str
    value: float
    cost: float
    finished_at: float


class Route(NamedTuple):
    name: str
    outcomes: tuple[Outcome, ...]


class Protocol(NamedTuple):
    reference: Route
    candidate: Route
    margin: float
    alpha: float
    margin_declared_at: float


class Pair(NamedTuple):
    task: str
    difference: float
    reference_cost: float
    candidate_cost: float


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.noninferiority_check",
        description="Decide whether a cheaper route is non-inferior on paired per-task outcomes within a declared margin.",
        epilog="The claim is refused when the t interval meets or crosses -margin, any task is unpaired, or the margin was declared after a run finished.",
    )
    parser.add_argument("--input", required=True, type=Path, help="declaration JSON for both routes")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the non-inferiority claim holds")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _finite(value: Any, field: str, *, low: float | None = None, positive: bool = False) -> float:
    if isinstance(value, bool) or type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number")
    number = float(value)
    if positive and number <= 0.0:
        raise ValueError(f"{field} must be positive")
    if low is not None and number < low:
        raise ValueError(f"{field} must be at least {low}")
    return number


def _label(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{field} must be a non-empty name of at most {limit} characters")
    return value


def _timestamp(value: Any, field: str) -> float:
    if not isinstance(value, str):
        return _finite(value, field)
    text = value.strip()
    if not text or len(text) > 64:
        raise ValueError(f"{field} must be a timezone-aware timestamp")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} must be a timezone-aware timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must be a timezone-aware timestamp")
    return parsed.timestamp()


def _object(raw: Any, field: str, keys: frozenset[str]) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != keys:
        expected = ", ".join(sorted(keys))
        raise ValueError(f"{field} must be an object with keys {expected}")
    return raw


def _one_outcome(raw: Any, field: str) -> Outcome:
    body = _object(raw, field, OUTCOME_KEYS)
    return Outcome(
        _label(body["task"], f"{field} task", MAX_TASK_NAME),
        _finite(body["outcome"], f"{field} outcome"),
        _finite(body["cost_usd"], f"{field} cost_usd", low=0.0),
        _timestamp(body["finished_at"], f"{field} finished_at"),
    )


def _outcomes(raw: Any, label: str) -> tuple[Outcome, ...]:
    if not isinstance(raw, list) or len(raw) > MAX_TASKS:
        raise ValueError(f"{label} outcomes must be a list of at most {MAX_TASKS}")
    rows: list[Outcome] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        row = _one_outcome(item, f"{label} outcome {index}")
        if row.task in seen:
            raise ValueError(f"{label} repeats task {row.task}")
        seen.add(row.task)
        rows.append(row)
    assert len(rows) == len(seen) <= MAX_TASKS
    return tuple(rows)


def _route(raw: Any, label: str) -> Route:
    body = _object(raw, label, ROUTE_KEYS)
    return Route(_label(body["name"], f"{label} name", MAX_NAME), _outcomes(body["outcomes"], label))


def parse_protocol(raw: Any) -> Protocol:
    body = _object(raw, "protocol", PROTOCOL_KEYS)
    reference = _route(body["reference"], "reference")
    candidate = _route(body["candidate"], "candidate")
    if reference.name == candidate.name:
        raise ValueError("reference and candidate must be different routes")
    alpha = _finite(body["alpha"], "alpha")
    if not 0.0 < alpha < 0.5:
        raise ValueError("alpha must be a finite number in (0, 0.5)")
    return Protocol(
        reference, candidate, _finite(body["margin"], "margin", positive=True), alpha,
        _timestamp(body["margin_declared_at"], "margin_declared_at"),
    )


def load_protocol(path: Path) -> Protocol:
    assert isinstance(path, Path)
    if not path.is_file():
        raise ValueError(f"protocol is not a file: {path}")
    size = path.stat().st_size
    if not 0 < size <= MAX_INPUT_BYTES:
        raise ValueError(f"protocol size {size} is outside 1..{MAX_INPUT_BYTES} bytes")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"protocol is not JSON: {exc}") from exc
    except UnicodeError as exc:
        raise ValueError(f"protocol is not UTF-8: {exc}") from exc
    return parse_protocol(raw)


def _beta_step(aa: float, d: float, c: float, h: float) -> tuple[float, float, float]:
    d = 1.0 + aa * d
    if abs(d) < FPMIN:
        d = FPMIN
    c = 1.0 + aa / c
    if abs(c) < FPMIN:
        c = FPMIN
    d = 1.0 / d
    return d, c, h * d * c


def _betacf(a: float, b: float, x: float) -> float:
    assert a > 0.0 and b > 0.0 and 0.0 < x < 1.0
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < FPMIN:
        d = FPMIN
    d = 1.0 / d
    h = d
    for m in range(1, MAX_BETA_ITER + 1):
        m2 = 2 * m
        terms = (
            m * (b - m) * x / ((qam + m2) * (a + m2)),
            -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2)),
        )
        for aa in terms:
            previous = h
            d, c, h = _beta_step(aa, d, c, h)
            if previous and abs(h / previous - 1.0) < BETA_EPS:
                return h
    raise ValueError("incomplete beta did not converge")


def _betai(a: float, b: float, x: float) -> float:
    assert a > 0.0 and b > 0.0 and 0.0 <= x <= 1.0
    if x == 0.0 or x == 1.0:
        return x
    ln_beta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(ln_beta + a * math.log(x) + b * math.log(1.0 - x))
    assert math.isfinite(front) and front > 0.0
    if x < (a + 1.0) / (a + b + 2.0):
        result = front * _betacf(a, b, x) / a
    else:
        result = 1.0 - front * _betacf(b, a, 1.0 - x) / b
    assert -1e-10 <= result <= 1.0 + 1e-10
    return min(1.0, max(0.0, result))


def _t_two_tail(t: float, df: int) -> float:
    assert t >= 0.0 and type(df) is int and df >= 1
    if t == 0.0:
        return 1.0
    return _betai(df / 2.0, 0.5, df / (df + t * t))


def _t_critical(df: int, alpha: float) -> float:
    assert type(df) is int and 1 <= df < MAX_TASKS
    assert 0.0 < alpha < 0.5
    low, high = 0.0, 1.0
    for _ in range(40):
        if _t_two_tail(high, df) <= alpha:
            break
        high *= 2.0
        if high > 1.0e8:
            raise ValueError("t critical value did not bracket")
    else:
        raise ValueError("t critical value did not bracket")
    for _ in range(60):
        mid = (low + high) / 2.0
        if _t_two_tail(mid, df) > alpha:
            low = mid
        else:
            high = mid
    assert 0.0 < high < math.inf and _t_two_tail(high, df) <= alpha
    return high


def _index(route: Route) -> dict[str, Outcome]:
    indexed = {row.task: row for row in route.outcomes}
    assert len(indexed) == len(route.outcomes) <= MAX_TASKS
    return indexed


def _missing(reference: Mapping[str, Outcome], candidate: Mapping[str, Outcome]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for task in sorted(reference):
        if task not in candidate:
            rows.append({"task": task, "missing": "candidate"})
    for task in sorted(candidate):
        if task not in reference:
            rows.append({"task": task, "missing": "reference"})
    rows.sort(key=lambda row: (row["task"], row["missing"]))
    assert len(rows) <= MAX_TASKS * 2
    return rows


def _pairs(reference: Mapping[str, Outcome], candidate: Mapping[str, Outcome]) -> list[Pair]:
    names = sorted(set(reference) & set(candidate))
    assert len(names) <= MAX_TASKS
    return [
        Pair(name, candidate[name].value - reference[name].value, reference[name].cost, candidate[name].cost)
        for name in names
    ]


def _earliest(reference: Route, candidate: Route) -> float | None:
    times = [row.finished_at for row in reference.outcomes]
    times.extend(row.finished_at for row in candidate.outcomes)
    assert len(times) <= MAX_TASKS * 2
    return min(times) if times else None


def _interval(pairs: Sequence[Pair], alpha: float) -> tuple[float, float, float, float]:
    count = len(pairs)
    assert 2 <= count <= MAX_TASKS and 0.0 < alpha < 0.5
    mean = math.fsum(pair.difference for pair in pairs) / count
    variance = math.fsum((pair.difference - mean) ** 2 for pair in pairs) / (count - 1)
    assert variance >= 0.0 and math.isfinite(mean)
    scale = math.sqrt(variance / count)
    critical = _t_critical(count - 1, alpha)
    low, high = mean - critical * scale, mean + critical * scale
    assert math.isfinite(low) and math.isfinite(high) and low <= mean <= high
    return mean, low, high, critical


def _reasons(
    missing: Sequence[Mapping[str, str]], count: int, declared: float, earliest: float | None,
    cheaper: bool | None, crosses: bool | None,
) -> list[str]:
    reasons: list[str] = []
    if missing:
        reasons.append("missing_pairs")
    if count < 2:
        reasons.append("insufficient_pairs")
    if earliest is not None and declared > earliest:
        reasons.append("margin_after_runs")
    if cheaper is False:
        reasons.append("not_cheaper")
    if crosses:
        reasons.append("interval_crosses_margin")
    reasons.sort()
    assert reasons == sorted(set(reasons)) and len(reasons) <= 5
    return reasons


def _assert_report(report: Mapping[str, Any]) -> None:
    reasons = report["reasons"]
    ok = report["ok"]
    assert reasons == sorted(set(reasons)) and len(reasons) <= 5
    assert ok is (report["claim"] == "non_inferior") is (not reasons)
    assert report["claim"] in ("non_inferior", "refused")
    assert report["margin"] > 0.0 and report["margin_bound"] == -report["margin"]
    assert 0.0 < report["alpha"] < 0.5
    assert report["pair_count"] == len(report["paired_tasks"]) <= MAX_TASKS
    assert ("missing_pairs" in reasons) is bool(report["missing_pairs"])
    interval = report["ci_low"] is not None
    assert interval is (report["ci_high"] is not None) is (report["t_critical"] is not None)
    assert interval is (report["pair_count"] >= 2)
    if not interval:
        assert report["crosses_margin"] is None and "insufficient_pairs" in reasons
    else:
        assert report["ci_low"] <= report["mean_difference"] <= report["ci_high"]
        crosses = report["ci_low"] <= report["margin_bound"]
        assert report["crosses_margin"] is crosses
        assert ("interval_crosses_margin" in reasons) is crosses
    if report["cheaper"] is None:
        assert report["pair_count"] == 0 and "not_cheaper" not in reasons
    else:
        cheaper = report["candidate_mean_cost"] < report["reference_mean_cost"]
        assert report["cheaper"] is cheaper and ("not_cheaper" in reasons) is (not cheaper)
    if "margin_after_runs" in reasons:
        assert report["earliest_run_at"] < report["margin_declared_at"]
    elif report["earliest_run_at"] is not None:
        assert report["margin_declared_at"] <= report["earliest_run_at"]
    if ok:
        assert report["crosses_margin"] is False and report["cheaper"] is True
        assert report["pair_count"] >= 2 and not report["missing_pairs"]


def decide(protocol: Protocol) -> dict[str, Any]:
    assert isinstance(protocol, Protocol)
    reference = _index(protocol.reference)
    candidate = _index(protocol.candidate)
    missing = _missing(reference, candidate)
    pairs = _pairs(reference, candidate)
    earliest = _earliest(protocol.reference, protocol.candidate)
    mean = low = high = critical = crosses = None
    if len(pairs) >= 2:
        mean, low, high, critical = _interval(pairs, protocol.alpha)
        crosses = low <= -protocol.margin
    ref_cost = math.fsum(pair.reference_cost for pair in pairs) / len(pairs) if pairs else None
    cand_cost = math.fsum(pair.candidate_cost for pair in pairs) / len(pairs) if pairs else None
    cheaper = None if ref_cost is None or cand_cost is None else cand_cost < ref_cost
    reasons = _reasons(missing, len(pairs), protocol.margin_declared_at, earliest, cheaper, crosses)
    paired = [pair.task for pair in pairs]
    assert set(paired).isdisjoint(row["task"] for row in missing)
    assert set(paired) | {row["task"] for row in missing} == set(reference) | set(candidate)
    report = {
        "schema": SCHEMA, "ok": not reasons, "claim": "non_inferior" if not reasons else "refused",
        "reasons": reasons, "reference": protocol.reference.name, "candidate": protocol.candidate.name,
        "margin": protocol.margin, "margin_bound": -protocol.margin, "alpha": protocol.alpha,
        "margin_declared_at": protocol.margin_declared_at, "pair_count": len(pairs), "paired_tasks": paired,
        "missing_pairs": missing, "mean_difference": mean, "ci_low": low, "ci_high": high,
        "t_critical": critical, "crosses_margin": crosses, "cheaper": cheaper,
        "reference_mean_cost": ref_cost, "candidate_mean_cost": cand_cost, "earliest_run_at": earliest,
        "method": "paired_student_t", "assumptions": list(ASSUMPTIONS),
    }
    _assert_report(report)
    return report


def _number(value: float | None) -> str:
    return "unmeasured" if value is None else f"{value:.6g}"


def format_text(report: Mapping[str, Any]) -> str:
    reasons = ",".join(report["reasons"]) or "none"
    missing = ",".join(f"{row['task']}:{row['missing']}" for row in report["missing_pairs"]) or "none"
    return "\n".join((
        f"schema={report['schema']} ok={report['ok']} claim={report['claim']} reasons={reasons}",
        f"reference={report['reference']} candidate={report['candidate']} pairs={report['pair_count']} missing={missing}",
        f"margin={report['margin']} margin_bound={report['margin_bound']} alpha={report['alpha']} "
        f"declared_at={report['margin_declared_at']} earliest_run_at={_number(report['earliest_run_at'])}",
        f"mean_difference={_number(report['mean_difference'])} ci=[{_number(report['ci_low'])}, {_number(report['ci_high'])}] "
        f"crosses_margin={report['crosses_margin']} cheaper={report['cheaper']}",
    ))


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    text = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        print(text, end="")
    else:
        same = args.out.resolve() == args.input.resolve()
        if same or (args.out.exists() and args.input.exists() and args.out.samefile(args.input)):
            raise ValueError("output must not overwrite the protocol")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _emit(args, decide(load_protocol(args.input)))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Any) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _row(task: str, value: float, cost: float, finished: float | str) -> dict[str, Any]:
    return {"task": task, "outcome": value, "cost_usd": cost, "finished_at": finished}


def _pack(
    reference: Sequence[Mapping[str, Any]], candidate: Sequence[Mapping[str, Any]], margin: float,
    declared: float | str, alpha: float = DEFAULT_ALPHA,
) -> dict[str, Any]:
    return {
        "reference": {"name": "reference", "outcomes": [dict(row) for row in reference]},
        "candidate": {"name": "candidate", "outcomes": [dict(row) for row in candidate]},
        "margin": margin, "alpha": alpha, "margin_declared_at": declared,
    }


def _matched(
    count: int, delta: float, ref_cost: float = 2.0, cand_cost: float = 0.5, start: float = 2_000.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    assert 0 <= count <= 16
    reference, candidate = [], []
    for index in range(count):
        reference.append(_row(f"task-{index:02d}", 1.0, ref_cost, start + index))
        candidate.append(_row(f"task-{index:02d}", 1.0 + delta, cand_cost, start + index))
    return reference, candidate


def _check(raw: Mapping[str, Any]) -> dict[str, Any]:
    return decide(parse_protocol(raw))


def _dst_decisions() -> None:
    held = _check(_pack(*_matched(6, -0.125), 0.5, 1_000.0))
    assert held["ok"] and held["reasons"] == [] and held["ci_low"] == held["ci_high"] == -0.125
    assert held["cheaper"] is True and held["earliest_run_at"] == 2_000.0 and held["pair_count"] == 6
    assert canon(held) == canon(_check(_pack(*_matched(6, -0.125), 0.5, 1_000.0)))
    assert _check(_pack(*_matched(6, -0.125), 0.5, 2_000.0))["ok"]
    assert _check(_pack(*_matched(4, -1.0), 1.5, 1_000.0))["ok"]
    crossed = _pack(
        (_row("a", 1.0, 2.0, 2_000.0), _row("b", 1.0, 2.0, 2_001.0)),
        (_row("a", 1.0, 0.5, 2_000.0), _row("b", 0.5, 0.5, 2_001.0)), 0.5, 1_000.0)
    report = _check(crossed)
    assert report["reasons"] == ["interval_crosses_margin"] and report["mean_difference"] == -0.25
    assert report["ci_low"] < -0.5 < report["ci_high"] and report["t_critical"] > 12.0
    for alpha in (0.01, 0.05, 0.2, 0.49):
        assert _check({**crossed, "alpha": alpha})["crosses_margin"] is True
    assert _check(_pack(*_matched(4, -0.5), 0.5, 1_000.0))["ci_low"] == -0.5
    assert _check(_pack(*_matched(4, -1.0), 0.5, 1_000.0))["reasons"] == ["interval_crosses_margin"]
    wide_ref = [_row(f"t{index}", 1.0, 2.0, 2_000.0 + index) for index in range(4)]
    wide_cand = [_row(f"t{index}", value, 0.5, 2_000.0 + index) for index, value in enumerate((1.0, 1.0, 1.0, 0.5))]
    strict = _check(_pack(wide_ref, wide_cand, 0.25, 1_000.0))
    loose = _check(_pack(wide_ref, wide_cand, 0.25, 1_000.0, alpha=0.49))
    assert strict["crosses_margin"] is True and strict["mean_difference"] > strict["margin_bound"]
    assert strict["t_critical"] > loose["t_critical"] and loose["ok"]
    reference, candidate = _matched(4, -0.125)
    missing = _check(_pack(reference, candidate[:-1], 0.5, 1_000.0))
    assert missing["reasons"] == ["missing_pairs"] and missing["crosses_margin"] is False
    assert missing["missing_pairs"] == [{"missing": "candidate", "task": "task-03"}]
    assert _check(_pack(reference, candidate, 0.5, 2_001.0))["reasons"] == ["margin_after_runs"]
    costly = _pack(*_matched(4, -0.125, ref_cost=0.5, cand_cost=2.0), 0.5, 1_000.0)
    assert _check(costly)["reasons"] == ["not_cheaper"] and _check(costly)["cheaper"] is False
    short = _check(_pack(*_matched(1, -0.125), 0.5, 1_000.0))
    assert short["reasons"] == ["insufficient_pairs"] and short["ci_low"] is None and short["cheaper"] is True
    assert _check(_pack([], [], 0.5, 1_000.0))["cheaper"] is None
    stacked = _pack(reference, [{**row, "cost_usd": 4.0} for row in candidate[:-1]], 0.5, 9_000.0)
    assert _check(stacked)["reasons"] == ["margin_after_runs", "missing_pairs", "not_cheaper"]
    late_pass = _check(_pack(*_matched(4, -1.0), 1.5, 9_000.0))
    assert not late_pass["crosses_margin"] and late_pass["reasons"] == ["margin_after_runs"]
    iso_ref = [_row("api", 1.0, 2.0, "2026-01-02T00:00:00Z"), _row("queue", 1.0, 2.0, "2026-01-02T01:00:00Z")]
    iso_cand = [_row("api", 0.875, 0.5, "2026-01-02T00:00:00Z"), _row("queue", 0.875, 0.5, "2026-01-02T01:00:00Z")]
    early = _check(_pack(iso_ref, iso_cand, 0.5, "2026-01-01T00:00:00Z"))
    late = _check(_pack(iso_ref, iso_cand, 0.5, "2026-01-03T00:00:00+00:00"))
    assert early["ok"] and early["mean_difference"] == -0.125 and late["reasons"] == ["margin_after_runs"]
    assert early["margin_declared_at"] < early["earliest_run_at"] < late["margin_declared_at"]


def _dst_rejects() -> None:
    duplicate = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    duplicate["reference"]["outcomes"].append(dict(duplicate["reference"]["outcomes"][0]))
    same = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    same["candidate"]["name"] = "reference"
    extra = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    extra["note"] = "after"
    missing_key = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    del missing_key["alpha"]
    naive = _pack(
        (_row("api", 1.0, 2.0, "2026-01-02T00:00:00"),),
        (_row("api", 0.875, 0.5, "2026-01-02T00:00:00Z"),), 0.5, "2026-01-01T00:00:00")
    boolean = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    boolean["candidate"]["outcomes"][0]["cost_usd"] = True
    negative = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    negative["reference"]["outcomes"][0]["cost_usd"] = -1.0
    infinite = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    infinite["candidate"]["outcomes"][0]["outcome"] = float("inf")
    blank = _pack(*_matched(2, -0.125), 0.5, 1_000.0)
    blank["reference"]["outcomes"][0]["task"] = " "
    cases = (
        duplicate, same, extra, missing_key, naive, boolean, negative, infinite, blank,
        _pack(*_matched(2, -0.125), 0.0, 1_000.0),
        _pack(*_matched(2, -0.125), -0.1, 1_000.0),
        _pack(*_matched(2, -0.125), 0.5, 1_000.0, alpha=0.0),
        _pack(*_matched(2, -0.125), 0.5, 1_000.0, alpha=0.5),
        _pack(*_matched(2, -0.125), 0.5, 1_000.0, alpha=float("nan")),
    )
    for raw in cases:
        try:
            parse_protocol(raw)
        except ValueError:
            continue
        raise AssertionError("accepted invalid protocol")


def _dst_cli(root: Path, held_path: Path, refused_path: Path, held: Mapping[str, Any]) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--json" in output and "--strict" in output and "--out" in output and errors == ""
    base = ["--input", str(held_path)]
    code, output, errors = _capture(lambda: main([*base, "--json"]))
    assert code == 0 and errors == "" and output == canon(held) + "\n" == canon(json.loads(output)) + "\n"
    code, output, errors = _capture(lambda: main([*base, "--json", "--strict"]))
    assert code == 0 and output == canon(held) + "\n" and errors == ""
    code, output, errors = _capture(lambda: main(base))
    assert code == 0 and errors == "" and output.startswith("schema=1 ok=True claim=non_inferior reasons=none\n")
    target = root / "nested" / "report.json"
    code, output, errors = _capture(lambda: main([*base, "--json", "--out", str(target)]))
    assert code == 0 and output == "" == errors and target.read_text(encoding="utf-8") == canon(held) + "\n"
    code, output, errors = _capture(lambda: main(["--input", str(refused_path), "--json", "--strict"]))
    refused = json.loads(output)
    assert code == 1 and errors == "" and refused["reasons"] == ["margin_after_runs"] and not refused["ok"]
    code, output, errors = _capture(lambda: main(["--input", str(refused_path), "--json"]))
    assert code == 0 and errors == "" and json.loads(output) == refused
    before = held_path.read_bytes()
    bad, empty = root / "bad.json", root / "empty.json"
    bad.write_text("{", encoding="utf-8")
    empty.write_bytes(b"")
    (root / "dir").mkdir(exist_ok=True)
    invalid = (
        [], ["--input"], ["--input", str(root / "missing.json")], ["--input", str(bad)],
        ["--input", str(empty)], ["--input", str(root / "dir")], ["--input", str(held_path), "--out", str(held_path)],
        ["--input", str(held_path), "--nope"],
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    assert held_path.read_bytes() == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert _betai(1.0, 1.0, 0.0) == 0.0 and _betai(1.0, 1.0, 1.0) == 1.0
    assert abs(_betai(1.0, 1.0, 0.3) - 0.3) < 1e-12 and abs(_betai(0.5, 0.5, 0.5) - 0.5) < 1e-12
    assert abs(_t_two_tail(1.0, 1) - 0.5) < 1e-12
    critical = _t_critical(1, 0.05)
    assert abs(critical - 12.706204736432095) < 1e-6 and _t_two_tail(critical, 1) <= 0.05
    assert _t_critical(1, 0.05) > _t_critical(5, 0.05) > _t_critical(30, 0.05) > 1.96
    _dst_decisions()
    _dst_rejects()
    held_raw = _pack(*_matched(6, -0.125), 0.5, 1_000.0)
    held_path, refused_path = root / "held.json", root / "refused.json"
    held_path.write_text(canon(held_raw) + "\n", encoding="utf-8")
    refused_path.write_text(canon(_pack(*_matched(4, -1.0), 1.5, 9_000.0)) + "\n", encoding="utf-8")
    _dst_cli(root, held_path, refused_path, _check(held_raw))
    args = build_parser().parse_args(["--input", "protocol.json"])
    assert args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

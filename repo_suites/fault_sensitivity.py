from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import seed_shrink
from .rt_common import canon

_SIMULATE = seed_shrink.simulate

SCHEMA = 1
POLICIES = seed_shrink.POLICIES
DEFAULT_LADDER = (0, 250, 500, 1000)
DEFAULT_SEED = 1
DEFAULT_TRIALS = 2
DEFAULT_STEPS = 16
DEFAULT_SEATS = 1
DEFAULT_TOLERANCE = 0.0
MAX_LADDER = 16
MAX_TRIALS = 32
MAX_KINDS = 16
MAX_SEED = (1 << 63) - 1
LOGIT_EPS = 1e-6
Point = dict[str, Any]
Curve = dict[str, Any]


@dataclass(frozen=True)
class Sweep:
    seed: int
    policies: tuple[str, ...]
    kinds: tuple[str, ...]
    routes: tuple[str, ...]
    ladder: tuple[int, ...]
    trials: int
    steps: int
    seats: int
    budget: int
    tolerance: float


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def _tolerance(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number in [0, 1]") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a finite number in [0, 1]")
    return value


def _route(raw: str) -> str:
    if seed_shrink.ROUTE_RE.fullmatch(raw) is None:
        raise argparse.ArgumentTypeError("must look like /queue/items")
    return raw


def _kind(raw: str) -> str:
    route, sep, phase = raw.rpartition(":")
    if not sep or phase not in seed_shrink.PHASES or seed_shrink.ROUTE_RE.fullmatch(route) is None:
        raise argparse.ArgumentTypeError("must look like /queue/items:before")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.fault_sensitivity",
        description="Sweep fault injection rates and fit a dose-response pass-rate curve per policy.",
    )
    parser.add_argument("--seed", type=_bounded_int(0, MAX_SEED), default=DEFAULT_SEED)
    parser.add_argument("--policy", action="append", choices=POLICIES, help="policy to sweep (repeatable)")
    parser.add_argument("--kind", type=_kind, action="append", help="fault kind route:phase (repeatable)")
    parser.add_argument("--route", type=_route, action="append", help="traffic route (repeatable)")
    parser.add_argument("--rate", type=_bounded_int(0, 1000), action="append", help="per-mille rung (repeatable)")
    parser.add_argument("--trials", type=_bounded_int(1, MAX_TRIALS), default=DEFAULT_TRIALS)
    parser.add_argument("--steps", type=_bounded_int(1, seed_shrink.MAX_STEPS), default=DEFAULT_STEPS)
    parser.add_argument("--seats", type=_bounded_int(1, seed_shrink.MAX_SEATS), default=DEFAULT_SEATS)
    parser.add_argument("--budget", type=_bounded_int(0, seed_shrink.MAX_BUDGET), default=seed_shrink.DEFAULT_BUDGET)
    parser.add_argument("--tolerance", type=_tolerance, default=DEFAULT_TOLERANCE,
                        help="pass-rate change at or below this has no measurable effect")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the zero-rate baseline holds")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _default_kinds(routes: Sequence[str]) -> tuple[str, ...]:
    assert 0 < len(routes) <= seed_shrink.MAX_ROUTES
    return tuple(f"{route}:{phase}" for route in routes for phase in seed_shrink.PHASES)


def _valid_kind(kind: str) -> bool:
    route, sep, phase = kind.rpartition(":")
    return bool(sep) and phase in seed_shrink.PHASES and seed_shrink.ROUTE_RE.fullmatch(route) is not None


def _validate_routes(routes: Sequence[str]) -> None:
    if not routes or len(routes) > seed_shrink.MAX_ROUTES:
        raise ValueError(f"routes must contain 1 to {seed_shrink.MAX_ROUTES} entries")
    if len(set(routes)) != len(routes):
        raise ValueError("routes must be unique")
    if any(seed_shrink.ROUTE_RE.fullmatch(route) is None for route in routes):
        raise ValueError("routes must look like /queue/items")


def _validate(sweep: Sweep) -> None:
    if not sweep.policies or len(sweep.policies) != len(set(sweep.policies)):
        raise ValueError("policies must be unique and non-empty")
    if any(policy not in POLICIES for policy in sweep.policies):
        raise ValueError(f"policies must be chosen from {', '.join(POLICIES)}")
    if not 2 <= len(sweep.ladder) <= MAX_LADDER or sweep.ladder != tuple(sorted(set(sweep.ladder))):
        raise ValueError(f"ladder must be 2 to {MAX_LADDER} increasing unique rates")
    if sweep.ladder[0] != 0 or any(rate < 0 or rate > 1000 for rate in sweep.ladder):
        raise ValueError("ladder must start at 0 and stay in [0, 1000]")
    if not 1 <= sweep.trials <= MAX_TRIALS or not 0 <= sweep.seed <= MAX_SEED:
        raise ValueError("seed and trials are outside the sweep bounds")
    if sweep.seed + sweep.trials - 1 > MAX_SEED:
        raise ValueError("seed plus trials exceeds the seed bound")
    if not math.isfinite(sweep.tolerance) or not 0.0 <= sweep.tolerance <= 1.0:
        raise ValueError("tolerance must be in [0, 1]")
    if not sweep.kinds or len(sweep.kinds) > MAX_KINDS or len(set(sweep.kinds)) != len(sweep.kinds):
        raise ValueError(f"kinds must be 1 to {MAX_KINDS} unique route:phase values")
    if any(not _valid_kind(kind) for kind in sweep.kinds):
        raise ValueError("kinds must look like /queue/items:before")
    _validate_routes(sweep.routes)
    if not 1 <= sweep.seats <= seed_shrink.MAX_SEATS or not 1 <= sweep.steps <= seed_shrink.MAX_STEPS:
        raise ValueError("seats or steps are outside the simulator bounds")
    if not 0 <= sweep.budget <= seed_shrink.MAX_BUDGET:
        raise ValueError("budget is outside the simulator bounds")


def _chooser(seed: int, per_mille: int, kind: str) -> seed_shrink.Chooser:
    route, phase = kind.split(":", 1)
    assert phase in seed_shrink.PHASES and 0 <= per_mille <= 1000

    def choose(seat: str, posted: str, key: str) -> str | None:
        if posted != route:
            return None
        drawn = seed_shrink.seed_phase(seed, per_mille, seat, posted, key)
        return phase if drawn == phase else None

    return choose


def _one(policy: str, kind: str, rate: int, seed: int, sweep: Sweep) -> seed_shrink.Outcome:
    cfg = seed_shrink.Config(
        seed, policy, sweep.seats, sweep.steps, rate, sweep.budget, sweep.routes,
    )
    return seed_shrink.simulate(cfg, _chooser(seed, rate, kind))


def _sample(policy: str, kind: str, rate: int, sweep: Sweep) -> tuple[int, str | None]:
    passed = 0
    invariant: str | None = None
    assert 1 <= sweep.trials <= MAX_TRIALS
    for offset in range(sweep.trials):
        assert offset < MAX_TRIALS
        outcome = _one(policy, kind, rate, sweep.seed + offset, sweep)
        if not outcome.violations:
            passed += 1
            continue
        if invariant is None:
            invariant = outcome.violations[0][1]
    assert 0 <= passed <= sweep.trials
    return passed, invariant


def _ratio(passed: int, trials: int) -> float:
    assert 0 <= passed <= trials and trials > 0
    return round(passed / trials, 6)


def _point(rate: int, passed: int, trials: int) -> Point:
    return {
        "per_mille": rate,
        "trials": trials,
        "passed": passed,
        "pass_rate": _ratio(passed, trials),
        "violations": trials - passed,
    }


def _effect(points: Sequence[Mapping[str, Any]]) -> float:
    assert 2 <= len(points) <= MAX_LADDER
    base = float(points[0]["pass_rate"])
    delta = max(abs(float(point["pass_rate"]) - base) for point in points)
    return round(delta, 6)


def _logit(rate: float) -> float:
    clipped = min(1.0 - LOGIT_EPS, max(LOGIT_EPS, rate))
    return math.log(clipped / (1.0 - clipped))


def _fit(points: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    doses = [float(point["per_mille"]) / 1000.0 for point in points]
    scores = [_logit(float(point["pass_rate"])) for point in points]
    count = len(doses)
    assert 2 <= count <= MAX_LADDER
    x_mean = sum(doses) / count
    y_mean = sum(scores) / count
    var = sum((dose - x_mean) ** 2 for dose in doses)
    cov = sum((dose - x_mean) * (score - y_mean) for dose, score in zip(doses, scores, strict=True))
    slope = 0.0 if var == 0.0 else cov / var
    intercept = y_mean - slope * x_mean
    ec50 = None
    if slope < 0.0:
        dose = -intercept / slope
        if 0.0 <= dose <= 1.0:
            ec50 = round(dose * 1000.0, 3)
    assert math.isfinite(slope) and math.isfinite(intercept)
    return {"intercept": round(intercept, 6), "slope": round(slope, 6), "ec50_per_mille": ec50}


def _kind_curve(policy: str, kind: str, sweep: Sweep) -> Curve:
    points: list[Point] = []
    break_rate: int | None = None
    break_invariant: str | None = None
    assert 2 <= len(sweep.ladder) <= MAX_LADDER
    for rate in sweep.ladder:
        passed, invariant = _sample(policy, kind, rate, sweep)
        points.append(_point(rate, passed, sweep.trials))
        if break_rate is None and passed < sweep.trials:
            assert invariant
            break_rate, break_invariant = rate, invariant
    effect = _effect(points)
    return {
        "kind": kind,
        "effect": effect,
        "measurable": effect > sweep.tolerance,
        "break_rate": break_rate,
        "break_invariant": break_invariant,
        "points": points,
        "fit": _fit(points),
    }


def _summary(curves: Sequence[Curve], sweep: Sweep) -> dict[str, Any]:
    points: list[Point] = []
    assert 2 <= len(sweep.ladder) <= MAX_LADDER and curves
    for index, rate in enumerate(sweep.ladder):
        assert index < MAX_LADDER
        passed = min(int(curve["points"][index]["passed"]) for curve in curves)
        points.append(_point(rate, passed, sweep.trials))
    return {"points": points, "effect": _effect(points), "fit": _fit(points)}


def _first_break(curves: Sequence[Curve]) -> tuple[int | None, str | None, str | None]:
    best: tuple[int, str, str] | None = None
    assert 0 < len(curves) <= MAX_KINDS
    for curve in curves:
        rate = curve["break_rate"]
        if rate is None:
            assert curve["break_invariant"] is None
            continue
        assert isinstance(curve["break_invariant"], str)
        row = (int(rate), str(curve["kind"]), curve["break_invariant"])
        if best is None or row < best:
            best = row
    if best is None:
        return None, None, None
    return best


def _policy_row(policy: str, sweep: Sweep) -> dict[str, Any]:
    curves = [_kind_curve(policy, kind, sweep) for kind in sweep.kinds]
    rate, kind, invariant = _first_break(curves)
    return {
        "policy": policy,
        "break_rate": rate,
        "break_kind": kind,
        "break_invariant": invariant,
        "curve": _summary(curves, sweep),
        "kinds": curves,
    }


def _ordered(policies: Sequence[str]) -> tuple[str, ...]:
    selected = set(policies)
    return tuple(policy for policy in POLICIES if policy in selected)


def _inert(rows: Sequence[Mapping[str, Any]], tolerance: float) -> list[str]:
    effects: dict[str, float] = {}
    for row in rows:
        for curve in row["kinds"]:
            kind = str(curve["kind"])
            effects[kind] = max(float(curve["effect"]), effects.get(kind, 0.0))
    assert len(effects) <= MAX_KINDS
    return [kind for kind, effect in sorted(effects.items()) if effect <= tolerance]


def _baseline_ok(rows: Sequence[Mapping[str, Any]], trials: int) -> bool:
    return all(curve["points"][0]["passed"] == trials for row in rows for curve in row["kinds"])


def build_report(sweep: Sweep) -> dict[str, Any]:
    _validate(sweep)
    rows = [_policy_row(policy, sweep) for policy in _ordered(sweep.policies)]
    inert = _inert(rows, sweep.tolerance)
    flagged = {str(curve["kind"]) for row in rows for curve in row["kinds"] if curve["measurable"]}
    assert set(inert).isdisjoint(flagged) and set(inert) | flagged == set(sweep.kinds)
    ok = _baseline_ok(rows, sweep.trials)
    assert ok or any(row["break_rate"] == 0 for row in rows)
    return {
        "schema": SCHEMA,
        "seed": sweep.seed,
        "trials": sweep.trials,
        "steps": sweep.steps,
        "seats": sweep.seats,
        "budget": sweep.budget,
        "tolerance": sweep.tolerance,
        "routes": list(sweep.routes),
        "ladder": list(sweep.ladder),
        "kinds": list(sweep.kinds),
        "policies": rows,
        "inert_kinds": inert,
        "ok": ok,
    }


def _miss(value: Any) -> str:
    return "none" if value is None else str(value)


def format_text(report: Mapping[str, Any]) -> str:
    ladder = ",".join(str(rate) for rate in report["ladder"])
    inert = ",".join(report["inert_kinds"]) or "none"
    lines = [
        f"fault sensitivity schema={report['schema']} seed={report['seed']} trials={report['trials']} "
        f"steps={report['steps']} ok={str(report['ok']).lower()}",
        f"ladder={ladder} tolerance={report['tolerance']} inert={inert}",
    ]
    for row in report["policies"]:
        fit = row["curve"]["fit"]
        passed = ",".join(f"{point['per_mille']}:{point['pass_rate']}" for point in row["curve"]["points"])
        lines.append(
            f"policy {row['policy']} break_rate={_miss(row['break_rate'])} "
            f"kind={_miss(row['break_kind'])} invariant={_miss(row['break_invariant'])}"
        )
        lines.append(
            f"  fit slope={fit['slope']} intercept={fit['intercept']} "
            f"ec50={_miss(fit['ec50_per_mille'])} effect={row['curve']['effect']} pass={passed}"
        )
        lines.extend(
            f"  {curve['kind']} effect={curve['effect']} break={_miss(curve['break_rate'])} "
            f"invariant={_miss(curve['break_invariant'])} measurable={str(curve['measurable']).lower()}"
            for curve in row["kinds"]
        )
    return "\n".join(lines) + "\n"


def _sweep(args: argparse.Namespace) -> Sweep:
    routes = seed_shrink.DEFAULT_ROUTES if args.route is None else tuple(dict.fromkeys(args.route))
    kinds = _default_kinds(routes) if args.kind is None else tuple(dict.fromkeys(args.kind))
    ladder = DEFAULT_LADDER if args.rate is None else tuple(sorted(set(args.rate)))
    policies = POLICIES if args.policy is None else tuple(dict.fromkeys(args.policy))
    return Sweep(
        args.seed, policies, kinds, routes, ladder, args.trials, args.steps, args.seats,
        args.budget, args.tolerance,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(_sweep(args))
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Any) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _model_sweep() -> Sweep:
    route = "/queue/items"
    return Sweep(
        DEFAULT_SEED, POLICIES, (f"{route}:before", f"{route}:after", "/observe:before"), (route,),
        DEFAULT_LADDER, DEFAULT_TRIALS, DEFAULT_STEPS, DEFAULT_SEATS, seed_shrink.DEFAULT_BUDGET,
        DEFAULT_TOLERANCE,
    )


def _monotone(points: Sequence[Mapping[str, Any]]) -> bool:
    passed = [int(point["passed"]) for point in points]
    return all(left >= right for left, right in zip(passed, passed[1:], strict=False))


def _dst_model() -> dict[str, Any]:
    sweep = _model_sweep()
    report = build_report(sweep)
    assert report["ok"] and canon(report) == canon(build_report(sweep))
    assert report["schema"] == SCHEMA and report["ladder"] == list(DEFAULT_LADDER)
    assert "/observe:before" in report["inert_kinds"]
    by_policy = {row["policy"]: row for row in report["policies"]}
    assert set(by_policy) == set(POLICIES)
    for row in report["policies"]:
        assert _monotone(row["curve"]["points"]) and row["curve"]["fit"]["slope"] <= 0.0
        assert row["curve"]["points"][0]["pass_rate"] == 1.0
        rate = row["break_rate"]
        assert rate is None or rate in sweep.ladder
        assert (rate is None) == (row["break_kind"] is None) == (row["break_invariant"] is None)
        for curve in row["kinds"]:
            assert _monotone(curve["points"]) and curve["fit"]["slope"] <= 0.0
            assert curve["measurable"] is (curve["effect"] > sweep.tolerance)
    exact = by_policy["exactly-once"]
    noisy = by_policy["no-retry"]
    assert exact["break_rate"] is None and exact["curve"]["effect"] == 0.0
    assert noisy["break_rate"] in sweep.ladder and noisy["break_rate"] > 0
    assert noisy["break_invariant"] in {"lost_effect", "unacked_effect"}
    assert noisy["curve"]["fit"]["slope"] < 0.0
    assert report["inert_kinds"] == ["/observe:before"]
    assert all(curve["measurable"] for curve in noisy["kinds"] if curve["kind"] != "/observe:before")
    assert not any(curve["measurable"] for curve in exact["kinds"])
    return report


def _injected(cfg: seed_shrink.Config, chooser: seed_shrink.Chooser) -> seed_shrink.Outcome:
    outcome = _SIMULATE(cfg, chooser)
    if cfg.policy == "no-retry" and cfg.per_mille == 0:
        return seed_shrink.Outcome(outcome.faults, ((0, "lost_effect"),), "injected")
    return outcome


def _dst_fault() -> None:
    sweep = Sweep(
        DEFAULT_SEED, ("no-retry", "exactly-once"), ("/queue/items:before",), ("/queue/items",),
        (0, 1000), 1, 4, 1, 0, 0.0,
    )
    with patch.object(seed_shrink, "simulate", side_effect=_injected):
        report = build_report(sweep)
    assert not report["ok"] and report["policies"][0]["policy"] == "no-retry"
    broken = report["policies"][0]
    assert broken["break_rate"] == 0 and broken["break_invariant"] == "lost_effect"
    assert broken["kinds"][0]["points"][0]["passed"] == 0
    assert report["policies"][1]["break_rate"] is None and report["policies"][1]["curve"]["effect"] == 0.0


def _dst_cli_errors() -> None:
    bad = (
        ("--rate", "-1"), ("--rate", "1001"), ("--tolerance", "2"), ("--kind", "before"),
        ("--policy", "bogus"), ("--steps", "0"), ("--trials", "0"), ("--seats", "9"),
        ("--seed", "-1"), ("--budget", "99"), ("--route", "items"),
    )
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    missing = ("--rate", "100", "--rate", "500")
    code, output, errors = _capture(lambda: main(missing))
    assert code == 2 and output == "" and "ladder must start at 0" in errors
    code, _, errors = _capture(lambda: main(("--rate", "0",)))
    assert code == 2 and "ladder must be 2" in errors


def _dst_cli(root: Path, report: Mapping[str, Any]) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--json" in output and "--strict" in output and "--out" in output and errors == ""
    target = root / "nested" / "sensitivity.json"
    argv = ["--policy", "exactly-once", "--steps", "4", "--trials", "1", "--rate", "0", "--rate", "1000",
            "--json", "--strict", "--out", str(target)]
    code, output, errors = _capture(lambda: main(argv))
    parsed = _loads(output)
    assert code == 0 and errors == "" and output == target.read_text(encoding="utf-8")
    assert output == canon(parsed) + "\n" and parsed["ok"] and parsed["policies"][0]["break_rate"] is None
    code, text, errors = _capture(lambda: main(["--policy", "no-retry", "--steps", "8", "--trials", "1",
                                               "--rate", "0", "--rate", "1000", "--seed", "1"]))
    assert code == 0 and errors == "" and text.startswith("fault sensitivity ") and "inert=" in text
    assert report["ok"]
    _dst_cli_errors()
    with patch.object(seed_shrink, "simulate", side_effect=_injected):
        flagged = ["--policy", "no-retry", "--json", "--strict", "--steps", "4", "--trials", "1",
                   "--rate", "0", "--rate", "1000"]
        code, output, errors = _capture(lambda: main(flagged))
        assert code == 1 and errors == "" and not _loads(output)["ok"]
        code, output, errors = _capture(lambda: main([arg for arg in flagged if arg != "--strict"]))
        assert code == 0 and errors == "" and not _loads(output)["ok"]


def _loads(text: str) -> dict[str, Any]:
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    report = _dst_model()
    _dst_fault()
    _dst_cli(root, report)
    args = build_parser().parse_args(())
    assert args.seed == DEFAULT_SEED and args.trials == DEFAULT_TRIALS and args.steps == DEFAULT_STEPS
    assert args.seats == DEFAULT_SEATS and args.budget == seed_shrink.DEFAULT_BUDGET
    assert args.tolerance == DEFAULT_TOLERANCE and args.rate is None and args.policy is None
    assert args.kind is None and args.route is None and args.out is None
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

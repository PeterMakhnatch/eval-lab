from __future__ import annotations

import argparse
import json
import math
import statistics
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
DESIGNS = ("unpaired", "paired")
DEFAULT_BASELINE, DEFAULT_ALPHA, DEFAULT_POWER = 0.5, 0.05, 0.8
DEFAULT_RATIO, DEFAULT_RHO, DEFAULT_DESIGN = 1.0, 0.0, "both"
MAX_TRIALS, MAX_RATIO = 1_000_000, 100.0
MDE_STEPS, SEARCH_STEPS = 60, 40
_NORMAL = statistics.NormalDist()
Quantile = Callable[[float], float]


def _float_arg(
    low: float, high: float, message: str, *, open_low: bool = False, open_high: bool = False,
    nonzero: bool = False,
) -> Callable[[str], float]:
    def parse(raw: str) -> float:
        try:
            value = float(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(message) from exc
        too_low = value <= low if open_low else value < low
        too_high = value >= high if open_high else value > high
        if not math.isfinite(value) or (nonzero and value == 0.0) or too_low or too_high:
            raise argparse.ArgumentTypeError(message)
        return value
    return parse


_open_unit = _float_arg(0.0, 1.0, "must be a finite number in (0, 1)", open_low=True, open_high=True)
_unit_rate = _float_arg(0.0, 1.0, "must be a finite number in [0, 1]")
_effect_arg = _float_arg(-1.0, 1.0, "must be a nonzero finite number in [-1, 1]", nonzero=True)
_correlation = _float_arg(-1.0, 1.0, "must be a finite number in [-1, 1]")
_positive = _float_arg(0.0, MAX_RATIO, f"must be a finite number in (0, {MAX_RATIO}]", open_low=True)

def _whole(raw: str) -> int:
    if raw.startswith("+"):
        raw = raw[1:]
    if not raw.isdigit():
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_TRIALS}")
    value = int(raw)
    if not 1 <= value <= MAX_TRIALS:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_TRIALS}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.power_calc",
        description="Compute required trial counts and minimum detectable effect for suite comparisons.",
    )
    parser.add_argument("--baseline", type=_unit_rate, default=DEFAULT_BASELINE)
    parser.add_argument("--effect", type=_effect_arg)
    parser.add_argument("--trials", type=_whole, help="arm-A trial budget; overrides tasks times repeats")
    parser.add_argument("--tasks", type=_whole)
    parser.add_argument("--repeats", type=_whole)
    parser.add_argument("--ratio", type=_positive, default=DEFAULT_RATIO, help="arm-B trials divided by arm-A trials")
    parser.add_argument("--alpha", type=_open_unit, default=DEFAULT_ALPHA)
    parser.add_argument("--power", type=_open_unit, default=DEFAULT_POWER)
    parser.add_argument("--rho", type=_correlation, default=DEFAULT_RHO, help="paired pass-rate correlation")
    parser.add_argument("--design", choices=(*DESIGNS, "both"), default=DEFAULT_DESIGN)
    parser.add_argument("--max-trials", type=_whole, default=MAX_TRIALS)
    parser.add_argument("--strict", action="store_true", help="exit 1 when the plan cannot detect the effect")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _check_rate(name: str, value: float, low: float, high: float, *, open_low: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    too_low = number <= low if open_low else number < low
    if too_low or number > high:
        bracket = f"({low}, {high}]" if open_low else f"[{low}, {high}]"
        raise ValueError(f"{name} must be in {bracket}")
    return number


def _check_whole(name: str, value: int | None, cap: int) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= cap:
        raise ValueError(f"{name} must be an integer from 1 to {cap}")
    return value


def _selected(design: str) -> tuple[str, ...]:
    if design == "both":
        return DESIGNS
    if design in DESIGNS:
        return (design,)
    raise ValueError(f"unknown design: {design}")


def _rates(baseline: float, effect: float) -> tuple[float, float]:
    if not math.isfinite(effect) or effect == 0.0 or not -1.0 <= effect <= 1.0:
        raise ValueError("effect must be a nonzero finite number in [-1, 1]")
    candidate = baseline + effect
    if not 0.0 <= candidate <= 1.0:
        raise ValueError("baseline + effect must stay in [0, 1]")
    return baseline, candidate


def _critical(alpha: float, power: float, quantile: Quantile | None) -> tuple[float, float]:
    if not alpha < power:
        raise ValueError("alpha must be below power")
    fn = _NORMAL.inv_cdf if quantile is None else quantile
    z_crit = float(fn(1.0 - alpha / 2.0))
    z_power = float(fn(power))
    if not (math.isfinite(z_crit) and math.isfinite(z_power) and z_crit > 0.0 and z_power > 0.0):
        raise ValueError("power quantile is not a positive finite value")
    return z_crit, z_power


def _covariance(p1: float, p2: float, rho: float) -> float | None:
    assert 0.0 <= p1 <= 1.0 and 0.0 <= p2 <= 1.0 and -1.0 <= rho <= 1.0
    left = p1 * (1.0 - p1)
    right = p2 * (1.0 - p2)
    if left == 0.0 or right == 0.0:
        return 0.0 if rho == 0.0 else None
    cov = rho * math.sqrt(left * right)
    low = max(0.0, p1 + p2 - 1.0) - p1 * p2
    high = min(p1, p2) - p1 * p2
    if cov < low - 1e-9 or cov > high + 1e-9:
        return None
    return min(high, max(low, cov))


def _require_covariance(p1: float, p2: float, rho: float) -> None:
    if _covariance(p1, p2, rho) is None:
        raise ValueError("rho is not feasible for these pass rates")


def _arm_b(n_a: int, ratio: float, paired: bool) -> int:
    assert n_a >= 1 and ratio > 0.0
    if paired:
        assert ratio == 1.0
        return n_a
    n_b = math.ceil(n_a * ratio - 1e-12)
    assert n_b >= 1
    return n_b


def _max_arm_a(ratio: float, paired: bool, cap: int) -> int:
    assert cap >= 1 and ratio > 0.0
    if paired or ratio <= 1.0:
        return cap
    return max(1, math.floor((cap + 1e-12) / ratio))


def _diff_variance(p1: float, p2: float, n_a: int, n_b: int, rho: float, paired: bool) -> float | None:
    assert n_a >= 1 and n_b >= 1
    left = p1 * (1.0 - p1)
    right = p2 * (1.0 - p2)
    if paired:
        cov = _covariance(p1, p2, rho)
        if cov is None:
            return None
        var = (left + right - 2.0 * cov) / n_a
    else:
        var = left / n_a + right / n_b
    assert var >= -1e-9
    return max(0.0, var)


def _power_at(delta: float, se: float, z_crit: float) -> float:
    assert delta >= 0.0 and se >= 0.0 and z_crit > 0.0 and math.isfinite(se)
    if se == 0.0:
        return 1.0 if delta > 0.0 else 0.0
    z_obs = delta / se
    power = 1.0 - _NORMAL.cdf(z_crit - z_obs) + _NORMAL.cdf(-z_crit - z_obs)
    assert -1e-9 <= power <= 1.0 + 1e-9
    return min(1.0, max(0.0, power))


def _powered(
    p1: float, effect: float, n_a: int, ratio: float, rho: float, paired: bool,
    z_crit: float, target: float, cap: int,
) -> bool:
    assert effect != 0.0 and n_a >= 1
    p2 = p1 + effect
    if not 0.0 <= p2 <= 1.0:
        return False
    n_b = _arm_b(n_a, ratio, paired)
    if n_b > cap:
        return False
    var = _diff_variance(p1, p2, n_a, n_b, rho, paired)
    if var is None:
        return False
    return _power_at(abs(effect), math.sqrt(var), z_crit) + 1e-12 >= target


def _required_trials(
    p1: float, effect: float, ratio: float, rho: float, paired: bool,
    z_crit: float, target: float, cap: int,
) -> int | None:
    hi = _max_arm_a(ratio, paired, cap)
    if not _powered(p1, effect, hi, ratio, rho, paired, z_crit, target, cap):
        return None
    lo = 1
    steps = 0
    while lo < hi:
        steps += 1
        assert steps <= SEARCH_STEPS
        mid = (lo + hi) // 2
        if _powered(p1, effect, mid, ratio, rho, paired, z_crit, target, cap):
            hi = mid
        else:
            lo = mid + 1
    assert _powered(p1, effect, lo, ratio, rho, paired, z_crit, target, cap)
    assert lo == 1 or not _powered(p1, effect, lo - 1, ratio, rho, paired, z_crit, target, cap)
    return lo


def _minimum_effect(
    p1: float, sign: int, n_a: int, ratio: float, rho: float, paired: bool,
    z_crit: float, target: float, cap: int,
) -> float | None:
    assert sign in (1, -1) and n_a >= 1
    room = (1.0 - p1) if sign > 0 else p1
    if room <= 0.0:
        return None
    ceiling = None
    for step in range(MDE_STEPS + 1):
        candidate = room * (MDE_STEPS - step) / MDE_STEPS
        if candidate > 0.0 and _powered(
            p1, sign * candidate, n_a, ratio, rho, paired, z_crit, target, cap,
        ):
            ceiling = candidate
            break
    if ceiling is None:
        return None
    lo = 0.0
    hi = ceiling
    for _ in range(MDE_STEPS):
        mid = (lo + hi) / 2.0
        if _powered(p1, sign * mid, n_a, ratio, rho, paired, z_crit, target, cap):
            hi = mid
        else:
            lo = mid
    assert 0.0 < hi <= room and _powered(p1, sign * hi, n_a, ratio, rho, paired, z_crit, target, cap)
    return hi


def _split(required: int | None, tasks: int | None, repeats: int | None) -> tuple[int | None, int | None]:
    if required is None:
        return None, None
    need_repeats = None if tasks is None else math.ceil(required / tasks)
    need_tasks = None if repeats is None else math.ceil(required / repeats)
    assert need_repeats is None or need_repeats >= 1
    assert need_tasks is None or need_tasks >= 1
    return need_repeats, need_tasks


def _num(value: float) -> float:
    assert math.isfinite(value)
    rounded = round(float(value), 6)
    assert math.isfinite(rounded)
    return rounded


def _direction(baseline: float, effect: float | None) -> int:
    if effect is None:
        return -1 if baseline >= 1.0 else 1
    return 1 if effect > 0.0 else -1


def _budget(trials: int | None, tasks: int | None, repeats: int | None, cap: int) -> int | None:
    if trials is not None:
        if trials > cap:
            raise ValueError("trials exceed max-trials")
        return trials
    if tasks is None or repeats is None:
        return None
    if tasks > cap // repeats:
        raise ValueError("tasks * repeats exceeds max-trials")
    total = tasks * repeats
    assert 1 <= total <= cap
    return total


def _design_row(
    name: str, p1: float, effect: float | None, budget: int | None, tasks: int | None,
    repeats: int | None, ratio: float, rho: float, z_crit: float, target: float,
    cap: int, sign: int,
) -> dict[str, Any]:
    paired = name == "paired"
    required = None if effect is None else _required_trials(p1, effect, ratio, rho, paired, z_crit, target, cap)
    eval_n = budget if budget is not None else required
    if eval_n is not None and _arm_b(eval_n, ratio, paired) > cap:
        raise ValueError("arm B trials exceed max-trials")
    mde = None if eval_n is None else _minimum_effect(p1, sign, eval_n, ratio, rho, paired, z_crit, target, cap)
    achieved = None
    if effect is not None and eval_n is not None:
        n_b = _arm_b(eval_n, ratio, paired)
        var = _diff_variance(p1, p1 + effect, eval_n, n_b, rho, paired)
        assert var is not None
        achieved = _power_at(abs(effect), math.sqrt(var), z_crit)
    if effect is None:
        detectable = mde is not None
    elif required is None or required > cap:
        detectable = False
    elif budget is None:
        detectable = True
    else:
        detectable = achieved is not None and achieved + 1e-12 >= target
    if mde is not None and effect is not None and detectable:
        assert mde <= abs(effect) + 1e-9
    need_repeats, need_tasks = _split(required, tasks, repeats)
    return {
        "required_trials_a": required,
        "required_trials_b": None if required is None else _arm_b(required, ratio, paired),
        "required_repeats": need_repeats,
        "required_tasks": need_tasks,
        "mde": None if mde is None else _num(mde),
        "mde_direction": "+" if sign > 0 else "-",
        "achieved_power": None if achieved is None else _num(achieved),
        "detectable": detectable,
    }


def build_report(
    baseline: float, effect: float | None, trials: int | None = None, *,
    tasks: int | None = None, repeats: int | None = None, ratio: float = DEFAULT_RATIO,
    alpha: float = DEFAULT_ALPHA, power: float = DEFAULT_POWER, rho: float = DEFAULT_RHO,
    design: str = DEFAULT_DESIGN, max_trials: int = MAX_TRIALS, quantile: Quantile | None = None,
) -> dict[str, Any]:
    p1 = _check_rate("baseline", baseline, 0.0, 1.0)
    checked_ratio = _check_rate("ratio", ratio, 0.0, MAX_RATIO, open_low=True)
    checked_alpha = _check_rate("alpha", alpha, 0.0, 1.0, open_low=True)
    checked_power = _check_rate("power", power, 0.0, 1.0, open_low=True)
    checked_rho = _check_rate("rho", rho, -1.0, 1.0)
    cap = _check_whole("max-trials", max_trials, MAX_TRIALS)
    assert cap is not None
    checked_trials = _check_whole("trials", trials, MAX_TRIALS)
    checked_tasks = _check_whole("tasks", tasks, MAX_TRIALS)
    checked_repeats = _check_whole("repeats", repeats, MAX_TRIALS)
    selected = _selected(design)
    if "paired" in selected and checked_ratio != 1.0:
        raise ValueError("paired comparisons require ratio 1")
    budget = _budget(checked_trials, checked_tasks, checked_repeats, cap)
    if effect is None and budget is None:
        raise ValueError("pass --effect or a trial budget")
    if effect is not None:
        _rates(p1, effect)
    if "paired" in selected:
        _require_covariance(p1, p1, checked_rho)
        if effect is not None:
            _require_covariance(p1, p1 + effect, checked_rho)
    z_crit, z_power = _critical(checked_alpha, checked_power, quantile)
    sign = _direction(p1, effect)
    rows = {
        name: _design_row(
            name, p1, effect, budget, checked_tasks, checked_repeats, checked_ratio, checked_rho,
            z_crit, checked_power, cap, sign,
        )
        for name in selected
    }
    assert 1 <= len(rows) <= len(DESIGNS)
    ok = all(row["detectable"] for row in rows.values())
    report = {
        "schema": SCHEMA,
        "comparison": "suite-pass-rate",
        "baseline": _num(p1),
        "effect": None if effect is None else _num(effect),
        "trials": budget,
        "tasks": checked_tasks,
        "repeats": checked_repeats,
        "ratio": _num(checked_ratio),
        "alpha": _num(checked_alpha),
        "power": _num(checked_power),
        "rho": _num(checked_rho),
        "design": design,
        "max_trials": cap,
        "z_critical": _num(z_crit),
        "z_power": _num(z_power),
        "designs": rows,
        "ok": ok,
    }
    assert report["ok"] == all(row["detectable"] for row in rows.values())
    return report


def _shown(value: object) -> str:
    if value is None:
        return "none"
    if type(value) is bool:
        return "yes" if value else "no"
    if type(value) is float:
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        return text if text not in ("", "-") else "0"
    return str(value)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "suite pass-rate comparison "
        f"baseline={_shown(report['baseline'])} effect={_shown(report['effect'])} "
        f"trials={_shown(report['trials'])} tasks={_shown(report['tasks'])} "
        f"repeats={_shown(report['repeats'])}",
        f"alpha={_shown(report['alpha'])} power={_shown(report['power'])} "
        f"ratio={_shown(report['ratio'])} rho={_shown(report['rho'])} "
        f"design={report['design']} max_trials={report['max_trials']}",
    ]
    for name, row in report["designs"].items():
        lines.append(
            f"design={name} required_trials_a={_shown(row['required_trials_a'])} "
            f"required_trials_b={_shown(row['required_trials_b'])} "
            f"required_repeats={_shown(row['required_repeats'])} "
            f"required_tasks={_shown(row['required_tasks'])} "
            f"mde={_shown(row['mde'])} direction={row['mde_direction']} "
            f"achieved_power={_shown(row['achieved_power'])} detectable={_shown(row['detectable'])}"
        )
    lines.append(f"ok={_shown(report['ok'])}")
    lines.append("normal approximation to a two-sided two-proportion test; trials are pooled across tasks")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(
            args.baseline, args.effect, args.trials, tasks=args.tasks, repeats=args.repeats,
            ratio=args.ratio, alpha=args.alpha, power=args.power, rho=args.rho,
            design=args.design, max_trials=args.max_trials,
        )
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


def _dst_formula() -> None:
    z = _NORMAL.inv_cdf(0.975) + _NORMAL.inv_cdf(DEFAULT_POWER)
    closed = math.ceil(z * z * (0.25 + 0.21) / 0.04)
    assert closed == 91
    report = build_report(0.5, 0.2, design="both")
    unpaired = report["designs"]["unpaired"]
    paired = report["designs"]["paired"]
    assert unpaired["required_trials_a"] == closed == unpaired["required_trials_b"]
    assert paired["required_trials_a"] == closed and report["ok"] is True
    assert unpaired["mde"] <= 0.2 and unpaired["achieved_power"] >= DEFAULT_POWER
    low = build_report(0.5, 0.2, 40, design="unpaired")
    high = build_report(0.5, 0.2, 400, design="unpaired")
    assert low["ok"] is False and high["ok"] is True
    assert low["designs"]["unpaired"]["achieved_power"] < high["designs"]["unpaired"]["achieved_power"]
    warm = build_report(0.5, 0.2, rho=0.5, design="both")
    assert warm["designs"]["paired"]["required_trials_a"] < warm["designs"]["unpaired"]["required_trials_a"]
    up = build_report(0.2, 0.2, design="unpaired")
    down = build_report(0.2, -0.2, design="unpaired")
    assert down["designs"]["unpaired"]["required_trials_a"] < up["designs"]["unpaired"]["required_trials_a"]
    assert down["designs"]["unpaired"]["mde_direction"] == "-"
    split = build_report(0.5, 0.2, tasks=8, repeats=5, design="unpaired")
    row = split["designs"]["unpaired"]
    assert split["trials"] == 40 and row["required_repeats"] == math.ceil(closed / 8)
    assert row["required_tasks"] == math.ceil(closed / 5)
    solved = build_report(0.5, None, closed, design="unpaired")
    assert solved["ok"] is True and solved["designs"]["unpaired"]["mde"] <= 0.2
    assert build_report(0.5, None, 1, design="unpaired")["ok"] is False
    again = build_report(0.5, 0.2, 100, design="both")
    assert canon(again) == canon(build_report(0.5, 0.2, 100, design="both"))
    text = format_text(report)
    assert "design=unpaired" in text and "design=paired" in text and text.endswith("pooled across tasks")
    assert "ok=yes" in text


def _dst_faults() -> None:
    bad_plans = (
        lambda: build_report(1.2, 0.1),
        lambda: build_report(0.5, 0.0),
        lambda: build_report(0.9, 0.2),
        lambda: build_report(math.nan, 0.2),
        lambda: build_report(0.5, math.inf),
        lambda: build_report(0.5, 0.2, alpha=0.9, power=0.8),
        lambda: build_report(0.5, 0.2, design="paired", ratio=2.0),
        lambda: build_report(0.5, 0.2, design="paired", rho=1.0),
        lambda: build_report(0.5, 0.2, 10, max_trials=5),
        lambda: build_report(0.5, None),
        lambda: build_report(0.5, 0.2, design="sideways"),
        lambda: build_report(0.5, 0.2, tasks=1000, repeats=1000, max_trials=1000),
    )
    for plan in bad_plans:
        try:
            plan()
        except ValueError:
            continue
        raise AssertionError("invalid plan accepted")
    for bad in (math.nan, math.inf, 0.0, -1.0):
        try:
            build_report(0.5, 0.2, quantile=lambda _p, bad=bad: bad)
        except ValueError as exc:
            assert "quantile" in str(exc)
        else:
            raise AssertionError("bad quantile accepted")
    soft = build_report(0.5, 0.2, quantile=lambda _p: 1.0e6)
    assert soft["ok"] is False and soft["designs"]["unpaired"]["required_trials_a"] is None
    uneven = build_report(0.4, 0.1, ratio=2.0, design="unpaired")
    assert uneven["designs"]["unpaired"]["required_trials_b"] >= uneven["designs"]["unpaired"]["required_trials_a"]


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert "--json" in output and "--strict" in output and "--out" in output and "--effect" in output
    rejected = (
        (), ("--baseline", "2"), ("--effect", "0"), ("--effect", "nan"), ("--alpha", "0"),
        ("--power", "1"), ("--trials", "0"), ("--rho", "2"), ("--design", "nope"),
        ("--max-trials", "-3"), ("--ratio", "0"),
        ("--alpha", "0.9", "--power", "0.5", "--effect", "0.2"),
        ("--effect", "0.2", "--trials", "10", "--max-trials", "5"),
        ("--design", "paired", "--ratio", "2", "--effect", "0.2"),
    )
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(lambda: main(("--effect", "0.2", "--trials", "200", "--json")))
    assert code == 0 and errors == ""
    parsed = json.loads(output)
    assert output == canon(parsed) + "\n" and parsed["ok"] is True
    code, output, errors = _capture(lambda: main(("--effect", "0.2", "--trials", "5", "--strict", "--json")))
    assert code == 1 and errors == "" and json.loads(output)["ok"] is False
    code, output, errors = _capture(lambda: main(("--effect", "0.2", "--trials", "5", "--json")))
    assert code == 0 and errors == "" and json.loads(output)["ok"] is False
    target = root / "nested" / "power.json"
    code, output, errors = _capture(lambda: main(("--effect", "0.2", "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    stored = target.read_text(encoding="utf-8")
    assert stored == canon(json.loads(stored)) + "\n"
    code, output, errors = _capture(
        lambda: main(("--effect", "0.2", "--design", "paired", "--rho", "0.4", "--tasks", "8"))
    )
    assert code == 0 and errors == "" and "design=paired" in output and "required_repeats=" in output
    blocker = root / "blocked"
    blocker.write_text("x", encoding="utf-8")
    code, output, errors = _capture(lambda: main(("--effect", "0.2", "--out", str(blocker / "power.json"))))
    assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_formula()
    _dst_faults()
    _dst_cli(root)
    args = build_parser().parse_args(())
    assert args.baseline == DEFAULT_BASELINE and args.effect is None and args.trials is None
    assert args.tasks is None and args.repeats is None and args.ratio == DEFAULT_RATIO
    assert args.alpha == DEFAULT_ALPHA and args.power == DEFAULT_POWER and args.rho == DEFAULT_RHO
    assert args.design == DEFAULT_DESIGN and args.max_trials == MAX_TRIALS and args.out is None
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())

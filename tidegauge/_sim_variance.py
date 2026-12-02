from __future__ import annotations

import copy
import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import combinations, product
from math import comb
from random import Random
from statistics import NormalDist
from typing import Any

from tidegauge import variance as tv
from tidegauge.reliability import MAX_K, MAX_KS
from tidegauge.stats import Interval

Require = Callable[..., None]
Checks = dict[str, bool]
Rows = dict[str, Sequence[float | None]]
Tally = list[tuple[int, int, int]]
Estimator = Callable[[int, int, int], Fraction]
Patterns = set[tuple[int, ...]]

_NORMAL = NormalDist()
_TOL = 1e-9
_TASKS, _ROW, _HOLES, _HOLE_RATE = 6, 5, 8, 0.25
_COMBO_N, _COMBO_CASES, _UNBIASED_CASES, _PLAN_CASES = 9, 10, 3, 6
_ANCHOR_TRIPLE, _ANCHOR_BINOMIAL = (4, 1, 2), (4, 2, Fraction(1, 2))
_LEVELS = (0.0, 0.25, 0.5, 0.75, 1.0)
_DYADIC = tuple(step / 8 for step in range(-40, 41, 3))
_THRESHOLDS, _CONFIDENCES, _SCALES = (0.25, 0.5, 1.0), (0.8, 0.9, 0.95, 0.99), (2.0, 0.5, -4.0, 0.25)
_RHOS = (-1.0, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0)
_EFFECTS = (None, 0.125, 0.5, 1.0, 2.0)
_ERRORS = ((0.05, 0.8), (0.1, 0.9), (0.01, 0.8))
_BOUNDS = ("point", "lower_bound", "upper_bound")
_SS = ("total_ss", "between_ss", "within_ss")
_COUNTS = ("n_tasks", "dropped_tasks", "measured_count", "unmeasured_count")
_COUNTED = "measured-and-unmeasured-counts-match-the-matrix"
_ANCHOR_PLAN: dict[str, Any] = {"between_var": 1.0, "within_var": 2.0, "rho": 0.5, "budget": 240, "max_tasks": 40, "max_repeats": 6, "alpha": 0.05, "power": 0.8, "target_effect": 0.5}
_BAD_NUMBERS: tuple[Any, ...] = (math.nan, math.inf, -math.inf, True, False, None, "0.5")
_BAD_CONFIDENCE: tuple[Any, ...] = (0.0, 1.0, -0.5, 1.5, *_BAD_NUMBERS)
_BAD_VARIANCE: tuple[Any, ...] = (-0.125, 2.0 * tv.MAX_VALUE**2, 10**400, *_BAD_NUMBERS)
_BAD_RHO: tuple[Any, ...] = (-1.5, 1.0000001, 10**400, *_BAD_NUMBERS)
_BAD_TASKS: tuple[Any, ...] = (1, 0, tv.MAX_TASKS + 1, 2.0, True, None)
_BAD_REPEATS: tuple[Any, ...] = (0, tv.MAX_REPEATS + 1, 1.5, True, None)
_BAD_KS: tuple[Any, ...] = ([], (), [1, 1], [0], [-1], [MAX_K + 1], [True], [1.5], "1", None, {1}, list(range(1, MAX_KS + 2)), [None], [10**400])
_BAD_COUNTS: tuple[tuple[Any, Any, Any], ...] = ((0, 0, 0), (3, 0, 0), (3, 0, 4), (3, 4, 1), (3, -1, 1), (tv.MAX_REPEATS + 1, 0, 1), (MAX_K + 1, 0, MAX_K + 1), (True, 0, 1), (3, True, 1), (3, 0, True), (3.0, 0, 1), (3, 0, 1.0), (None, 0, 1), ("3", 0, 1), (10**400, 0, 1))
_ORACLES: tuple[tuple[str, Estimator], ...] = (("pass_at", lambda n, c, k: 1 - Fraction(comb(n - c, k), comb(n, k))), ("pass_pow", lambda n, c, k: Fraction(comb(c, k), comb(n, k))))


@dataclass(frozen=True)
class Impl:
    pass_at: Estimator = tv.pass_at_k
    pass_pow: Estimator = tv.pass_pow_k
    summarize: Callable[..., tv.ReliabilitySummary] = tv.summarize_reliability
    decompose: Callable[..., tv.VarianceDecomposition] = tv.decompose_variance
    plan: Callable[..., tv.PowerPlan] = tv.paired_power_plan


def _verdict(action: Callable[[], object]) -> str:
    try:
        action()
    except ValueError:
        return ""
    except Exception as error:
        return type(error).__name__
    return "accepted"


def _refusals(build: Callable[..., object], base: dict[str, Any], rejects: dict[str, Sequence[Any]]) -> list[str]:
    return [f"{field}={repr(bad)[:40]}: {kind}" for field, values in rejects.items() for bad in values
            if (kind := _verdict(lambda field=field, bad=bad: build(**{**base, field: bad})))]


def _merge(checks: Checks, more: Checks) -> None:
    for invariant, holds in more.items():
        checks[invariant] = checks.get(invariant, True) and holds


def _close(got: float, want: float) -> bool:
    return math.isclose(got, want, rel_tol=_TOL, abs_tol=1e-12)


def _same(got: object, want: object) -> bool:
    if isinstance(want, float):
        return isinstance(got, float) and _close(got, want)
    return type(got) is type(want) and got == want


def _same_interval(got: Interval | None, want: Interval | None) -> bool:
    if got is None or want is None:
        return got is None and want is None
    return _close(got.low, want.low) and _close(got.high, want.high)


def _untouched(action: Callable[[], Any], *inputs: object) -> tuple[Any, bool]:
    snapshot = copy.deepcopy(inputs)
    result = action()
    return result, repr(inputs) == repr(snapshot) and inputs == snapshot


def _matrix(rng: Random, levels: Sequence[float]) -> Rows:
    gap: list[float | None] = [None] * rng.randint(1, 2)
    holes = len(gap)
    rows: Rows = {f"task-{rng.randrange(10**6):06d}-gap": gap}
    for index in range(rng.randint(3, _TASKS)):
        protected = 2 if index < 2 else 0
        row: list[float | None] = [rng.choice(levels) for _ in range(rng.randint(max(1, protected), _ROW))]
        for slot in range(protected, len(row)):
            if holes < _HOLES and rng.random() < _HOLE_RATE:
                row[slot] = None
                holes += 1
        rows[f"task-{rng.randrange(10**6):06d}-{index}"] = row
    assert 1 <= holes <= _HOLES
    return rows


def _shuffled(rng: Random, matrix: Rows) -> Rows:
    names = rng.sample(list(matrix), len(matrix))
    return {name: (tuple if rng.random() < 0.5 else list)(rng.sample(list(matrix[name]), len(matrix[name]))) for name in names}


def _ks(rng: Random) -> list[int]:
    ks = rng.sample(range(1, _ROW + 2), rng.randint(1, 3))
    return ks if min(ks) <= 2 else [*ks, rng.choice((1, 2))]


def _zeroed(outcomes: Mapping[str, Sequence[float | None]]) -> Rows:
    return {name: [0.0 if entry is None else entry for entry in row] for name, row in outcomes.items()}


def _flat_decomposition(outcomes: Rows) -> tv.VarianceDecomposition:
    result = tv.decompose_variance(outcomes)
    flat = result.icc is not None
    return replace(result, deff=1.0 if flat else None, n_effective=float(result.measured_count) if flat else None, se_cluster=result.se_naive)


def _trial_wilson(outcomes: Rows, ks: Sequence[int], **options: Any) -> tv.ReliabilitySummary:
    summary = tv.summarize_reliability(outcomes, ks, **options)
    sizes = [len(row) - list(row).count(None) for row in outcomes.values()]
    rows = []
    for row in summary.rows:
        trials, estimates = sum(size for size in sizes if size >= row.k), {label: getattr(row, label) for label, _ in _ORACLES}
        rows.append(replace(row, **{label: estimate if estimate.point is None else replace(estimate, wilson=tv.wilson_interval(estimate.point, trials, summary.confidence))
                                    for label, estimate in estimates.items()}))
    return replace(summary, rows=tuple(rows))


def _rho_blind(**case: Any) -> tv.PowerPlan:
    blind: dict[str, Any] = {**case, "rho": 0.0}
    return replace(tv.paired_power_plan(**blind), rho=case["rho"])


def _unbiased(impl: Impl, n: int, k: int, p: Fraction) -> bool:
    weights = [comb(n, c) * p**c * (1 - p) ** (n - c) for c in range(n + 1)]
    at = sum((weight * impl.pass_at(n, c, k) for c, weight in enumerate(weights)), Fraction(0))
    pw = sum((weight * impl.pass_pow(n, c, k) for c, weight in enumerate(weights)), Fraction(0))
    return at == 1 - (1 - p) ** k and pw == p**k


def _combinatorics(impl: Impl, rng: Random) -> Checks:
    sizes = [rng.randint(1, _COMBO_N) for _ in range(_COMBO_CASES)]
    exact = at_ok = pow_ok = True
    for n, c, k in (_ANCHOR_TRIPLE, *((n, rng.randint(0, n), rng.randint(1, n)) for n in sizes)):
        subsets = list(combinations(rng.sample([True] * c + [False] * (n - c), n), k))
        at, pw = impl.pass_at(n, c, k), impl.pass_pow(n, c, k)
        exact = exact and type(at) is Fraction and type(pw) is Fraction
        at_ok = at_ok and at == Fraction(sum(map(any, subsets)), len(subsets))
        pow_ok = pow_ok and pw == Fraction(sum(map(all, subsets)), len(subsets))
    sizes = [rng.randint(2, _COMBO_N) for _ in range(_UNBIASED_CASES)]
    binomial = (_ANCHOR_BINOMIAL, *((n, rng.randint(2, n), Fraction(rng.randint(1, 9), 10)) for n in sizes))
    n = rng.randint(2, _COMBO_N)
    table = {(c, k): (impl.pass_at(n, c, k), impl.pass_pow(n, c, k)) for c in range(n + 1) for k in range(1, n + 1)}
    return {
        "estimates-are-exact-fractions": exact,
        "pass-at-k-equals-brute-force-subset-fraction": at_ok,
        "pass-pow-k-equals-brute-force-subset-fraction": pow_ok,
        "estimators-are-unbiased-under-the-binomial-model": all(_unbiased(impl, *case) for case in binomial),
        "pass-pow-k-at-most-pass-at-one-at-most-pass-at-k-in-unit-interval": all(0 <= table[c, k][1] <= table[c, 1][0] <= table[c, k][0] <= 1 for c, k in table),
        "k-equal-one-gives-the-plain-pass-rate": all(table[c, 1][0] == table[c, 1][1] == Fraction(c, n) for c in range(n + 1)),
        "estimates-nondecreasing-in-passes": all(table[c + 1, k][0] >= table[c, k][0] and table[c + 1, k][1] >= table[c, k][1] for c, k in table if c < n),
        "pass-at-k-nondecreasing-and-pass-pow-k-nonincreasing-in-k": all(table[c, k + 1][0] >= table[c, k][0] and table[c, k + 1][1] <= table[c, k][1] for c, k in table if k < n),
    }


def _mean(values: list[Fraction]) -> Fraction | None:
    return sum(values, Fraction(0)) / len(values) if values else None


def _wilson(p: Fraction, n: int, confidence: float) -> Interval:
    z = _NORMAL.inv_cdf(0.5 + confidence / 2.0)
    share, spread = float(p), z * z / n
    center = (share + spread / 2.0) / (1.0 + spread)
    half = z / (1.0 + spread) * math.sqrt(share * (1.0 - share) / n + spread / (4.0 * n))
    return Interval(max(0.0, min(center - half, share)), min(1.0, max(center + half, share)))


def _imputations(matrix: Rows) -> Patterns:
    owners = [index for index, row in enumerate(matrix.values()) for entry in row if entry is None]
    assert len(owners) <= _HOLES
    patterns = set()
    for bits in product((0, 1), repeat=len(owners)):
        extra = [0] * len(matrix)
        for owner, bit in zip(owners, bits, strict=True):
            extra[owner] += bit
        patterns.add(tuple(extra))
    return patterns


def _extremes(tally: Tally, k: int, est: Estimator, patterns: Patterns) -> tuple[Fraction, Fraction] | None:
    rows = [(index, m + u, c, u) for index, (m, c, u) in enumerate(tally) if m + u >= k]
    if not rows:
        return None
    scale = math.lcm(*(comb(n, k) for _, n, _, _ in rows))
    tables = [(index, [est(n, c + j, k) * scale for j in range(u + 1)]) for index, n, c, u in rows]
    assert all(value.denominator == 1 for _, table in tables for value in table)
    sums = [sum(table[extra[index]].numerator for index, table in tables) for extra in patterns]
    return Fraction(min(sums), scale * len(rows)), Fraction(max(sums), scale * len(rows))


def _estimate_checks(got: tv.ReliabilityEstimate, est: Estimator, tally: Tally, k: int, extremes: Any, confidence: float) -> Checks:
    eligible = [(m, c) for m, c, _ in tally if m >= k]
    attempted = [(m + u, c, u) for m, c, u in tally if m + u >= k]
    point = _mean([est(m, c, k) for m, c in eligible])
    lower = _mean([est(n, c, k) for n, c, _ in attempted])
    upper = _mean([est(n, c + u, k) for n, c, u in attempted])
    wilson = None if point is None else _wilson(point, len(eligible), confidence)
    envelope = None
    if lower is not None and upper is not None:
        envelope = Interval(_wilson(lower, len(attempted), confidence).low, _wilson(upper, len(attempted), confidence).high)
    p, lo, hi, w, env = got.point, got.lower_bound, got.upper_bound, got.wilson, got.envelope
    checks = {
        "row-values-match-independent-recomputation": (p, lo, hi) == (point, lower, upper),
        "every-imputation-lies-within-the-bounds-and-both-ends-are-attained": extremes == (None if lo is None or hi is None else (lo, hi)),
        "wilson-matches-independent-formula-on-eligible-task-count": _same_interval(w, wilson),
        "envelope-matches-independent-formula-on-attempted-task-count": _same_interval(env, envelope),
    }
    if p is not None and lo is not None and hi is not None and len(eligible) == len(attempted):
        checks["point-within-bounds-when-every-attempted-task-is-eligible"] = lo <= p <= hi
    if p is not None and w is not None and eligible:
        narrow = tv.wilson_interval(p, 4 * len(eligible), confidence)
        checks["wilson-contains-the-point-inside-the-unit-interval"] = 0.0 <= w.low <= float(p) <= w.high <= 1.0
        checks["wilson-for-n-tasks-is-at-least-as-wide-as-for-four-n"] = w.high - w.low >= narrow.high - narrow.low - 1e-12
    if lo is not None and hi is not None and env is not None:
        checks["envelope-covers-the-imputation-bounds"] = env.low <= float(lo) and float(hi) <= env.high
    return checks


def _ordered(low: Fraction | None, high: Fraction | None) -> bool:
    if low is None or high is None:
        return low is None and high is None
    return 0 <= low <= high <= 1


def _reliability(impl: Impl, rng: Random) -> Checks:
    matrix, ks = _matrix(rng, _LEVELS), _ks(rng)
    threshold, confidence = rng.choice(_THRESHOLDS), rng.choice(_CONFIDENCES)
    summary, kept = _untouched(lambda: impl.summarize(matrix, ks, threshold=threshold, confidence=confidence), matrix, ks)
    again = impl.summarize(_shuffled(rng, matrix), tuple(reversed(ks)), threshold=threshold, confidence=confidence)
    tally = [(len(row) - row.count(None), sum(x is not None and x >= threshold for x in row), row.count(None)) for row in matrix.values()]
    entries = sum(map(len, matrix.values()))
    measured, passes = sum(m for m, _, _ in tally), sum(c for _, c, _ in tally)
    counts = (summary.task_count, summary.measured_count, summary.unmeasured_count)
    checks = {
        _COUNTED: counts == (len(matrix), measured, entries - measured) and summary.measured_count + summary.unmeasured_count == entries,
        "pass-rate-equals-passes-over-measured-trials": summary.pass_count == passes and summary.pass_rate == Fraction(passes, measured),
        "summary-echoes-threshold-and-confidence": (summary.threshold, summary.confidence) == (threshold, confidence),
        "rows-come-out-in-ascending-k": tuple(row.k for row in summary.rows) == tuple(sorted(ks)),
        "result-invariant-to-task-and-trial-order": again == summary,
        "caller-inputs-are-never-mutated": kept,
        "eligible-and-attempted-counts-match-the-matrix": True,
        "pass-pow-never-exceeds-pass-at-in-a-row": True,
    }
    patterns = _imputations(matrix)
    for row in summary.rows:
        k = row.k
        counts = (sum(m >= k for m, _, _ in tally), sum(m + u >= k for m, _, u in tally))
        checks["eligible-and-attempted-counts-match-the-matrix"] &= (row.eligible_tasks, row.attempted_tasks) == counts
        checks["pass-pow-never-exceeds-pass-at-in-a-row"] &= all(_ordered(getattr(row.pass_pow, bound), getattr(row.pass_at, bound)) for bound in _BOUNDS)
        for label, est in _ORACLES:
            _merge(checks, _estimate_checks(getattr(row, label), est, tally, k, _extremes(tally, k, est, patterns), confidence))
    return checks


def _anova(matrix: Rows) -> dict[str, object]:
    groups = [[Fraction(x) for x in row if x is not None] for row in matrix.values()]
    kept = [group for group in groups if group]
    a, n = len(kept), sum(map(len, kept))
    grand = sum((x for group in kept for x in group), Fraction(0)) / n
    means = [sum(group, Fraction(0)) / len(group) for group in kept]
    total = sum(((x - grand) ** 2 for group in kept for x in group), Fraction(0))
    within = sum(((x - mean) ** 2 for group, mean in zip(kept, means, strict=True) for x in group), Fraction(0))
    between = sum((len(group) * (mean - grand) ** 2 for group, mean in zip(kept, means, strict=True)), Fraction(0))
    residual = sum((sum((x - grand for x in group), Fraction(0)) ** 2 for group in kept), Fraction(0))
    squares = sum(len(group) ** 2 for group in kept)
    between_ms, within_ms = between / (a - 1), within / (n - a)
    n0 = (n - Fraction(squares, n)) / (a - 1)
    between_var = max(Fraction(0), (between_ms - within_ms) / n0)
    icc = None if between_var + within_ms == 0 else between_var / (between_var + within_ms)
    cluster = Fraction(squares, n)
    deff = None if icc is None else 1 + (cluster - 1) * icc
    return {
        "n_tasks": a, "dropped_tasks": len(groups) - a, "measured_count": n, "unmeasured_count": sum(list(row).count(None) for row in matrix.values()),
        "repeats_min": min(map(len, kept)), "repeats_max": max(map(len, kept)), "grand_mean": float(grand), "total_ss": total, "between_ss": between,
        "within_ss": within, "df_between": a - 1, "df_within": n - a, "between_ms": float(between_ms), "within_ms": float(within_ms), "n0": float(n0),
        "between_var": float(between_var), "within_var": float(within_ms), "icc": None if icc is None else float(icc), "cluster_size": float(cluster),
        "deff": None if deff is None else float(deff), "n_effective": None if deff is None else float(n / deff),
        "se_naive": math.sqrt(float(total / ((n - 1) * n))), "se_cluster": math.sqrt(float(Fraction(a, a - 1) * residual)) / n,
    }


def _mismatches(result: tv.VarianceDecomposition, matrix: Rows) -> set[str]:
    return {name for name, want in _anova(matrix).items() if not _same(getattr(result, name), want)}


def _postconditions(result: tv.VarianceDecomposition) -> Checks:
    icc, deff, effective, cluster = result.icc, result.deff, result.n_effective, result.cluster_size
    together = "icc-design-effect-and-effective-count-are-none-together"
    if icc is None or deff is None or effective is None:
        return {together: icc is None and deff is None and effective is None}
    return {
        together: True,
        "icc-in-unit-interval-and-design-effect-between-one-and-cluster-size": 0.0 <= icc <= 1.0 and 1.0 - _TOL <= deff <= cluster * (1.0 + _TOL) and cluster <= result.repeats_max * (1.0 + _TOL),
        "effective-count-equals-measured-count-over-design-effect": _close(effective, result.measured_count / deff) and effective <= result.measured_count * (1.0 + _TOL),
    }


def _sums(result: tv.VarianceDecomposition) -> tuple[Fraction, ...]:
    return tuple(getattr(result, name) for name in _SS)


def _transformed(impl: Impl, rng: Random, matrix: Rows, result: tv.VarianceDecomposition) -> Checks:
    shift, scale = rng.choice(_DYADIC), rng.choice(_SCALES)
    moved = impl.decompose({name: [None if x is None else x + shift for x in row] for name, row in matrix.items()})
    grown = impl.decompose({name: [None if x is None else x * scale for x in row] for name, row in matrix.items()})
    clean = {name: [x for x in row if x is not None] for name, row in matrix.items() if any(x is not None for x in row)}
    dropped = sum(all(x is None for x in row) for row in matrix.values())
    holes = sum(list(row).count(None) for row in matrix.values())
    return {
        "shifting-all-values-keeps-every-sum-of-squares": _sums(moved) == _sums(result),
        "scaling-all-values-by-s-scales-every-sum-of-squares-by-s-squared": _sums(grown) == tuple(value * Fraction(scale) ** 2 for value in _sums(result)),
        "unmeasured-entries-and-empty-tasks-are-counted-never-used-as-zeros": result.dropped_tasks == dropped >= 1 and result.unmeasured_count == holes and impl.decompose(clean) == replace(result, dropped_tasks=0, unmeasured_count=0),
    }


def _constructed(impl: Impl, rng: Random) -> Checks:
    tasks, repeats = rng.randint(2, 5), rng.randint(2, 4)
    means = [step / 4 for step in rng.sample(range(-20, 21), tasks)]
    flat = impl.decompose({f"z{index}": [mean] * repeats for index, mean in enumerate(means)})
    count = tasks * repeats
    first = rng.choice(_DYADIC)
    singles: Rows = {"s0": [first, first + 0.5], **{f"s{index}": [rng.choice(_DYADIC)] for index in range(1, rng.randint(3, 6))}}
    lone = impl.decompose(singles)
    value = rng.choice(_DYADIC)
    constant = impl.decompose({"c0": [value, value], "c1": [value], "c2": [value, None, value]})
    return {
        "zero-within-noise-gives-icc-one-and-design-effect-equal-to-cluster-size": flat.icc == 1.0 and flat.within_ss == 0 and flat.deff is not None and flat.n_effective is not None and _close(flat.deff, flat.cluster_size) and _close(flat.cluster_size, repeats) and _close(flat.n_effective, tasks),
        "zero-noise-balanced-cluster-to-naive-variance-ratio-is-n-minus-one-over-a-minus-one": flat.se_naive > 0 and _close(flat.se_cluster**2 / flat.se_naive**2, (count - 1) / (tasks - 1)),
        "singleton-heavy-data-with-one-extra-repeat-matches-oracle": (lone.df_within, lone.repeats_min, lone.repeats_max) == (1, 1, 2) and not _mismatches(lone, singles),
        "constant-values-give-no-icc": constant.icc is None and constant.deff is None and constant.n_effective is None and not any(_sums(constant)),
    }


def _decomposition(impl: Impl, rng: Random) -> Checks:
    matrix = _matrix(rng, _DYADIC)
    result, kept = _untouched(lambda: impl.decompose(matrix), matrix)
    wrong = _mismatches(result, matrix)
    split = abs(float(result.total_ss) - (float(result.between_ss) + float(result.within_ss))) <= _TOL * (1.0 + float(result.total_ss))
    checks = {
        _COUNTED: not wrong & set(_COUNTS),
        "sum-of-squares-match-independent-two-pass-oracle": not wrong & set(_SS),
        "estimates-match-independent-oracle": not wrong,
        "total-sum-of-squares-splits-exactly": result.total_ss == result.between_ss + result.within_ss and min(_sums(result)) >= 0 and split,
        "result-invariant-to-task-and-trial-order": impl.decompose(_shuffled(rng, matrix)) == result,
        "caller-inputs-are-never-mutated": kept,
    }
    _merge(checks, _postconditions(result))
    _merge(checks, _transformed(impl, rng, matrix, result))
    _merge(checks, _constructed(impl, rng))
    return checks


def _candidates(case: dict[str, Any]) -> list[tuple[int, int]]:
    top = min(case["max_repeats"], case["budget"] // 4)
    return [(k, min(case["max_tasks"], case["budget"] // (2 * k))) for k in range(1, top + 1)]


def _unit(case: dict[str, Any], design: str, k: int) -> Fraction:
    gap = 1 - Fraction(case["rho"]) if design == "paired" else Fraction(1)
    return 2 * (Fraction(case["between_var"]) * gap + Fraction(case["within_var"]) / k)


def _best(case: dict[str, Any], design: str) -> tuple[Fraction, int, int, int]:
    return min((_unit(case, design, k) / n, 2 * n * k, k, n) for k, n in _candidates(case))


def _needed(case: dict[str, Any], design: str, multiplier: float) -> tuple[int, int, int] | None:
    if case["target_effect"] is None:
        return None
    scale = Fraction(multiplier) ** 2 / Fraction(case["target_effect"]) ** 2
    needs = [(k, max(2, math.ceil(scale * _unit(case, design, k)))) for k, _ in _candidates(case)]
    options = [(2 * n * k, k, n) for k, n in needs if n <= case["max_tasks"] and 2 * n * k <= case["budget"]]
    return min(options) if options else None


def _design_checks(case: dict[str, Any], design: str, got: tv.DesignPlan, multiplier: float) -> Checks:
    variance, _, k, n = _best(case, design)
    se = math.sqrt(float(variance))
    spread = tv.difference_se(design, case["between_var"], case["within_var"], case["rho"], got.tasks, got.repeats)
    checks = {
        "chosen-design-is-the-brute-force-argmin-with-tie-breaks": (got.design, got.tasks, got.repeats) == (design, n, k),
        "rollouts-equal-two-tasks-times-repeats-within-budget": got.rollouts == 2 * got.tasks * got.repeats <= case["budget"],
        "standard-error-and-mde-match-independent-formula": _close(got.se, se) and _close(got.mde, multiplier * se),
        "difference-se-matches-independent-formula": _close(spread, math.sqrt(float(_unit(case, design, got.repeats) / got.tasks))),
        "required-design-is-the-fewest-rollouts-feasible-candidate": (got.required_rollouts, got.required_repeats, got.required_tasks) == (_needed(case, design, multiplier) or (None, None, None)),
    }
    tasks, repeats, rollouts, target = got.required_tasks, got.required_repeats, got.required_rollouts, case["target_effect"]
    if tasks is not None and repeats is not None and rollouts is not None and target is not None:
        meets = Fraction(multiplier) ** 2 * _unit(case, design, repeats) / tasks <= Fraction(target) ** 2
        checks["required-design-meets-the-target-within-budget-and-task-cap"] = meets and rollouts == 2 * tasks * repeats <= case["budget"] and tasks <= case["max_tasks"]
    return checks


def _plan_checks(impl: Impl, case: dict[str, Any]) -> Checks:
    plan = impl.plan(**case)
    bigger = impl.plan(**{**case, "budget": min(tv.MAX_BUDGET, 2 * case["budget"])})
    multiplier = _NORMAL.inv_cdf(1.0 - case["alpha"] / 2.0) + _NORMAL.inv_cdf(case["power"])
    v_paired, v_unpaired = _best(case, "paired")[0], _best(case, "unpaired")[0]
    reduction = 0.0 if v_unpaired == 0 else float(1 - v_paired / v_unpaired)
    rho, paired, unpaired, cut = case["rho"], plan.paired.se, plan.unpaired.se, plan.variance_reduction
    checks = {
        "plan-echoes-its-inputs": all(getattr(plan, name) == value for name, value in case.items()),
        "multiplier-is-the-two-sided-normal-quantile-sum": plan.multiplier == multiplier,
        "paired-se-ordered-by-the-sign-of-rho": (rho <= 0 or paired <= unpaired) and (rho >= 0 or paired >= unpaired) and (rho != 0 or paired == unpaired),
        "variance-reduction-matches-oracle-and-has-the-sign-of-rho": _close(cut, reduction) and (case["between_var"] == 0 or (cut > 0) - (cut < 0) == (rho > 0) - (rho < 0)),
        "recommendation-follows-the-smaller-variance": plan.recommended == ("paired" if v_paired <= v_unpaired else "unpaired"),
        "mde-nonincreasing-as-budget-grows": all(getattr(bigger, design).mde <= getattr(plan, design).mde * (1.0 + _TOL) for design in tv.DESIGNS),
    }
    for design in tv.DESIGNS:
        _merge(checks, _design_checks(case, design, getattr(plan, design), multiplier))
    return checks


def _plan_case(rng: Random) -> dict[str, Any]:
    alpha, power = rng.choice(_ERRORS)
    return {"between_var": rng.randint(0, 24) / 8, "within_var": rng.randint(0, 24) / 8, "rho": rng.choice(_RHOS), "budget": rng.randint(4, 400),
            "max_tasks": rng.randint(2, 60), "max_repeats": rng.randint(1, 12), "alpha": alpha, "power": power, "target_effect": rng.choice(_EFFECTS)}


def _planner(impl: Impl, rng: Random) -> Checks:
    checks: Checks = {}
    for case in (dict(_ANCHOR_PLAN), *(_plan_case(rng) for _ in range(_PLAN_CASES))):
        _merge(checks, _plan_checks(impl, case))
    return checks


_SECTIONS: dict[str, Callable[[Impl, Random], Checks]] = {"combinatorics": _combinatorics, "reliability": _reliability, "decomposition": _decomposition, "planner": _planner}
_MUTANTS: tuple[tuple[str, Impl, tuple[tuple[str, str], ...]], ...] = (
    ("biased-plug-in-estimator", Impl(pass_at=lambda n, c, k: 1 - (1 - Fraction(c, n)) ** k, pass_pow=lambda n, c, k: Fraction(c, n) ** k),
     (("combinatorics", "estimators-are-unbiased-under-the-binomial-model"), ("combinatorics", "pass-at-k-equals-brute-force-subset-fraction"),
      ("combinatorics", "pass-pow-k-equals-brute-force-subset-fraction"))),
    ("unmeasured-as-zero", Impl(summarize=lambda outcomes, ks, **options: tv.summarize_reliability(_zeroed(outcomes), ks, **options),
                                decompose=lambda outcomes: tv.decompose_variance(_zeroed(outcomes))),
     (("reliability", _COUNTED), ("decomposition", _COUNTED))),
    ("dropped-clustering-penalty", Impl(summarize=_trial_wilson, decompose=_flat_decomposition),
     (("reliability", "wilson-matches-independent-formula-on-eligible-task-count"),
      ("decomposition", "zero-within-noise-gives-icc-one-and-design-effect-equal-to-cluster-size"))),
    ("planner-ignores-rho", Impl(plan=_rho_blind),
     (("planner", "standard-error-and-mde-match-independent-formula"), ("planner", "variance-reduction-matches-oracle-and-has-the-sign-of-rho"))),
)


def _sections(seed: int, require: Require) -> None:
    for section, check in _SECTIONS.items():
        for invariant, holds in check(Impl(), Random(f"{seed}:variance:{section}")).items():
            require(f"variance/{section}", invariant, holds)
    caught = 0
    for name, mutant, targets in _MUTANTS:
        results = {section: _SECTIONS[section](mutant, Random(f"{seed}:variance:{section}")) for section in dict.fromkeys(s for s, _ in targets)}
        broken = sorted(f"{section}:{key}" for section, checks in results.items() for key, holds in checks.items() if not holds)
        hit = all(results[section].get(invariant) is False for section, invariant in targets)
        caught += hit
        require(f"variance/mutant/{name}", f"mutant-{name}-is-caught", hit, f"broke {broken}")
    require("variance/mutant", "every-seeded-mutant-caught", caught == len(_MUTANTS) == 4, f"{caught}/{len(_MUTANTS)} caught")


def _bad_matrices() -> list[Any]:
    good = [1.0, 0.0]
    rows: list[Any] = ["10", b"10", {1.0, 0.0}, {0: 1.0}, (x for x in good), None, 1.0, [0.0] * (tv.MAX_REPEATS + 1)]
    entries: list[Any] = [math.nan, math.inf, -math.inf, True, False, "0.5", 10**400, -(10**400), 2.0 * tv.MAX_VALUE, -2.0 * tv.MAX_VALUE,
                          int(tv.MAX_VALUE) + 1, [1.0], complex(1.0, 0.0), Fraction(1, 3)]
    shapes: list[Any] = [None, "ab", 5, [("a", good)], {}, {"a": [], "b": good}, {"": good, "b": good}, {"x" * (tv.MAX_NAME_LENGTH + 1): good, "b": good}, {7: good, "b": good}]
    return [*shapes, *({"a": row, "b": good} for row in rows), *({"a": [1.0, bad], "b": good} for bad in entries)]


def _boundaries() -> list[str]:
    edge: Rows = {"a" * tv.MAX_NAME_LENGTH: [tv.MAX_VALUE, -tv.MAX_VALUE, None], "b": (0, 1)}
    wide: dict[str, Any] = {**_ANCHOR_PLAN, "between_var": tv.MAX_VALUE**2, "within_var": tv.MAX_VALUE**2, "rho": -1.0, "budget": tv.MAX_BUDGET, "max_tasks": tv.MAX_TASKS, "max_repeats": 8}
    actions: tuple[Callable[[], object], ...] = (lambda: tv.decompose_variance(edge), lambda: tv.summarize_reliability(edge, list(range(1, MAX_KS + 1))), lambda: tv.pass_at_k(tv.MAX_REPEATS, 1, MAX_K),
                                                 lambda: tv.pass_pow_k(tv.MAX_REPEATS, tv.MAX_REPEATS, MAX_K), lambda: tv.wilson_interval(1.0, tv.MAX_TRIALS, 0.5), lambda: tv.paired_power_plan(**wide))
    return [_verdict(action) for action in actions]


def _rejections(require: Require) -> None:
    step = "variance/reject"
    thin: list[Any] = [{"a": [1.0, 2.0]}, {"a": [1.0, 2.0], "b": [None, None]}, {"a": [1.0, None], "b": [2.0]}, {"a": [None], "b": [None]}]
    kept = _refusals(tv.decompose_variance, {}, {"outcomes": [*_bad_matrices(), *thin]})
    require(step, "invalid-decomposition-input-raises-value-error", not kept, ", ".join(kept[:6]))
    base: dict[str, Any] = {"outcomes": {"a": [1.0, 0.0], "b": [0.5, None]}, "ks": [1], "threshold": 1.0, "confidence": 0.95}
    kept = _refusals(tv.summarize_reliability, base, {"outcomes": _bad_matrices(), "ks": (*_BAD_KS, iter([1])), "threshold": _BAD_NUMBERS, "confidence": _BAD_CONFIDENCE})
    require(step, "invalid-summary-input-raises-value-error", not kept, ", ".join(kept[:6]))
    kept = [f"{bad!r:.40}: {kind}" for bad in _BAD_COUNTS for estimator in (tv.pass_at_k, tv.pass_pow_k)
            if (kind := _verdict(lambda bad=bad, estimator=estimator: estimator(*bad)))]
    require(step, "invalid-estimator-counts-raise-value-error", not kept, ", ".join(kept[:6]))
    rejects: dict[str, Sequence[Any]] = {"p": (-0.1, 1.1, Fraction(3, 2), Fraction(-1, 2), 10**400, *_BAD_NUMBERS), "n": (0, -1, tv.MAX_TRIALS + 1, 1.5, True, None, "3"), "confidence": _BAD_CONFIDENCE}
    kept = _refusals(tv.wilson_interval, {"p": Fraction(1, 2), "n": 10, "confidence": 0.95}, rejects)
    require(step, "invalid-wilson-input-raises-value-error", not kept, ", ".join(kept[:6]))
    common: dict[str, Sequence[Any]] = {"between_var": _BAD_VARIANCE, "within_var": _BAD_VARIANCE, "rho": _BAD_RHO}
    spread = {"design": "paired", "between_var": 1.0, "within_var": 1.0, "rho": 0.5, "tasks": 10, "repeats": 2}
    kept = _refusals(tv.difference_se, spread, {**common, "design": ("", "PAIRED", "both", None, 3), "tasks": _BAD_TASKS, "repeats": _BAD_REPEATS})
    require(step, "invalid-difference-se-input-raises-value-error", not kept, ", ".join(kept[:6]))
    rejects = {**common, "budget": (3, 0, -4, tv.MAX_BUDGET + 1, 4.0, True, None, 10**400), "max_tasks": _BAD_TASKS, "max_repeats": _BAD_REPEATS, "alpha": (0.0, 0.8, 0.9, 1.0, *_BAD_NUMBERS),
               "power": (0.05, 0.01, 1.0, 1.5, *_BAD_NUMBERS), "target_effect": (0.0, -0.5, 2.0 * tv.MAX_VALUE, 10**400, math.nan, math.inf, True, "1")}
    kept = _refusals(tv.paired_power_plan, _ANCHOR_PLAN, rejects)
    require(step, "invalid-planner-input-raises-value-error", not kept, ", ".join(kept[:6]))
    verdicts = _boundaries()
    require(step, "boundary-inputs-are-accepted", verdicts == ["accepted"] * len(verdicts), str(verdicts))


def _trace(seed: int) -> str:
    rng = Random(f"{seed}:variance:trace")
    record = (tv.decompose_variance(_matrix(rng, _DYADIC)), tv.summarize_reliability(_matrix(rng, _LEVELS), _ks(rng), threshold=rng.choice(_THRESHOLDS)),
              tv.paired_power_plan(**_plan_case(rng)))
    return hashlib.sha256(repr(record).encode()).hexdigest()


def run_checks(seed: int, require_fn: Require) -> None:
    assert type(seed) is int and 0 <= seed < 2**64
    _sections(seed, require_fn)
    _rejections(require_fn)
    first, second, other = _trace(seed), _trace(seed), _trace((seed + 1) % 2**64)
    require_fn("variance/determinism", "same-seed-gives-the-same-digest", first == second, f"{first} versus {second}")
    require_fn("variance/determinism", "another-seed-gives-another-digest", first != other)

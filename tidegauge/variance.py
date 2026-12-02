from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence, Sized
from dataclasses import dataclass
from fractions import Fraction

from tidegauge.reliability import MAX_K, MAX_KS
from tidegauge.stats import Interval, z_quantile

MAX_TASKS = 100_000
MAX_REPEATS = 10_000
MAX_TRIALS = 1_000_000
MAX_VALUE = 1e9
MAX_NAME_LENGTH = 256
MAX_BUDGET = 1_000_000_000
MAX_VARIANCE = MAX_VALUE**2
MAX_FLOAT = 1.7976931348623157e308
MAX_SHOWN_BITS = 64
MAX_SHOWN_CHARS = 80
DESIGNS = ("paired", "unpaired")

Matrix = Mapping[str, Sequence[float | None]]
Group = tuple[tuple[int, int, int], int]
Item = tuple[int, int, int]


def _shown(value: object) -> str:
    if value is None or isinstance(value, (bool, float)):
        return repr(value)
    if isinstance(value, int):
        return repr(value) if value.bit_length() <= MAX_SHOWN_BITS else f"an integer of {value.bit_length()} bits"
    if isinstance(value, str):
        return repr(value[:MAX_SHOWN_CHARS]) + ("..." if len(value) > MAX_SHOWN_CHARS else "")
    size = f" of {len(value)} entries" if isinstance(value, Sized) else ""
    return f"a {type(value).__name__}{size}"


def _number(
    label: str, value: object, low: float, high: float, *, open_low: bool = False, open_high: bool = False
) -> float:
    assert math.isfinite(low) and math.isfinite(high) and low <= high
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not (low < value or (value == low and not open_low))
        or not (value < high or (value == high and not open_high))
    ):
        left, right = "(" if open_low else "[", ")" if open_high else "]"
        raise ValueError(f"{label} needs a finite number in {left}{low:g}, {high:g}{right}. It got {_shown(value)}")
    number = float(value)
    assert math.isfinite(number)
    return number


def _whole(label: str, value: object, low: int, high: int) -> int:
    assert low <= high
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} needs a whole number from {low} to {high}. It got {_shown(value)}")
    return value


@dataclass(frozen=True, slots=True)
class _Task:
    name: str
    measured: tuple[float, ...]
    unmeasured: int


def _trials(name: str, trials: object) -> _Task:
    if not isinstance(trials, (list, tuple)) or not 1 <= len(trials) <= MAX_REPEATS:
        raise ValueError(f"task {name!r} needs a list or tuple of 1 to {MAX_REPEATS} outcomes. It got {_shown(trials)}")
    measured: list[float] = []
    unmeasured = 0
    for index, value in enumerate(trials):
        if value is None:
            unmeasured += 1
        else:
            measured.append(_number(f"outcome {index} of task {name!r}", value, -MAX_VALUE, MAX_VALUE))
    measured.sort()
    task = _Task(name, tuple(measured), unmeasured)
    assert len(task.measured) + task.unmeasured == len(trials)
    return task


def _matrix(outcomes: object) -> tuple[_Task, ...]:
    if not isinstance(outcomes, Mapping) or not 1 <= len(outcomes) <= MAX_TASKS:
        raise ValueError(f"outcomes needs a mapping of 1 to {MAX_TASKS} tasks. It got {_shown(outcomes)}")
    names = list(outcomes.keys())
    assert len(names) == len(outcomes)
    for name in names:
        if not isinstance(name, str) or not 1 <= len(name) <= MAX_NAME_LENGTH:
            raise ValueError(f"a task name needs 1 to {MAX_NAME_LENGTH} characters. It got {_shown(name)}")
    tasks: list[_Task] = []
    total = 0
    for name in sorted(names):
        task = _trials(name, outcomes[name])
        total += len(task.measured) + task.unmeasured
        if total > MAX_TRIALS:
            raise ValueError(f"outcomes needs at most {MAX_TRIALS} trials in total")
        tasks.append(task)
    assert len(tasks) == len(names)
    return tuple(tasks)


@dataclass(frozen=True, slots=True)
class VarianceDecomposition:
    n_tasks: int
    dropped_tasks: int
    measured_count: int
    unmeasured_count: int
    repeats_min: int
    repeats_max: int
    grand_mean: float
    total_ss: Fraction
    between_ss: Fraction
    within_ss: Fraction
    df_between: int
    df_within: int
    between_ms: float
    within_ms: float
    n0: float
    between_var: float
    within_var: float
    icc: float | None
    cluster_size: float
    deff: float | None
    n_effective: float | None
    se_naive: float
    se_cluster: float


@dataclass(frozen=True, slots=True)
class _Anova:
    counts: tuple[int, ...]
    totals: tuple[Fraction, ...]
    grand_total: Fraction
    total_ss: Fraction
    between_ss: Fraction
    within_ss: Fraction


def _exact_sums(values: tuple[float, ...]) -> tuple[Fraction, Fraction]:
    assert values
    ratios = [value.as_integer_ratio() for value in values]
    scale = max(denominator for _, denominator in ratios)
    assert all(scale % denominator == 0 for _, denominator in ratios)
    scaled = [numerator * (scale // denominator) for numerator, denominator in ratios]
    return Fraction(sum(scaled), scale), Fraction(sum(value * value for value in scaled), scale * scale)


def _anova(kept: Sequence[_Task]) -> _Anova:
    counts = tuple(len(task.measured) for task in kept)
    sums = [_exact_sums(task.measured) for task in kept]
    totals = tuple(total for total, _ in sums)
    grand_total = sum(totals, Fraction(0))
    squares = sum((square for _, square in sums), Fraction(0))
    by_size: dict[int, Fraction] = {}
    for total, count in zip(totals, counts, strict=True):
        by_size[count] = by_size.get(count, Fraction(0)) + total * total
    task_ss = sum((square / count for count, square in by_size.items()), Fraction(0))
    correction = grand_total * grand_total / sum(counts)
    anova = _Anova(counts, totals, grand_total, squares - correction, task_ss - correction, squares - task_ss)
    assert anova.total_ss == anova.between_ss + anova.within_ss
    assert anova.total_ss >= 0 and anova.between_ss >= 0 and anova.within_ss >= 0
    return anova


def _cluster_se(anova: _Anova) -> float:
    a, big_n = len(anova.counts), sum(anova.counts)
    mean = anova.grand_total / big_n
    spread = sum(((total - count * mean) ** 2 for total, count in zip(anova.totals, anova.counts, strict=True)), Fraction(0))
    assert spread >= 0
    return math.sqrt(float(Fraction(a, a - 1) * spread)) / big_n


def decompose_variance(outcomes: Matrix) -> VarianceDecomposition:
    tasks = _matrix(outcomes)
    kept = [task for task in tasks if task.measured]
    a = len(kept)
    big_n = sum(len(task.measured) for task in kept)
    if a < 2 or big_n - a < 1:
        raise ValueError("decompose_variance needs 2 tasks with a measured trial and 1 task with 2 or more measured trials")
    anova = _anova(kept)
    between_ms = anova.between_ss / (a - 1)
    within_ms = anova.within_ss / (big_n - a)
    s2 = sum(count * count for count in anova.counts)
    n0 = (big_n - Fraction(s2, big_n)) / (a - 1)
    assert n0 > 0
    between_var = max(Fraction(0), (between_ms - within_ms) / n0)
    cluster_size = Fraction(s2, big_n)
    pooled = between_var + within_ms
    icc = None if pooled == 0 else between_var / pooled
    deff = None if icc is None else 1 + (cluster_size - 1) * icc
    n_effective = None if deff is None else big_n / deff
    assert 1 <= cluster_size <= max(anova.counts)
    assert icc is None or 0 <= icc <= 1
    assert deff is None or 1 <= deff <= cluster_size
    assert n_effective is None or n_effective <= big_n
    unmeasured = sum(task.unmeasured for task in tasks)
    se_naive = math.sqrt(float(anova.total_ss / ((big_n - 1) * big_n)))
    return VarianceDecomposition(
        a, len(tasks) - a, big_n, unmeasured, min(anova.counts), max(anova.counts), float(anova.grand_total / big_n),
        anova.total_ss, anova.between_ss, anova.within_ss, a - 1, big_n - a, float(between_ms), float(within_ms), float(n0),
        float(between_var), float(within_ms), _optional_float(icc), float(cluster_size), _optional_float(deff),
        _optional_float(n_effective), se_naive, _cluster_se(anova),
    )


def _optional_float(value: Fraction | None) -> float | None:
    return None if value is None else float(value)


def _pass_at(n: int, c: int, k: int) -> Fraction:
    assert 1 <= k <= n and 0 <= c <= n
    value = 1 - Fraction(math.comb(n - c, k), math.comb(n, k))
    assert 0 <= value <= 1
    return value


def _pass_pow(n: int, c: int, k: int) -> Fraction:
    assert 1 <= k <= n and 0 <= c <= n
    value = Fraction(math.comb(c, k), math.comb(n, k))
    assert 0 <= value <= 1
    return value


def _reliability_args(n: object, c: object, k: object) -> tuple[int, int, int]:
    trials = _whole("n", n, 1, MAX_REPEATS)
    draws = _whole("k", k, 1, min(trials, MAX_K))
    passes = _whole("c", c, 0, trials)
    return trials, passes, draws


def pass_at_k(n: int, c: int, k: int) -> Fraction:
    return _pass_at(*_reliability_args(n, c, k))


def pass_pow_k(n: int, c: int, k: int) -> Fraction:
    return _pass_pow(*_reliability_args(n, c, k))


def _z(confidence: object) -> tuple[float, float]:
    level = _number("confidence", confidence, 0.0, 1.0, open_low=True, open_high=True)
    quantile = 0.5 + level / 2.0
    if not quantile < 1.0:
        raise ValueError(f"confidence needs to stay below 1 after rounding. It got {level!r}")
    z = z_quantile(quantile)
    assert math.isfinite(z) and z >= 0.0
    return level, z


def _proportion(p: object) -> float:
    if isinstance(p, Fraction):
        if not 0 <= p <= 1:
            raise ValueError(f"p needs a proportion in [0, 1]. It got {_shown(p)}")
        return float(p)
    return _number("p", p, 0.0, 1.0)


def wilson_interval(p: Fraction | float, n: int, confidence: float = 0.95) -> Interval:
    share = _proportion(p)
    count = _whole("n", n, 1, MAX_TRIALS)
    _, z = _z(confidence)
    z2 = z * z
    scale = 1.0 + z2 / count
    center = (share + z2 / (2.0 * count)) / scale
    half = z / scale * math.sqrt(max(0.0, share * (1.0 - share) / count + z2 / (4.0 * count * count)))
    low = max(0.0, min(center - half, share))
    high = min(1.0, max(center + half, share))
    assert 0.0 <= low <= share <= high <= 1.0
    return Interval(low, high)


@dataclass(frozen=True, slots=True)
class ReliabilityEstimate:
    point: Fraction | None
    lower_bound: Fraction | None
    upper_bound: Fraction | None
    wilson: Interval | None
    envelope: Interval | None


@dataclass(frozen=True, slots=True)
class ReliabilityRow:
    k: int
    eligible_tasks: int
    attempted_tasks: int
    pass_at: ReliabilityEstimate
    pass_pow: ReliabilityEstimate


@dataclass(frozen=True, slots=True)
class ReliabilitySummary:
    task_count: int
    measured_count: int
    unmeasured_count: int
    pass_count: int
    pass_rate: Fraction | None
    threshold: float
    confidence: float
    rows: tuple[ReliabilityRow, ...]


def _require_ks(ks: object) -> tuple[int, ...]:
    if not isinstance(ks, (list, tuple)) or not 1 <= len(ks) <= MAX_KS:
        raise ValueError(f"ks needs a list or tuple of 1 to {MAX_KS} values. It got {_shown(ks)}")
    for k in ks:
        _whole("each k", k, 1, MAX_K)
    ordered = tuple(sorted(ks))
    if len(set(ordered)) != len(ordered):
        raise ValueError(f"ks needs distinct values. It got {_shown(ks)}")
    return ordered


def _ordered(values: Sequence[Fraction | None]) -> bool:
    present = [value for value in values if value is not None]
    return all(low <= high for low, high in zip(present, present[1:], strict=False))


def _mean_estimates(items: Sequence[Item], k: int) -> tuple[Fraction | None, Fraction | None]:
    by_size: dict[int, list[int]] = {}
    tasks = 0
    for n, c, count in items:
        assert 1 <= k <= n and 0 <= c <= n and count >= 1
        slot = by_size.setdefault(n, [math.comb(n, k), 0, 0])
        slot[1] += count * math.comb(n - c, k)
        slot[2] += count * math.comb(c, k)
        tasks += count
    if tasks == 0:
        return None, None
    misses = sum((Fraction(slot[1], slot[0]) for slot in by_size.values()), Fraction(0))
    hits = sum((Fraction(slot[2], slot[0]) for slot in by_size.values()), Fraction(0))
    at, power = 1 - misses / tasks, hits / tasks
    assert 0 <= power <= at <= 1
    return at, power


def _task_bracketed(m: int, c: int, u: int, k: int) -> bool:
    n = m + u
    at = _pass_at(n, c, k) <= _pass_at(m, c, k) <= _pass_at(n, c + u, k)
    power = _pass_pow(n, c, k) <= _pass_pow(m, c, k) <= _pass_pow(n, c + u, k)
    return at and power


def _estimate(
    bounds: tuple[Fraction | None, Fraction | None, Fraction | None], eligible: int, attempted: int, confidence: float
) -> ReliabilityEstimate:
    point, low, high = bounds
    assert (point is None) == (eligible == 0) and (low is None) == (high is None) == (attempted == 0)
    wilson = None if point is None else wilson_interval(point, eligible, confidence)
    envelope = None
    if low is not None and high is not None:
        envelope = Interval(wilson_interval(low, attempted, confidence).low, wilson_interval(high, attempted, confidence).high)
    assert _ordered((low, high))
    if eligible == attempted:
        assert _ordered((low, point, high))
    return ReliabilityEstimate(point, low, high, wilson, envelope)


def _row(groups: Sequence[Group], k: int, confidence: float) -> ReliabilityRow:
    eligible = [(m, c, count) for (m, c, _), count in groups if m >= k]
    lower = [(m + u, c, count) for (m, c, u), count in groups if m + u >= k]
    upper = [(m + u, c + u, count) for (m, c, u), count in groups if m + u >= k]
    assert all(_task_bracketed(m, c, u, k) for (m, c, u), _ in groups if m >= k and u > 0)
    eligible_tasks = sum(count for _, _, count in eligible)
    attempted_tasks = sum(count for _, _, count in lower)
    assert eligible_tasks <= attempted_tasks
    point_at, point_pow = _mean_estimates(eligible, k)
    low_at, low_pow = _mean_estimates(lower, k)
    high_at, high_pow = _mean_estimates(upper, k)
    pass_at = _estimate((point_at, low_at, high_at), eligible_tasks, attempted_tasks, confidence)
    pass_pow = _estimate((point_pow, low_pow, high_pow), eligible_tasks, attempted_tasks, confidence)
    for power, at in ((point_pow, point_at), (low_pow, low_at), (high_pow, high_at)):
        assert (power is None) == (at is None)
        assert _ordered((Fraction(0), power, at, Fraction(1)))
    return ReliabilityRow(k, eligible_tasks, attempted_tasks, pass_at, pass_pow)


def summarize_reliability(
    outcomes: Matrix, ks: Sequence[int], *, threshold: float = 1.0, confidence: float = 0.95
) -> ReliabilitySummary:
    tasks = _matrix(outcomes)
    ordered_ks = _require_ks(ks)
    cut = _number("threshold", threshold, -MAX_FLOAT, MAX_FLOAT)
    level, _ = _z(confidence)
    groups = Counter((len(task.measured), sum(1 for value in task.measured if value >= cut), task.unmeasured) for task in tasks)
    group_items = tuple(sorted(groups.items()))
    rows = tuple(_row(group_items, k, level) for k in ordered_ks)
    measured = sum(m * count for (m, _, _), count in group_items)
    passes = sum(c * count for (_, c, _), count in group_items)
    unmeasured = sum(u * count for (_, _, u), count in group_items)
    assert 0 <= passes <= measured and measured + unmeasured <= MAX_TRIALS
    assert [row.k for row in rows] == sorted(row.k for row in rows)
    pass_rate = None if measured == 0 else Fraction(passes, measured)
    return ReliabilitySummary(len(tasks), measured, unmeasured, passes, pass_rate, cut, level, rows)


@dataclass(frozen=True, slots=True)
class DesignPlan:
    design: str
    tasks: int
    repeats: int
    rollouts: int
    se: float
    mde: float
    required_tasks: int | None
    required_repeats: int | None
    required_rollouts: int | None


@dataclass(frozen=True, slots=True)
class PowerPlan:
    between_var: float
    within_var: float
    rho: float
    budget: int
    max_tasks: int
    max_repeats: int
    alpha: float
    power: float
    target_effect: float | None
    multiplier: float
    paired: DesignPlan
    unpaired: DesignPlan
    variance_reduction: float
    recommended: str


@dataclass(frozen=True, slots=True)
class _Space:
    between: Fraction
    within: Fraction
    rho: Fraction
    budget: int
    max_tasks: int
    max_repeats: int
    multiplier: float
    effect: Fraction | None


def _model(between_var: object, within_var: object, rho: object) -> tuple[float, float, float]:
    between = _number("between_var", between_var, 0.0, MAX_VARIANCE)
    within = _number("within_var", within_var, 0.0, MAX_VARIANCE)
    correlation = _number("rho", rho, -1.0, 1.0)
    return between, within, correlation


def _gap(design: object, rho: Fraction) -> Fraction:
    if not isinstance(design, str) or design not in DESIGNS:
        raise ValueError(f"design needs one of {DESIGNS}. It got {_shown(design)}")
    gap = 1 - rho if design == "paired" else Fraction(1)
    assert 0 <= gap <= 2
    return gap


def _spread(between: Fraction, within: Fraction, gap: Fraction, repeats: int) -> Fraction:
    assert repeats >= 1 and between >= 0 and within >= 0 and gap >= 0
    return 2 * (between * gap + within / repeats)


def difference_se(design: str, between_var: float, within_var: float, rho: float, tasks: int, repeats: int) -> float:
    between, within, correlation = _model(between_var, within_var, rho)
    gap = _gap(design, Fraction(correlation))
    count = _whole("tasks", tasks, 2, MAX_TASKS)
    draws = _whole("repeats", repeats, 1, MAX_REPEATS)
    se = math.sqrt(float(_spread(Fraction(between), Fraction(within), gap, draws) / count))
    assert math.isfinite(se) and se >= 0.0
    return se


def _candidates(space: _Space) -> range:
    top = min(space.max_repeats, space.budget // 4)
    assert top >= 1
    return range(1, top + 1)


def _required(space: _Space, gap: Fraction) -> tuple[int, int, int] | None:
    if space.effect is None:
        return None
    scale = Fraction(space.multiplier) ** 2 / space.effect**2
    best: tuple[int, int, int] | None = None
    for repeats in _candidates(space):
        need = max(2, math.ceil(scale * _spread(space.between, space.within, gap, repeats)))
        rollouts = 2 * need * repeats
        if need <= space.max_tasks and rollouts <= space.budget and (best is None or (rollouts, repeats) < best[:2]):
            best = (rollouts, repeats, need)
    return best


def _design_plan(design: str, space: _Space) -> tuple[DesignPlan, Fraction]:
    gap = _gap(design, space.rho)
    best: tuple[Fraction, int, int, int] | None = None
    for repeats in _candidates(space):
        tasks = min(space.max_tasks, space.budget // (2 * repeats))
        assert tasks >= 2
        key = (_spread(space.between, space.within, gap, repeats) / tasks, 2 * tasks * repeats, repeats, tasks)
        if best is None or key < best:
            best = key
    assert best is not None
    variance, rollouts, repeats, tasks = best
    se = math.sqrt(float(variance))
    required_rollouts, required_repeats, required_tasks = (None, None, None) if (required := _required(space, gap)) is None else required
    plan = DesignPlan(design, tasks, repeats, rollouts, se, space.multiplier * se, required_tasks, required_repeats, required_rollouts)
    assert plan.rollouts == 2 * plan.tasks * plan.repeats <= space.budget
    if plan.required_tasks is not None and plan.required_repeats is not None and plan.required_rollouts is not None:
        assert plan.required_rollouts == 2 * plan.required_tasks * plan.required_repeats <= space.budget
        assert plan.required_tasks <= space.max_tasks and plan.required_repeats <= space.max_repeats
    return plan, variance


def _multiplier(alpha: object, power: object) -> tuple[float, float, float]:
    size = _number("alpha", alpha, 0.0, 1.0, open_low=True, open_high=True)
    target = _number("power", power, 0.0, 1.0, open_low=True, open_high=True)
    if not size < target:
        raise ValueError(f"alpha needs to be below power. It got alpha {size!r} and power {target!r}")
    if not 1.0 - size / 2.0 < 1.0:
        raise ValueError(f"alpha is too small for a finite critical value. It got {size!r}")
    multiplier = z_quantile(1.0 - size / 2.0) + z_quantile(target)
    assert math.isfinite(multiplier) and multiplier > 0.0
    return size, target, multiplier


def paired_power_plan(
    between_var: float, within_var: float, rho: float, budget: int, *, max_tasks: int, max_repeats: int,
    alpha: float = 0.05, power: float = 0.8, target_effect: float | None = None,
) -> PowerPlan:
    between, within, correlation = _model(between_var, within_var, rho)
    spend = _whole("budget", budget, 4, MAX_BUDGET)
    task_cap = _whole("max_tasks", max_tasks, 2, MAX_TASKS)
    repeat_cap = _whole("max_repeats", max_repeats, 1, MAX_REPEATS)
    size, target, multiplier = _multiplier(alpha, power)
    effect = None if target_effect is None else _number("target_effect", target_effect, 0.0, MAX_VALUE, open_low=True)
    space = _Space(
        Fraction(between), Fraction(within), Fraction(correlation), spend, task_cap, repeat_cap, multiplier,
        None if effect is None else Fraction(effect),
    )
    paired, paired_variance = _design_plan("paired", space)
    unpaired, unpaired_variance = _design_plan("unpaired", space)
    reduction = 0.0 if unpaired_variance == 0 else float(1 - paired_variance / unpaired_variance)
    assert correlation < 0.0 or paired.se <= unpaired.se
    assert correlation > 0.0 or paired.se >= unpaired.se
    recommended = "paired" if paired_variance <= unpaired_variance else "unpaired"
    return PowerPlan(
        between, within, correlation, spend, task_cap, repeat_cap, size, target, effect, multiplier, paired, unpaired, reduction, recommended
    )

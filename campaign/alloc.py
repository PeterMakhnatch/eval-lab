from __future__ import annotations

import heapq
import math
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from statistics import NormalDist

MAX_STRATA = 4_096
MAX_TRIALS = 100_000
MAX_REAL = 1e12
_MICRO = 1_000_000
_REAL_TYPES: tuple[type, ...] = (int, float)
_COUNT_TYPES: tuple[type, ...] = (int,)

Key = tuple[str, str]
Rank = tuple[int, float, str, str]


class AllocError(ValueError):
    pass


@dataclass(frozen=True)
class Arm:
    name: str
    sd: float
    cost_usd: float


@dataclass(frozen=True)
class Stratum:
    cell_id: str
    weight: float
    arms: tuple[Arm, ...]
    min_trials: int
    max_trials: int


@dataclass(frozen=True)
class AllocationPlan:
    arms: tuple[str, ...]
    budget_usd: float
    trials: tuple[tuple[str, str, int], ...]
    relaxed_trials: tuple[tuple[str, str, float], ...]
    total_cost_usd: float
    variance: float
    relaxed_variance: float

    def counts(self) -> dict[Key, int]:
        return {(cell_id, arm): trials for cell_id, arm, trials in self.trials}


@dataclass(frozen=True)
class CellSample:
    cell_id: str
    weight: float
    outcomes: Mapping[str, Sequence[float]]


@dataclass(frozen=True)
class ContrastEstimate:
    arms: tuple[str, ...]
    estimate: float
    standard_error: float
    ci_low: float
    ci_high: float
    effective_sample_size: float
    naive_estimate: float
    trials: int


@dataclass(frozen=True)
class _Unit:
    cell_id: str
    arm: str
    gain_scale: float
    cost_micro: int
    min_trials: int
    max_trials: int


@dataclass(frozen=True)
class _Row:
    weight: float
    sign: float
    arm: str
    trials: int
    mean: float
    variance: float


def _real(name: str, value: object, least: float) -> float:
    if type(value) not in _REAL_TYPES or not isinstance(value, (int, float)):
        raise AllocError(f"{name} must be a real number, not {type(value).__name__}")
    if not least <= value <= MAX_REAL:
        raise AllocError(f"{name} must be a finite number from {least:g} to {MAX_REAL:g}")
    return float(value)


def _positive(name: str, value: object) -> float:
    number = _real(name, value, 0.0)
    if number == 0:
        raise AllocError(f"{name} must be above 0")
    return number


def _count(name: str, value: object, least: int, most: int) -> int:
    if type(value) not in _COUNT_TYPES or not isinstance(value, int):
        raise AllocError(f"{name} must be an integer, not {type(value).__name__}")
    if not least <= value <= most:
        raise AllocError(f"{name} must be from {least} to {most}")
    return int(value)


def _label(name: str, value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise AllocError(f"{name} must be a non-blank string without surrounding whitespace")
    return value


def _arm_names(arms: object) -> tuple[str, ...]:
    if not isinstance(arms, tuple) or len(arms) not in (1, 2):
        raise AllocError("arms must be a tuple of 1 arm for a mean or 2 arms for a contrast")
    names = tuple(_label("arm", name) for name in arms)
    if len(set(names)) != len(names):
        raise AllocError(f"arms repeats {names[0]!r}")
    return names


def _micro(usd: float, rounding: str) -> int:
    return int((Decimal(repr(usd)) * _MICRO).to_integral_value(rounding=rounding))


def _cell_units(stratum: object, names: tuple[str, ...]) -> tuple[float, list[_Unit]]:
    if not isinstance(stratum, Stratum):
        raise AllocError("each stratum must be a Stratum")
    cell_id = _label("cell_id", stratum.cell_id)
    weight = _positive(f"{cell_id} weight", stratum.weight)
    most = _count(f"{cell_id} max_trials", stratum.max_trials, 1, MAX_TRIALS)
    least = _count(f"{cell_id} min_trials", stratum.min_trials, 1, MAX_TRIALS)
    if least > most:
        raise AllocError(f"{cell_id} min_trials {least} is above max_trials {most}")
    if not isinstance(stratum.arms, tuple) or not all(isinstance(arm, Arm) for arm in stratum.arms):
        raise AllocError(f"{cell_id} arms must be a tuple of Arm")
    found = [_label(f"{cell_id} arm name", arm.name) for arm in stratum.arms]
    if sorted(found) != sorted(names):
        raise AllocError(f"{cell_id} arms {found} must be exactly {list(names)}")
    units = []
    for arm in stratum.arms:
        sd = _real(f"{cell_id} {arm.name} sd", arm.sd, 0.0)
        cost = _positive(f"{cell_id} {arm.name} cost_usd", arm.cost_usd)
        units.append(_Unit(cell_id, arm.name, (weight * sd) ** 2, _micro(cost, ROUND_CEILING), least, most))
    return weight, units


def _units(strata: Sequence[Stratum], arms: tuple[str, ...]) -> tuple[list[_Unit], float]:
    names = _arm_names(arms)
    if isinstance(strata, str) or not isinstance(strata, Sequence) or not 1 <= len(strata) <= MAX_STRATA:
        raise AllocError(f"strata must be a sequence of 1 to {MAX_STRATA} Stratum values")
    weights: list[float] = []
    units: list[_Unit] = []
    for stratum in strata:
        weight, cell = _cell_units(stratum, names)
        weights.append(weight)
        units.extend(cell)
    repeated = sorted(cell_id for cell_id, seen in Counter(unit.cell_id for unit in units).items() if seen > len(names))
    if repeated:
        raise AllocError(f"duplicate cell id {repeated[0]!r}")
    return units, math.fsum(weights)


def _budget(name: str, value: object, units: list[_Unit], done: list[int]) -> int:
    budget = _micro(_real(name, value, 0.0), ROUND_FLOOR)
    owed = sum(unit.cost_micro * max(0, unit.min_trials - count) for unit, count in zip(units, done, strict=True))
    if owed > budget:
        raise AllocError(f"minimum trials cost {owed / _MICRO:.6f} USD, above {name} {budget / _MICRO:.6f} USD")
    return budget


def _gain_per_cost(unit: _Unit, done: int) -> float:
    return unit.gain_scale / (done * (done + 1) * unit.cost_micro)


def _neyman_rank(unit: _Unit, done: int) -> Rank | None:
    if done < unit.min_trials:
        return (0, float(done), unit.cell_id, unit.arm)
    if done >= unit.max_trials or unit.gain_scale == 0:
        return None
    return (1, -_gain_per_cost(unit, done), unit.cell_id, unit.arm)


def _uniform_rank(unit: _Unit, done: int) -> Rank | None:
    if done >= unit.max_trials:
        return None
    return (int(done >= unit.min_trials), float(done), unit.cell_id, unit.arm)


def _fits(cost_micro: int, remaining_micro: int) -> bool:
    return cost_micro <= remaining_micro


def _fill(
    units: list[_Unit], done: list[int], budget_micro: int, limit: int,
    rank: Callable[[_Unit, int], Rank | None],
) -> list[int]:
    assert len(units) == len(done) and budget_micro >= 0 and limit >= 1
    heap: list[tuple[Rank, int]] = []
    for index, unit in enumerate(units):
        first = rank(unit, done[index])
        if first is not None:
            heap.append((first, index))
    heapq.heapify(heap)
    counts, picks, remaining = list(done), [], budget_micro
    bound = len(units) + sum(max(0, unit.max_trials - count) for unit, count in zip(units, done, strict=True))
    for _ in range(bound):
        if not heap or len(picks) == limit:
            break
        key, index = heapq.heappop(heap)
        unit = units[index]
        if not _fits(unit.cost_micro, remaining):
            assert key[0] == 1, "floor-feasible"
            continue
        counts[index] += 1
        remaining -= unit.cost_micro
        picks.append(index)
        after = rank(unit, counts[index])
        if after is not None:
            heapq.heappush(heap, (after, index))
    assert not heap or len(picks) == limit, "fill-bound"
    return picks


def _relaxed(units: list[_Unit], budget_micro: int) -> list[float]:
    slopes = [math.sqrt(unit.gain_scale / unit.cost_micro) for unit in units]

    def trials(level: float) -> list[float]:
        return [min(max(slope * level, unit.min_trials), unit.max_trials)
                for unit, slope in zip(units, slopes, strict=True)]

    def spend(level: float) -> float:
        return math.fsum(unit.cost_micro * count for unit, count in zip(units, trials(level), strict=True))

    points = sorted({bound / slope for unit, slope in zip(units, slopes, strict=True) if slope > 0
                     for bound in (unit.min_trials, unit.max_trials)})
    above = bisect_right(points, float(budget_micro), key=spend)
    if above == 0:
        return trials(0.0)
    if above == len(points):
        return trials(points[-1])
    low, high = points[above - 1], points[above]
    share = (budget_micro - spend(low)) / (spend(high) - spend(low))
    return trials(low + share * (high - low))


def _variance(units: list[_Unit], counts: Sequence[float], total_weight: float) -> float:
    return math.fsum(unit.gain_scale / count for unit, count in zip(units, counts, strict=True)) / total_weight**2


def _allocate(
    strata: Sequence[Stratum], budget_usd: float, arms: tuple[str, ...],
    rank: Callable[[_Unit, int], Rank | None],
) -> AllocationPlan:
    units, total_weight = _units(strata, arms)
    start = [0] * len(units)
    budget_micro = _budget("budget_usd", budget_usd, units, start)
    picked = Counter(_fill(units, start, budget_micro, sum(unit.max_trials for unit in units), rank))
    counts = [picked[index] for index in range(len(units))]
    spent = sum(unit.cost_micro * count for unit, count in zip(units, counts, strict=True))
    assert spent <= budget_micro, "budget-compliance"
    assert all(unit.min_trials <= count <= unit.max_trials
               for unit, count in zip(units, counts, strict=True)), "trial-bounds"
    relaxed = _relaxed(units, budget_micro)
    order = sorted(range(len(units)), key=lambda index: (units[index].cell_id, units[index].arm))
    return AllocationPlan(
        arms=tuple(arms),
        budget_usd=float(budget_usd),
        trials=tuple((units[index].cell_id, units[index].arm, counts[index]) for index in order),
        relaxed_trials=tuple((units[index].cell_id, units[index].arm, relaxed[index]) for index in order),
        total_cost_usd=spent / _MICRO,
        variance=_variance(units, counts, total_weight),
        relaxed_variance=_variance(units, relaxed, total_weight),
    )


def neyman_allocate(strata: Sequence[Stratum], budget_usd: float, *, arms: tuple[str, ...]) -> AllocationPlan:
    return _allocate(strata, budget_usd, arms, _neyman_rank)


def uniform_allocate(strata: Sequence[Stratum], budget_usd: float, *, arms: tuple[str, ...]) -> AllocationPlan:
    return _allocate(strata, budget_usd, arms, _uniform_rank)


def _done_counts(units: list[_Unit], done: Mapping[Key, int]) -> list[int]:
    keys = [(unit.cell_id, unit.arm) for unit in units]
    if not isinstance(done, Mapping) or set(done) != set(keys):
        raise AllocError("done must map every (cell_id, arm) of the strata and nothing else")
    return [_count(f"{cell_id} {arm} done", done[cell_id, arm], 0, MAX_TRIALS) for cell_id, arm in keys]


def next_batch(
    strata: Sequence[Stratum], done: Mapping[Key, int], remaining_budget_usd: float, *,
    arms: tuple[str, ...], batch_size: int,
) -> tuple[Key, ...]:
    units, _ = _units(strata, arms)
    limit = _count("batch_size", batch_size, 1, MAX_TRIALS)
    counts = _done_counts(units, done)
    budget_micro = _budget("remaining_budget_usd", remaining_budget_usd, units, counts)
    picks = _fill(units, counts, budget_micro, limit, _neyman_rank)
    assert len(picks) <= limit, "batch-size"
    assert sum(units[index].cost_micro for index in picks) <= budget_micro, "budget-compliance"
    return tuple((units[index].cell_id, units[index].arm) for index in picks)


def _sample_variance(values: Sequence[float], mean: float) -> float:
    if len(values) < 2:
        return math.inf
    return math.fsum((value - mean) ** 2 for value in values) / (len(values) - 1)


def _cell_rows(sample: object, names: tuple[str, ...]) -> list[_Row]:
    if not isinstance(sample, CellSample):
        raise AllocError("each sample must be a CellSample")
    cell_id = _label("cell_id", sample.cell_id)
    weight = _positive(f"{cell_id} weight", sample.weight)
    if not isinstance(sample.outcomes, Mapping) or set(sample.outcomes) != set(names):
        raise AllocError(f"{cell_id} outcomes must have exactly the arms {list(names)}")
    rows = []
    for sign, name in zip((1.0, -1.0), names, strict=False):
        raw = sample.outcomes[name]
        if isinstance(raw, str) or not isinstance(raw, Sequence) or not 1 <= len(raw) <= MAX_TRIALS:
            raise AllocError(f"{cell_id} {name} outcomes must be a sequence of 1 to {MAX_TRIALS} numbers")
        values = [_real(f"{cell_id} {name} outcome", value, -MAX_REAL) for value in raw]
        mean = math.fsum(values) / len(values)
        rows.append(_Row(weight, sign, name, len(values), mean, _sample_variance(values, mean)))
    return rows


def _rows(samples: Sequence[CellSample], names: tuple[str, ...]) -> list[_Row]:
    if isinstance(samples, str) or not isinstance(samples, Sequence) or not 1 <= len(samples) <= MAX_STRATA:
        raise AllocError(f"samples must be a sequence of 1 to {MAX_STRATA} CellSample values")
    rows: list[_Row] = []
    for sample in samples:
        rows.extend(_cell_rows(sample, names))
    repeated = sorted(cell_id for cell_id, seen in Counter(sample.cell_id for sample in samples).items() if seen > 1)
    if repeated:
        raise AllocError(f"duplicate cell id {repeated[0]!r}")
    total = math.fsum(row.weight for row in rows) / len(names)
    return [replace(row, weight=row.weight / total) for row in rows]


def _stratum_weights(rows: list[_Row]) -> list[float]:
    return [row.weight for row in rows]


def _pooled_weights(rows: list[_Row]) -> list[float]:
    totals = Counter[str]()
    for row in rows:
        totals[row.arm] += row.trials
    return [row.trials / totals[row.arm] for row in rows]


def _combine(rows: list[_Row], weights: list[float]) -> float:
    return math.fsum(row.sign * weight * row.mean for row, weight in zip(rows, weights, strict=True))


def estimate_contrast(
    samples: Sequence[CellSample], *, arms: tuple[str, ...], confidence: float,
) -> ContrastEstimate:
    names = _arm_names(arms)
    tail = (1 + _positive("confidence", confidence)) / 2
    if not 0.5 < tail < 1:
        raise AllocError("confidence must be above 0 and below 1")
    rows = _rows(samples, names)
    weights = _stratum_weights(rows)
    estimate = _combine(rows, weights)
    error = math.sqrt(math.fsum(weight**2 * row.variance / row.trials
                                for row, weight in zip(rows, weights, strict=True)))
    reach = NormalDist().inv_cdf(tail) * error
    trials = sum(row.trials for row in rows)
    size = len(names) ** 2 / math.fsum(weight**2 / row.trials for row, weight in zip(rows, weights, strict=True))
    assert 0 < size <= trials * (1 + 1e-9), "effective-sample-size"
    assert estimate - reach <= estimate <= estimate + reach, "interval-order"
    return ContrastEstimate(
        arms=names,
        estimate=estimate,
        standard_error=error,
        ci_low=estimate - reach,
        ci_high=estimate + reach,
        effective_sample_size=size,
        naive_estimate=_combine(rows, _pooled_weights(rows)),
        trials=trials,
    )

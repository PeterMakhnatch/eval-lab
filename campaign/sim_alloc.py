from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import count, product
from random import Random
from typing import Any
from unittest.mock import patch

from campaign import alloc
from campaign.alloc import AllocError, Arm, CellSample, Key, Stratum
from campaign.sim_spend import Checks

MUTATIONS = {
    "uniform-fallback": "alloc-beats-uniform",
    "ignore-cost": "alloc-gain-per-usd-certificate",
    "drop-floor": "alloc-trial-bounds",
    "budget-overrun": "alloc-budget-compliance",
    "naive-unweighted-estimator": "estimator-unbiased",
    "accept-bool": "alloc-rejects-malformed",
    "flipped-gain-sign": "batch-picks-max-gain-per-usd",
    "unstable-tie-break": "batch-tie-break-deterministic",
    "biased-variance": "estimator-variance-unbiased",
}
_PART_MUTATIONS = {
    "matrix": ("uniform-fallback", "drop-floor"),
    "cost-probe": ("ignore-cost", "budget-overrun", "flipped-gain-sign"),
    "ties": ("unstable-tie-break",),
    "estimator": ("naive-unweighted-estimator", "biased-variance"),
    "rejections": ("accept-bool",),
}
SUITE_SEEDS = tuple(range(32))
SUITE_SHA256 = "293928688d9a6d22c35dca25bd0dc7c5b1cd0d3e39c6c2fe98bdd92d40734b76"
_DIGEST_SEED = 0
_MICRO = 1_000_000
_CLOSE = 1e-9
_EXACT = Fraction(1, 10**12)
_Z95 = 1.959963984540054
_MAX_BATCHES = 4_096
_TEAM, _SOLO = "team", "solo"
_DEAR_CENTS, _CHEAP_CENTS = (200, 400), (5, 25)
_KINDS = {
    "saturated": ((0, 0), (2, 3), (20, 40)),
    "uncertain": ((400, 500), (1, 2), (200, 200)),
    "capped": ((400, 500), (1, 1), (2, 4)),
    "moderate": ((50, 300), (1, 3), (20, 60)),
}
_BAD_REALS: tuple[Any, ...] = (True, False, math.nan, math.inf, -math.inf, -1.0, "1", None)
_BAD_LABELS: tuple[Any, ...] = ("", "   ", " cell", 7, None)
_BAD_ARMS: tuple[Any, ...] = ((), (_SOLO,), (_TEAM, _TEAM), (_TEAM, _SOLO), (_TEAM, _SOLO, "x"), _TEAM, ("",))
_BAD_COUNTS: tuple[Any, ...] = (True, 0, 1.5, alloc.MAX_TRIALS + 1)
_BAD_DONE: tuple[Any, ...] = (True, -1, 1.0, None)
_BAD_OUTCOMES: tuple[Any, ...] = (True, math.nan, math.inf, "1", None)
_BAD_LEVELS: tuple[Any, ...] = (True, 0.0, 1.0, math.nan, -0.5, "0.95", 5e-324, 1 - 2**-53)


@dataclass(frozen=True)
class _Case:
    strata: tuple[Stratum, ...]
    arms: tuple[str, ...]
    budget_micro: int

    @property
    def budget_usd(self) -> float:
        return self.budget_micro / _MICRO


@dataclass(frozen=True)
class _View:
    key: Key
    share: Fraction
    sd: float
    scale: float
    cost: int
    lo: int
    hi: int


class _Collector:
    def __init__(self) -> None:
        self.step = "alloc"
        self.fired: set[str] = set()

    def check(self, ok: bool, invariant: str, detail: str) -> None:
        assert invariant and isinstance(detail, str)
        if not ok:
            self.fired.add(invariant)


def _views(case: _Case) -> list[_View]:
    total = sum((Fraction(stratum.weight) for stratum in case.strata), Fraction(0))
    return sorted(
        (_View((stratum.cell_id, arm.name), Fraction(stratum.weight) / total, arm.sd,
               (stratum.weight * arm.sd) ** 2, round(arm.cost_usd * _MICRO), stratum.min_trials, stratum.max_trials)
         for stratum in case.strata for arm in stratum.arms),
        key=lambda view: view.key,
    )


def _exact_variance(views: list[_View], counts: dict[Key, int]) -> Fraction:
    return sum(((view.share * Fraction(view.sd)) ** 2 / counts[view.key] for view in views), Fraction(0))


def _close(value: float, exact: Fraction) -> bool:
    return math.isfinite(value) and abs(Fraction(value) - exact) <= Fraction(_CLOSE) * max(1, abs(exact))


def _matrix(rng: Random) -> _Case:
    arms = (_TEAM, _SOLO) if rng.random() < 0.75 else (_TEAM,)
    sizes = {"saturated": rng.randrange(1, 3), "uncertain": rng.randrange(2, 4), "capped": 1,
             "moderate": rng.randrange(0, 3)}
    strata = []
    for kind, size in sizes.items():
        (sd_low, sd_high), floors, caps = _KINDS[kind]
        for index in range(size):
            dear = len(arms) == 2 or kind == "saturated" or index % 2 == 0
            cents = (_DEAR_CENTS if dear else _CHEAP_CENTS, _CHEAP_CENTS)
            strata.append(Stratum(
                cell_id=f"{kind}-{index}",
                weight=rng.randrange(50, 201) / 100,
                arms=tuple(Arm(name, rng.randrange(sd_low, sd_high + 1) / 1000, rng.randrange(low, high + 1) / 100)
                           for name, (low, high) in zip(arms, cents, strict=False)),
                min_trials=rng.randrange(floors[0], floors[1] + 1),
                max_trials=rng.randrange(caps[0], caps[1] + 1),
            ))
    rng.shuffle(strata)
    level = rng.randrange(7, 13)
    round_cost = sum(round(arm.cost_usd * _MICRO) for stratum in strata for arm in stratum.arms)
    return _Case(tuple(strata), arms, level * round_cost + 37)


def _cost_probe(rng: Random) -> _Case:
    cheap, ratio, sd = rng.randrange(5, 26) * 10_000, rng.randrange(4, 9), rng.randrange(200, 501) / 1000
    strata = tuple(Stratum(cell_id, 1.0, (Arm(_TEAM, sd, micro / _MICRO),), 1, 200)
                   for cell_id, micro in (("probe-cheap", cheap), ("probe-dear", cheap * ratio)))
    return _Case(strata, (_TEAM,), 10 * cheap * (1 + ratio) + 37)


def _guarded[T](run: Checks, call: Callable[[], T]) -> T | None:
    try:
        return call()
    except AssertionError as error:
        run.check(False, f"alloc-{error}", "internal assertion")
        return None


def _certificate(views: list[_View], counts: dict[Key, int], remaining: int) -> str:
    for last in views:
        bought = counts[last.key]
        if bought <= last.lo:
            continue
        paid = last.scale / ((bought - 1) * bought * last.cost)
        for other in views:
            held = counts[other.key]
            if other.key == last.key or held >= other.hi or other.cost > last.cost + remaining:
                continue
            if other.scale / (held * (held + 1) * other.cost) > paid * (1 + _CLOSE):
                return f"{other.key} trial {held + 1} gains more per USD than {last.key} trial {bought}"
    return ""


def _check_plan(run: Checks, case: _Case, facts: list[str]) -> dict[Key, int] | None:
    plan = _guarded(run, lambda: alloc.neyman_allocate(case.strata, case.budget_usd, arms=case.arms))
    if plan is None:
        return None
    views, counts = _views(case), plan.counts()
    bounded = list(counts) == [view.key for view in views] and all(
        view.lo <= counts[view.key] <= view.hi for view in views)
    run.check(bounded, "alloc-trial-bounds", repr(plan.trials))
    if not bounded:
        return None
    spent = sum(view.cost * counts[view.key] for view in views)
    run.check(spent <= case.budget_micro and plan.total_cost_usd <= case.budget_usd
              and plan.total_cost_usd == spent / _MICRO,
              "alloc-budget-compliance", f"spent {spent} of {case.budget_micro} micro-USD")
    run.check(_close(plan.variance, _exact_variance(views, counts)), "alloc-variance-matches-exact-oracle",
              f"{plan.variance:.9g}")
    run.check(plan.relaxed_variance <= plan.variance * (1 + _CLOSE), "alloc-relaxed-lower-bound",
              f"relaxed {plan.relaxed_variance:.9g} above integer {plan.variance:.9g}")
    remaining = case.budget_micro - spent
    broken = _certificate(views, counts, remaining)
    run.check(not broken, "alloc-gain-per-usd-certificate", broken)
    idle = [view.key for view in views
            if view.scale > 0 and counts[view.key] < view.hi and view.cost <= remaining]
    run.check(not idle, "alloc-budget-exhausted", f"{remaining} micro-USD left, affordable {idle}")
    mirrored = _guarded(run, lambda: alloc.neyman_allocate(case.strata[::-1], case.budget_usd, arms=case.arms))
    run.check(mirrored == plan, "alloc-order-independent", "reversed strata change the plan")
    facts.append(json.dumps([plan.trials, spent, f"{plan.variance:.9g}", f"{plan.relaxed_variance:.9g}"]))
    return counts


def _batch(
    run: Checks, case: _Case, strata: Sequence[Stratum], done: dict[Key, int], remaining: int, size: int,
) -> list[Key] | None:
    picks = _guarded(run, lambda: alloc.next_batch(
        strata, done, remaining / _MICRO, arms=case.arms, batch_size=size))
    return None if picks is None else list(picks)


def _reference_batch(views: list[_View], done: dict[Key, int], remaining: int, size: int) -> list[Key]:
    counts, picks = dict(done), []
    for _ in range(size):
        best: tuple[tuple[int, float], _View] | None = None
        for view in views:
            held = counts[view.key]
            if held >= view.hi or view.cost > remaining or (held >= view.lo and view.scale == 0):
                continue
            rank = (0, float(held)) if held < view.lo else (1, -view.scale / (held * (held + 1) * view.cost))
            if best is None or rank < best[0]:
                best = (rank, view)
        if best is None:
            break
        counts[best[1].key] += 1
        remaining -= best[1].cost
        picks.append(best[1].key)
    return picks


def _floors_first(views: dict[Key, _View], done: dict[Key, int], batch: list[Key]) -> bool:
    counts = dict(done)
    owed = sum(max(0, view.lo - counts[key]) for key, view in views.items())
    for position, key in enumerate(batch):
        if (counts[key] < views[key].lo) != (position < owed):
            return False
        counts[key] += 1
    return True


def _check_batches(run: Checks, rng: Random, case: _Case, planned: dict[Key, int], facts: list[str]) -> None:
    ordered = _views(case)
    views = {view.key: view for view in ordered}
    done, remaining, stream, finished = dict.fromkeys(views, 0), case.budget_micro, [], False
    for _ in range(_MAX_BATCHES):
        size = rng.randrange(1, 17)
        batch = _batch(run, case, case.strata, done, remaining, size)
        if not batch:
            finished = batch is not None
            break
        where = f"after {len(stream)} trials: {batch}"
        run.check(batch == _reference_batch(ordered, done, remaining, size), "batch-picks-max-gain-per-usd", where)
        cost = sum(views[key].cost for key in batch)
        run.check(cost <= remaining and len(batch) <= size, "batch-budget-compliance", where)
        run.check(_floors_first(views, done, batch), "batch-floors-first", where)
        run.check(_batch(run, case, case.strata[::-1], done, remaining, size) == batch,
                  "batch-tie-break-deterministic", where)
        run.check(_batch(run, case, case.strata, done, remaining, 1) == batch[:1], "batch-prefix-consistent", where)
        if cost > remaining:
            break
        for key in batch:
            done[key] += 1
        remaining -= cost
        stream.extend(batch)
    run.check(finished and done == planned, "batch-converges-to-plan",
              f"{sum(done.values())} of {sum(planned.values())} planned trials")
    facts.append(hashlib.sha256(json.dumps(stream).encode()).hexdigest()[:16])


def _part_matrix(run: Checks, rng: Random, facts: list[str]) -> None:
    case = _matrix(rng)
    counts = _check_plan(run, case, facts)
    if counts is None:
        return
    views = _views(case)
    uniform = alloc.uniform_allocate(case.strata, case.budget_usd, arms=case.arms)
    level = uniform.counts()
    run.check(sum(view.cost * level[view.key] for view in views) <= case.budget_micro
              and all(view.lo <= level[view.key] <= view.hi for view in views),
              "uniform-baseline-feasible", repr(uniform.trials))
    ours, theirs = _exact_variance(views, counts), _exact_variance(views, level)
    run.check(ours < theirs, "alloc-beats-uniform", f"{float(ours):.9g} against uniform {float(theirs):.9g}")
    run.check(all(counts[view.key] == view.lo for view in views if view.scale == 0),
              "alloc-saturated-at-floor", repr(counts))
    facts.append(f"{uniform.variance:.9g}")
    _check_batches(run, rng, case, counts, facts)


def _part_cost_probe(run: Checks, rng: Random, facts: list[str]) -> None:
    case = _cost_probe(rng)
    counts = _check_plan(run, case, facts)
    if counts is not None:
        _check_batches(run, rng, case, counts, facts)


def _part_ties(run: Checks, rng: Random, facts: list[str]) -> None:
    arms = (_TEAM, _SOLO) if rng.random() < 0.5 else (_TEAM,)
    labels = [f"tie-{rng.randrange(1000):03d}-{index}" for index in range(rng.randrange(3, 7))]
    cost, sd, weight = rng.randrange(5, 100) * 10_000, rng.randrange(100, 501) / 1000, rng.randrange(50, 201) / 100
    strata = tuple(Stratum(label, weight, tuple(Arm(name, sd, cost / _MICRO) for name in arms), 1, 50)
                   for label in labels)
    keys = sorted((label, name) for label in labels for name in arms)
    case = _Case(strata, arms, 5 * cost * len(keys) + 37)
    orders = (strata, tuple(sorted(strata, key=lambda stratum: stratum.cell_id, reverse=True)),
              tuple(rng.sample(strata, len(strata))))
    for order in orders:
        batch = _batch(run, case, order, dict.fromkeys(keys, 0), case.budget_micro, 2 * len(keys))
        run.check(batch == keys * 2, "batch-tie-break-deterministic", repr(batch))
    plans = {repr(_guarded(run, lambda order=order: alloc.neyman_allocate(order, case.budget_usd, arms=arms)))
             for order in orders}
    run.check(len(plans) == 1 and "None" not in plans, "alloc-order-independent", f"{len(plans)} plans")
    facts.append(json.dumps(keys[:2]))
    _check_equal_cost_optimum(run, rng, facts)


def _check_equal_cost_optimum(run: Checks, rng: Random, facts: list[str]) -> None:
    cost, spare = rng.randrange(5, 100) * 10_000, rng.randrange(3, 10)
    strata = tuple(
        Stratum(f"cell-{index}", rng.randrange(50, 201) / 100,
                (Arm(_TEAM, rng.randrange(0, 501) / 1000, cost / _MICRO),), rng.randrange(1, 3), rng.randrange(3, 6))
        for index in range(3))
    limit = sum(stratum.min_trials for stratum in strata) + spare
    case = _Case(strata, (_TEAM,), limit * cost + 37)
    counts = _check_plan(run, case, facts)
    if counts is None:
        return
    views = _views(case)
    best = min(_exact_variance(views, dict(zip(counts, trial, strict=True)))
               for trial in product(*(range(view.lo, view.hi + 1) for view in views)) if sum(trial) <= limit)
    ours = _exact_variance(views, counts)
    run.check(ours <= best * (1 + Fraction(_CLOSE)), "alloc-equal-cost-exact-optimum",
              f"{float(ours):.9g} against best {float(best):.9g}")


def _exact_moments(run: Checks, rng: Random, facts: list[str]) -> None:
    arms = (_TEAM, _SOLO) if rng.random() < 0.5 else (_TEAM,)
    weights, even = (rng.randrange(300, 401) / 100, 1.0), Fraction(rng.randrange(1, 10), 10)
    trials = {(0, _TEAM): 2, (1, _TEAM): 3, (0, _SOLO): 2, (1, _SOLO): 2}
    rates = {(0, _TEAM): Fraction(rng.randrange(1, 5), 10), (1, _TEAM): Fraction(rng.randrange(6, 10), 10),
             (0, _SOLO): even, (1, _SOLO): even}
    units = [(cell, name) for cell in (0, 1) for name in arms]
    moments = [Fraction(0)] * 4
    for wins in product(*(range(trials[unit] + 1) for unit in units)):
        won, chance = dict(zip(units, wins, strict=True)), Fraction(1)
        for unit in units:
            chance *= (math.comb(trials[unit], won[unit]) * rates[unit] ** won[unit]
                       * (1 - rates[unit]) ** (trials[unit] - won[unit]))
        samples = [CellSample(f"cell-{cell}", weights[cell], {
            name: [1.0] * won[cell, name] + [0.0] * (trials[cell, name] - won[cell, name]) for name in arms})
            for cell in (0, 1)]
        result = alloc.estimate_contrast(samples, arms=arms, confidence=0.95)
        estimate = Fraction(result.estimate)
        for index, value in enumerate((estimate, estimate**2, Fraction(result.standard_error) ** 2,
                                       Fraction(result.naive_estimate))):
            moments[index] += chance * value
    signs, total = dict(zip(arms, (1, -1), strict=False)), sum(Fraction(weight) for weight in weights)
    shares = {unit: Fraction(weights[unit[0]]) / total for unit in units}
    pooled = {name: sum(trials[cell, name] for cell in (0, 1)) for name in arms}
    truth = sum(signs[unit[1]] * shares[unit] * rates[unit] for unit in units)
    spread = sum(shares[unit] ** 2 * rates[unit] * (1 - rates[unit]) / trials[unit] for unit in units)
    bias = sum(signs[unit[1]] * (Fraction(trials[unit], pooled[unit[1]]) - shares[unit]) * rates[unit]
               for unit in units)
    run.check(abs(moments[0] - truth) <= _EXACT, "estimator-unbiased",
              f"expected estimate {float(moments[0]):.9g}, truth {float(truth):.9g}")
    run.check(abs(moments[3] - truth - bias) <= _EXACT and abs(bias) >= Fraction(1, 20),
              "estimator-naive-pooling-biased", f"pooling bias {float(moments[3] - truth):.9g}")
    observed = moments[1] - moments[0] ** 2
    run.check(abs(moments[2] - observed) <= _EXACT and abs(observed - spread) <= _EXACT,
              "estimator-variance-unbiased",
              f"expected squared error {float(moments[2]):.9g}, variance {float(observed):.9g}")
    facts.append(json.dumps([f"{float(moment):.9g}" for moment in moments]))


def _exact_estimate(case: _Case, draws: dict[Key, list[int]]) -> tuple[Fraction, Fraction | None, Fraction, Fraction]:
    total = sum((Fraction(stratum.weight) for stratum in case.strata), Fraction(0))
    estimate = spread = density = Fraction(0)
    measured, pooled = True, {name: [0, 0] for name in case.arms}
    for stratum in case.strata:
        share = Fraction(stratum.weight) / total
        for sign, name in zip((1, -1), case.arms, strict=False):
            values = draws[stratum.cell_id, name]
            size, wins = len(values), sum(values)
            estimate += sign * share * Fraction(wins, size)
            density += share**2 / size
            spread += share**2 * Fraction(wins * (size - wins), size * size * max(size - 1, 1))
            measured = measured and size > 1
            pooled[name][0] += wins
            pooled[name][1] += size
    naive = sum((sign * Fraction(wins, size) for sign, (wins, size) in zip((1, -1), pooled.values(), strict=False)),
                Fraction(0))
    return estimate, spread if measured else None, len(case.arms) ** 2 / density, naive


def _adaptive_draw(run: Checks, rng: Random, facts: list[str]) -> None:
    case = _matrix(rng)
    counts = alloc.neyman_allocate(case.strata, case.budget_usd, arms=case.arms).counts()
    views, signs = _views(case), dict(zip(case.arms, (1, -1), strict=False))
    rates = {view.key: Fraction(rng.randrange(2)) if view.scale == 0 else Fraction(rng.randrange(1, 10), 10)
             for view in views}
    draws = {key: [int(rng.random() < rates[key]) for _ in range(counts[key])] for key in sorted(counts)}
    samples = [CellSample(stratum.cell_id, stratum.weight, {
        arm.name: [float(value) for value in draws[stratum.cell_id, arm.name]] for arm in stratum.arms})
        for stratum in case.strata]
    result = alloc.estimate_contrast(samples, arms=case.arms, confidence=0.95)
    estimate, spread, size, naive = _exact_estimate(case, draws)
    error_ok = (math.isinf(result.standard_error) if spread is None
                else _close(result.standard_error**2, spread))
    run.check(_close(result.estimate, estimate) and _close(result.naive_estimate, naive) and error_ok
              and _close(result.effective_sample_size, size), "estimator-matches-exact-oracle",
              f"estimate {result.estimate:.9g}, exact {float(estimate):.9g}")
    reach = (result.ci_high - result.ci_low) / 2
    run.check(result.ci_low <= result.estimate <= result.ci_high
              and (math.isinf(reach) or abs(reach - _Z95 * result.standard_error) <= _CLOSE),
              "estimator-interval-consistent", f"{result.ci_low:.9g} to {result.ci_high:.9g}")
    run.check(0 < result.effective_sample_size <= result.trials * (1 + _CLOSE)
              and result.trials == sum(counts.values()), "estimator-ess-bounded",
              f"{result.effective_sample_size:.9g} of {result.trials} trials")
    flat = [CellSample(stratum.cell_id, stratum.weight, {
        arm.name: [float(rates[stratum.cell_id, arm.name])] * counts[stratum.cell_id, arm.name]
        for arm in stratum.arms}) for stratum in case.strata]
    truth = sum((signs[view.key[1]] * view.share * rates[view.key] for view in views), Fraction(0))
    level = alloc.estimate_contrast(flat, arms=case.arms, confidence=0.95)
    run.check(_close(level.estimate, truth), "estimator-unbiased",
              f"expected outcomes give {level.estimate:.9g}, truth {float(truth):.9g}")
    facts.append(json.dumps([f"{value:.9g}" for value in (
        result.estimate, result.standard_error, result.effective_sample_size, result.naive_estimate,
        level.naive_estimate - level.estimate)]))


def _part_estimator(run: Checks, rng: Random, facts: list[str]) -> None:
    _exact_moments(run, rng, facts)
    _adaptive_draw(run, rng, facts)
    proportional = [CellSample(f"cell-{index}", float(index), {_TEAM: [0.0, 1.0] * index}) for index in (1, 2, 3)]
    result = alloc.estimate_contrast(proportional, arms=(_TEAM,), confidence=0.95)
    run.check(abs(result.effective_sample_size - 12) <= _CLOSE
              and abs(result.naive_estimate - result.estimate) <= _CLOSE,
              "estimator-proportional-matches-pooling", f"{result.effective_sample_size:.9g} of 12 trials")
    single = alloc.estimate_contrast([CellSample("cell", 1.0, {_TEAM: [1.0]})], arms=(_TEAM,), confidence=0.95)
    run.check(math.isinf(single.standard_error) and single.ci_low == -math.inf and single.ci_high == math.inf,
              "estimator-single-trial-unmeasured", f"{single.standard_error}")


def _malformed_strata(base: tuple[Stratum, ...]) -> Iterator[tuple[str, Sequence[Any], Any]]:
    first, second = base
    arm = first.arms[0]
    for bad in (*_BAD_REALS, 2e12):
        yield f"budget {bad!r}", base, bad
        yield f"weight {bad!r}", (replace(first, weight=bad), second), 4.0
        yield f"sd {bad!r}", (replace(first, arms=(replace(arm, sd=bad),)), second), 4.0
        yield f"cost {bad!r}", (replace(first, arms=(replace(arm, cost_usd=bad),)), second), 4.0
    yield "weight 0.0", (replace(first, weight=0.0), second), 4.0
    yield "cost 0.0", (replace(first, arms=(replace(arm, cost_usd=0.0),)), second), 4.0
    for bad in (True, 0, -1, 2.0, "2", first.max_trials + 1):
        yield f"min_trials {bad!r}", (replace(first, min_trials=bad), second), 4.0
    for bad in (True, 0, 4.0, alloc.MAX_TRIALS + 1):
        yield f"max_trials {bad!r}", (replace(first, max_trials=bad), second), 4.0
    for bad in _BAD_LABELS:
        yield f"cell id {bad!r}", (replace(first, cell_id=bad), second), 4.0
        yield f"arm name {bad!r}", (replace(first, arms=(replace(arm, name=bad),)), second), 4.0
    floors = sum(round(stratum.arms[0].cost_usd * _MICRO) * stratum.min_trials for stratum in base)
    yield "duplicate cell id", (first, replace(second, cell_id=first.cell_id)), 4.0
    yield "duplicate arm", (replace(first, arms=first.arms * 2), second), 4.0
    yield "infeasible floors", base, (floors - 1) / _MICRO
    yield "no strata", (), 4.0
    yield "stratum is not a Stratum", (first, "cell-b"), 4.0


def _malformed_calls(base: tuple[Stratum, ...]) -> Iterator[tuple[str, Callable[[], object]]]:
    one: Any = (_TEAM,)
    zero: dict[Any, Any] = {(stratum.cell_id, _TEAM): 0 for stratum in base}
    samples: list[Any] = [CellSample(stratum.cell_id, stratum.weight, {_TEAM: [0.0, 1.0]}) for stratum in base]
    for bad in _BAD_ARMS:
        yield f"arms {bad!r}", lambda bad=bad: alloc.neyman_allocate(base, 4.0, arms=bad)
    for bad in _BAD_COUNTS:
        yield f"batch_size {bad!r}", lambda bad=bad: alloc.next_batch(base, zero, 4.0, arms=one, batch_size=bad)
    for bad in _BAD_DONE:
        yield f"done {bad!r}", lambda bad=bad: alloc.next_batch(
            base, {**zero, ("cell-a", _TEAM): bad}, 4.0, arms=one, batch_size=1)
    yield "done misses a unit", lambda: alloc.next_batch(base, {("cell-a", _TEAM): 0}, 4.0, arms=one, batch_size=1)
    yield "done names an unknown unit", lambda: alloc.next_batch(
        base, {**zero, ("cell-z", _TEAM): 0}, 4.0, arms=one, batch_size=1)
    for bad in _BAD_REALS:
        yield f"remaining {bad!r}", lambda bad=bad: alloc.next_batch(base, zero, bad, arms=one, batch_size=1)
    for bad in _BAD_OUTCOMES:
        yield f"outcome {bad!r}", lambda bad=bad: alloc.estimate_contrast(
            [replace(samples[0], outcomes={_TEAM: [0.0, bad]}), samples[1]], arms=one, confidence=0.95)
    for bad in _BAD_LEVELS:
        yield f"confidence {bad!r}", lambda bad=bad: alloc.estimate_contrast(samples, arms=one, confidence=bad)
    yield "no outcomes", lambda: alloc.estimate_contrast(
        [replace(samples[0], outcomes={_TEAM: []}), samples[1]], arms=one, confidence=0.95)
    yield "duplicate sample", lambda: alloc.estimate_contrast([samples[0], samples[0]], arms=one, confidence=0.95)
    yield "missing arm", lambda: alloc.estimate_contrast(samples, arms=(_TEAM, _SOLO), confidence=0.95)
    yield "no samples", lambda: alloc.estimate_contrast([], arms=one, confidence=0.95)


def _rejects(run: Checks, label: str, call: Callable[[], object]) -> None:
    try:
        call()
    except AllocError:
        run.check(True, "alloc-rejects-malformed", label)
    except (AssertionError, ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as error:
        run.check(False, "alloc-rejects-malformed", f"{label}: {type(error).__name__}")
    else:
        run.check(False, "alloc-rejects-malformed", f"{label}: accepted")


def _part_rejections(run: Checks, rng: Random, facts: list[str]) -> None:
    base = tuple(
        Stratum(cell_id, rng.randrange(1, 9) / 4,
                (Arm(_TEAM, rng.randrange(1, 6) / 10, rng.randrange(1, 6) / 20),), 1, rng.randrange(4, 9))
        for cell_id in ("cell-a", "cell-b"))
    zero = {(stratum.cell_id, _TEAM): 0 for stratum in base}
    plan = alloc.neyman_allocate(base, 4.0, arms=(_TEAM,))
    batch = alloc.next_batch(base, zero, 4.0, arms=(_TEAM,), batch_size=3)
    run.check(len(plan.trials) == 2 and len(batch) == 3, "alloc-accepts-valid", repr(plan.trials))
    cases: list[tuple[str, Callable[[], object]]] = [
        (label, lambda strata=strata, budget=budget: alloc.neyman_allocate(strata, budget, arms=(_TEAM,)))
        for label, strata, budget in _malformed_strata(base)]
    cases.extend(_malformed_calls(base))
    for label, call in cases:
        _rejects(run, label, call)
    for usd, expected in ((0.3, 3), (0.7, 7)):
        dime = alloc.neyman_allocate([Stratum("dime", 1.0, (Arm(_TEAM, 0.5, 0.1),), 1, 50)], usd, arms=(_TEAM,))
        run.check(dime.trials == (("dime", _TEAM, expected),) and dime.total_cost_usd == usd,
                  "alloc-budget-is-exact-decimal", f"{usd} USD buys {dime.trials[0][2]} trials at 0.1 USD")
    facts.append(str(len(cases)))


def _rank_variant(*, floors: bool, sign: float, stable: bool) -> Callable[[Any, int], tuple[Any, ...] | None]:
    order = count()

    def rank(unit: Any, done: int) -> tuple[Any, ...] | None:
        tie = (unit.cell_id, unit.arm) if stable else (next(order),)
        if floors and done < unit.min_trials:
            return (0, float(done), *tie)
        if done >= unit.max_trials or (unit.gain_scale == 0 and done > 0):
            return None
        gain = math.inf if done == 0 else unit.gain_scale / (done * (done + 1) * unit.cost_micro)
        return (1, sign * gain, *tie)

    return rank


@contextmanager
def _inject(mutation: str) -> Iterator[None]:
    patches: dict[str, dict[str, Any]] = {
        "uniform-fallback": {"_neyman_rank": alloc._uniform_rank},
        "ignore-cost": {"_gain_per_cost": lambda unit, done: unit.gain_scale / (done * (done + 1))},
        "drop-floor": {"_neyman_rank": _rank_variant(floors=False, sign=-1.0, stable=True)},
        "budget-overrun": {"_fits": lambda cost_micro, remaining_micro: remaining_micro > 0},
        "naive-unweighted-estimator": {"_stratum_weights": alloc._pooled_weights},
        "accept-bool": {"_REAL_TYPES": (int, float, bool), "_COUNT_TYPES": (int, bool)},
        "flipped-gain-sign": {"_neyman_rank": _rank_variant(floors=True, sign=1.0, stable=True)},
        "unstable-tie-break": {"_neyman_rank": _rank_variant(floors=True, sign=-1.0, stable=False)},
        "biased-variance": {"_sample_variance": lambda values, mean: math.fsum(
            (value - mean) ** 2 for value in values) / len(values)},
    }
    with patch.multiple(alloc, **patches[mutation]):
        yield


_PARTS: dict[str, Callable[[Checks, Random, list[str]], None]] = {
    "matrix": _part_matrix,
    "cost-probe": _part_cost_probe,
    "ties": _part_ties,
    "estimator": _part_estimator,
    "rejections": _part_rejections,
}


def _scenario(run: Checks, seed: int, parts: Sequence[str]) -> list[str]:
    facts: list[str] = []
    for name in parts:
        run.step = f"alloc/{name}"
        _PARTS[name](run, Random(f"alloc:{seed}:{name}"), facts)
    return facts


def caught(seed: int, mutation: str) -> bool:
    parts = tuple(part for part, names in _PART_MUTATIONS.items() if mutation in names)
    assert mutation in MUTATIONS and len(parts) == 1
    collector = _Collector()
    with _inject(mutation):
        _scenario(collector, seed, parts)
    return MUTATIONS[mutation] in collector.fired


def suite_digest() -> str:
    collector = _Collector()
    lines = [json.dumps([seed, _scenario(collector, seed, tuple(_PARTS))]) for seed in SUITE_SEEDS]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def replay(run: Checks, seed: int) -> None:
    assert seed >= 0 and sorted(sum(_PART_MUTATIONS.values(), ())) == sorted(MUTATIONS)
    before = run.step
    _scenario(run, seed, tuple(_PARTS))
    run.step = "alloc/seeded-bugs"
    for mutation in sorted(MUTATIONS):
        run.check(caught(seed, mutation), "alloc-seeded-bug-caught", f"{mutation} escaped {MUTATIONS[mutation]}")
    if seed == _DIGEST_SEED:
        run.step = "alloc/digest"
        digest = suite_digest()
        run.check(digest == SUITE_SHA256, "alloc-suite-digest", f"{digest}, pinned {SUITE_SHA256}")
    run.step = before

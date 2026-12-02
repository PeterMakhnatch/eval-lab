from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from random import Random
from typing import Any

from tidegauge.sequential import (
    DECISIONS,
    MAX_ARMS,
    MAX_BATCH_TRIALS,
    MAX_STAKE,
    MAX_STEPS,
    STAKE_PRIOR,
    ArmBudget,
    ArmObservation,
    BatchPlan,
    BettingEProcess,
    ParetoRow,
    SequentialConfig,
    SequentialDecision,
    allocate_next_batch,
    decide_sequential_arm,
    pareto_frontier,
    predictable_stake,
    run_sequential_arm,
    update_paired_eprocess,
)

Require = Callable[..., None]
Checks = dict[str, bool]

_ALPHA = 0.05
_TOL = 1e-9
_CENTERS = (0.0, 0.1, -0.2)
_TREE_DEPTH = 8
_WALK_STEPS = 160
_PEEK_STEPS = 64
_WIDE_BAND = 0.6
_NULL_RUNS = 96
_NULL_STEPS = 96
_LIFT = 0.35
_LIFT_RUNS = 6
_HORIZON = 512
_FUTILE_RUNS = 3
_FUTILE_BAND = 0.2
_MUTANT_GAIN = 4.0
_REJECTING = ("stop_win", "stop_loss")
_MIRROR = {"stop_win": "stop_loss", "stop_loss": "stop_win", "stop_futile": "stop_futile", "continue": "continue"}
_NAMES = ("solo", "team-2", "team-3", "team-3-claimlock", "team-4", "team-4-board", "indep-2", "indep-3")
_LATTICE = (0.0, 0.25, 0.5, 0.75, 1.0)
_COSTS = (0.0, 0.4, 1.3, 2.6, 5.2)
_LATENCIES = (30.0, 90.0, 240.0, 600.0)
_TRIAL_COSTS = (0.1, 0.25, 0.3, 0.7, 1.1, 2.5)
_WIDTHS = (0.05, 0.1, 0.2, 0.4)
_BAD_NUMBERS: tuple[Any, ...] = (math.nan, math.inf, -math.inf, True, False, None, "0.5")
_CONFIG_REJECTS: dict[str, tuple[Any, ...]] = {
    "alpha": (0.0, 1.0, -0.1, 1.5, *_BAD_NUMBERS),
    "max_stake": (0.0, 0.4500001, -0.1, *_BAD_NUMBERS),
    "null_mean": (1.5, -1.0000001, *_BAD_NUMBERS),
    "futility_band": (0.0, -0.1, 2.5, *_BAD_NUMBERS),
    "cs_rho": (0.0, -1.0, 1e9, *_BAD_NUMBERS),
}
_ARM: dict[str, Any] = {"name": "solo", "reward_mean": 0.5, "pass_pow_k": 0.25, "cost_usd": 1.0, "latency_sec": 60.0}
_ARM_REJECTS: dict[str, tuple[Any, ...]] = {
    "name": ("", "x" * 65, 7, None),
    "reward_mean": (-0.1, 1.1, *_BAD_NUMBERS),
    "pass_pow_k": (-0.1, 1.1, *_BAD_NUMBERS),
    "cost_usd": (-0.01, 1e12, *_BAD_NUMBERS),
    "latency_sec": (-1.0, 1e12, *_BAD_NUMBERS),
}
_BUDGET: dict[str, Any] = {
    "name": "solo", "uncertainty_width": 0.2, "cost_per_trial_usd": 1.0, "trials_done": 2, "max_trials": 8,
}
_BUDGET_REJECTS: dict[str, tuple[Any, ...]] = {
    "name": ("", "x" * 65, 7, None),
    "uncertainty_width": (-0.1, 1e9, *_BAD_NUMBERS),
    "cost_per_trial_usd": (0.0, -1.0, 1e12, *_BAD_NUMBERS),
    "trials_done": (-1, 9, 1.5, True, None, "2"),
    "max_trials": (1, -1, 2.5, True, None, 10**9),
}


@dataclass(frozen=True)
class Impl:
    update: Callable[[BettingEProcess, float], BettingEProcess] = update_paired_eprocess
    decide: Callable[[BettingEProcess], SequentialDecision] = decide_sequential_arm
    frontier: Callable[[Sequence[ArmObservation]], tuple[ParetoRow, ...]] = pareto_frontier
    allocate: Callable[..., BatchPlan] = allocate_next_batch


def _raises(action: Callable[[], object]) -> bool:
    try:
        action()
    except ValueError:
        return True
    return False


def _merge(checks: Checks, more: Checks) -> None:
    for invariant, holds in more.items():
        checks[invariant] = checks.get(invariant, True) and holds


def _alive(state: BettingEProcess) -> bool:
    logs = (state.log_e_win, state.log_e_loss)
    return all(map(math.isfinite, logs)) and 0.0 < state.e_win < math.inf and 0.0 < state.e_loss < math.inf


def _draws(rng: Random, kind: int, mean: float, count: int) -> Iterator[float]:
    assert kind in (0, 1, 2) and abs(mean) < 1.0 and 0 < count <= MAX_STEPS
    width = rng.uniform(0.05, 1.0 - abs(mean))
    base = rng.uniform(max(0.0, -mean), min(1.0, 1.0 - mean))
    for _ in range(count):
        if kind == 0:
            yield 1.0 if rng.random() < (1.0 + mean) / 2.0 else -1.0
        elif kind == 1:
            yield max(-1.0, min(1.0, rng.uniform(mean - width, mean + width)))
        else:
            yield float(rng.random() < base + mean) - float(rng.random() < base)


def _unguarded_bet(state: BettingEProcess, difference: float, stake: float) -> BettingEProcess:
    centered = difference - state.config.null_mean
    factor = 1.0 + stake * centered
    growth = math.log(factor) if factor > 0.0 else math.nan
    return replace(
        state,
        steps=state.steps + 1,
        centered_sum=state.centered_sum + centered,
        centered_squares=state.centered_squares + centered * centered,
        log_e_win=state.log_e_win + (growth if stake > 0.0 else 0.0),
        log_e_loss=state.log_e_loss + (growth if stake < 0.0 else 0.0),
        last_stake=stake,
    )


def _lookahead_update(state: BettingEProcess, difference: float) -> BettingEProcess:
    peeked = predictable_stake(update_paired_eprocess(state, difference))
    return _unguarded_bet(state, difference, peeked)


def _unclamped_update(state: BettingEProcess, difference: float) -> BettingEProcess:
    stake = _MUTANT_GAIN * state.centered_sum / (STAKE_PRIOR + state.centered_squares)
    return _unguarded_bet(state, difference, stake)


def _never_futile(state: BettingEProcess) -> SequentialDecision:
    verdict = decide_sequential_arm(state)
    return replace(verdict, decision="continue") if verdict.decision == "stop_futile" else verdict


def _keep_dominated(arms: Sequence[ArmObservation]) -> tuple[ParetoRow, ...]:
    return tuple(replace(row, dominated_by=()) for row in pareto_frontier(arms))


def _overspend(arms: Sequence[ArmBudget], budget: float, **options: Any) -> BatchPlan:
    largest = max(arm.cost_per_trial_usd for arm in arms)
    return allocate_next_batch(arms, 2.0 * budget + largest, **options)


def _expected(layer: list[tuple[BettingEProcess, int]], depth: int, p_high: float, side: str) -> float:
    return math.fsum(
        p_high**highs * (1.0 - p_high) ** (depth - highs) * getattr(state, side) for state, highs in layer
    )


def _martingale(impl: Impl, rng: Random) -> Checks:
    center = rng.choice(_CENTERS)
    low, high = rng.uniform(-1.0, center - 0.2), rng.uniform(center + 0.2, 1.0)
    fair = (center - low) / (high - low)
    below, above = 0.8 * fair, fair + 0.2 * (1.0 - fair)
    checks = dict.fromkeys((
        "stake-uses-only-past-observations",
        "stake-within-max-stake",
        "wealth-strictly-positive-and-finite",
        "null-expected-wealth-equals-one",
        "composite-null-expected-wealth-at-most-one",
    ), True)
    layer = [(BettingEProcess(SequentialConfig(alpha=_ALPHA, null_mean=center)), 0)]
    for depth in range(1, _TREE_DEPTH + 1):
        grown: list[tuple[BettingEProcess, int]] = []
        for state, highs in layer:
            stake = predictable_stake(state)
            down, up = impl.update(state, low), impl.update(state, high)
            checks["stake-uses-only-past-observations"] &= down.last_stake == up.last_stake == stake
            checks["stake-within-max-stake"] &= max(abs(down.last_stake), abs(up.last_stake)) <= MAX_STAKE
            grown += [(down, highs), (up, highs + 1)]
        layer = grown
        if not all(_alive(state) for state, _ in layer):
            checks["wealth-strictly-positive-and-finite"] = False
            break
        checks["null-expected-wealth-equals-one"] &= all(
            abs(_expected(layer, depth, fair, side) - 1.0) <= _TOL for side in ("e_win", "e_loss")
        )
        worst = max(_expected(layer, depth, below, "e_win"), _expected(layer, depth, above, "e_loss"))
        checks["composite-null-expected-wealth-at-most-one"] &= worst <= 1.0 + _TOL
    assert len(layer) <= 2**_TREE_DEPTH
    return checks


def _adversarial(impl: Impl, rng: Random) -> Checks:
    state = BettingEProcess(SequentialConfig(alpha=_ALPHA, null_mean=rng.choice((0.0, 0.5, -0.5))))
    run = rng.randint(3, 9)
    alive = bounded = True
    for step in range(_WALK_STEPS):
        state = impl.update(state, 1.0 if (step // run) % 2 == 0 else -1.0)
        alive = _alive(state)
        if not alive:
            break
        bounded = bounded and abs(state.last_stake) <= MAX_STAKE
    return {
        "wealth-strictly-positive-and-finite": alive,
        "stake-within-max-stake": alive and bounded,
        "every-valid-difference-counted": alive and state.steps == _WALK_STEPS,
    }


def _verdict_checks(state: BettingEProcess, verdict: SequentialDecision) -> Checks:
    config, mean = state.config, state.mean
    assert mean is not None and state.steps > 0
    e_value = 0.5 * (state.e_win + state.e_loss)
    p = min(1.0, 1.0 / max(1.0, e_value))
    spread = state.steps + config.cs_rho
    radius = math.sqrt(spread * math.log(spread / (config.cs_rho * config.alpha**2))) / state.steps
    rejected = p <= config.alpha
    side = "stop_win" if state.e_win >= state.e_loss else "stop_loss"
    center, band = config.null_mean, config.futility_band
    inside = center - band < verdict.cs_low and verdict.cs_high < center + band
    return {
        "e-value-is-the-mean-of-both-one-sided-wealths": (verdict.e_win, verdict.e_loss, verdict.e_value)
        == (state.e_win, state.e_loss, e_value),
        "anytime-p-is-1-over-e-value-capped-at-1": verdict.anytime_p == p and 0.0 < p <= 1.0,
        "confidence-sequence-equals-clipped-hoeffding-mixture-boundary": math.isclose(
            verdict.cs_low, max(-1.0, mean - radius), abs_tol=_TOL
        ) and math.isclose(verdict.cs_high, min(1.0, mean + radius), abs_tol=_TOL),
        "confidence-sequence-contains-the-mean-within-minus-1-and-1": -1.0 <= verdict.cs_low <= mean
        <= verdict.cs_high <= 1.0,
        "stops-win-or-loss-exactly-when-anytime-p-is-at-most-alpha": (verdict.decision in _REJECTING) == rejected
        and (not rejected or verdict.decision == side),
        "stops-futile-exactly-when-confidence-sequence-is-inside-the-band": (verdict.decision == "stop_futile")
        == (inside and not rejected),
        "decision-is-named-with-a-reason-and-the-step": verdict.decision in DECISIONS
        and bool(verdict.reason)
        and (verdict.steps, verdict.mean) == (state.steps, mean),
    }


def _decisions(impl: Impl, rng: Random) -> Checks:
    config = SequentialConfig(alpha=_ALPHA, futility_band=_WIDE_BAND)
    streams = {
        "zero": [0.0] * _PEEK_STEPS,
        "lift": list(_draws(rng, 2, rng.choice((_LIFT, -_LIFT)), _PEEK_STEPS)),
        "null": list(_draws(rng, 0, 0.0, _PEEK_STEPS)),
    }
    checks: Checks = {}
    seen: dict[str, set[str]] = {}
    mirrored = True
    for label, stream in streams.items():
        state = twin = BettingEProcess(config)
        for difference in stream:
            state, twin = impl.update(state, difference), impl.update(twin, -difference)
            verdict, flipped = impl.decide(state), impl.decide(twin)
            _merge(checks, _verdict_checks(state, verdict))
            mirrored = mirrored and _MIRROR[verdict.decision] == flipped.decision and (
                flipped.e_win, flipped.e_loss, flipped.cs_low, flipped.cs_high
            ) == (verdict.e_loss, verdict.e_win, -verdict.cs_high, -verdict.cs_low)
            seen.setdefault(label, set()).add(verdict.decision)
    checks["negated-differences-mirror-the-decision"] = mirrored
    zero = seen["zero"]
    checks["zero-effect-reaches-a-futile-stop-and-never-rejects"] = "stop_futile" in zero and zero.isdisjoint(_REJECTING)
    return checks


def _beats(a: ArmObservation, b: ArmObservation) -> bool:
    quality = (a.reward_mean - b.reward_mean, a.pass_pow_k - b.pass_pow_k)
    gains = (*quality, b.cost_usd - a.cost_usd, b.latency_sec - a.latency_sec)
    return min(gains) >= 0.0 and max(gains) > 0.0


def _field(rng: Random) -> list[ArmObservation]:
    names = rng.sample(_NAMES, rng.randint(2, len(_NAMES) - 1))
    arms = [
        ArmObservation(
            name, rng.choice(_LATTICE), rng.choice(_LATTICE), rng.choice(_COSTS), rng.choice(_LATENCIES)
        )
        for name in names
    ]
    best = rng.choice(arms)
    spare = next(name for name in _NAMES if name not in names)
    arms.append(replace(best, name=spare, cost_usd=best.cost_usd + 1.0))
    return arms


def _row_order(row: ParetoRow) -> tuple[bool, float, float, float, float, str]:
    arm = row.arm
    return (bool(row.dominated_by), arm.cost_usd, arm.latency_sec, -arm.reward_mean, -arm.pass_pow_k, arm.name)


def _pareto(impl: Impl, rng: Random) -> Checks:
    arms = _field(rng)
    rows = impl.frontier(arms)
    by_name = {arm.name: arm for arm in arms}
    got = {row.arm.name: row.dominated_by for row in rows}
    if not (len(rows) == len(arms) and got.keys() == by_name.keys() and all(by_name[r.arm.name] == r.arm for r in rows)):
        return {"every-arm-reported-once-and-unchanged": False}
    truth = {arm.name: tuple(sorted(other.name for other in arms if _beats(other, arm))) for arm in arms}
    frontier = {row.arm.name for row in rows if row.on_frontier}
    return {
        "every-arm-reported-once-and-unchanged": True,
        "frontier-is-not-empty": bool(frontier),
        "no-frontier-arm-is-dominated": all(not truth[name] for name in frontier),
        "every-excluded-arm-has-a-verified-dominating-witness": all(
            row.on_frontier or (bool(row.dominated_by) and all(_beats(by_name[w], row.arm) for w in row.dominated_by))
            for row in rows
        ),
        "every-excluded-arm-has-a-witness-on-the-frontier": all(
            row.on_frontier or bool(frontier.intersection(row.dominated_by)) for row in rows
        ),
        "certificate-lists-every-dominator-in-name-order": got == truth,
        "dominance-is-irreflexive-and-asymmetric": all(
            name not in witnesses and all(name not in got[w] for w in witnesses) for name, witnesses in got.items()
        ),
        "dominance-is-transitive": all(
            set(got[w]) <= set(witnesses) for witnesses in got.values() for w in witnesses
        ),
        "rows-sorted-frontier-first-then-cost": list(rows) == sorted(rows, key=_row_order),
        "input-order-never-changes-the-report": impl.frontier(rng.sample(arms, len(arms))) == rows,
    }


def _budget_case(rng: Random, tight: bool) -> tuple[list[ArmBudget], float]:
    arms = []
    for name in rng.sample(_NAMES, rng.randint(2, 6)):
        done = rng.randint(0, 12)
        room = rng.randint(4, 12) if tight else rng.randint(0, 6)
        width = rng.choice(_WIDTHS) if tight else rng.choice((0.0, *_WIDTHS))
        arms.append(ArmBudget(name, width, rng.choice(_TRIAL_COSTS), done, done + room))
    fill = sum(
        arm.cost_per_trial_usd * (arm.max_trials - arm.trials_done) for arm in arms if arm.uncertainty_width > 0.0
    )
    share = rng.uniform(0.1, 0.3) if tight else rng.choice((0.0, rng.uniform(0.2, 1.5)))
    return arms, fill * share


def _plan_checks(impl: Impl, rng: Random, arms: list[ArmBudget], budget: float) -> Checks:
    plan = impl.allocate(arms, budget)
    by_name = {arm.name: arm for arm in arms}
    grants = dict(plan.trials)
    if [name for name, _ in plan.trials] != sorted(by_name):
        return {"one-count-for-each-arm-in-name-order": False}
    spent = sum((Fraction(by_name[name].cost_per_trial_usd) * count for name, count in grants.items()), Fraction(0))
    left = Fraction(budget) - spent
    useful = [arm for arm in arms if arm.uncertainty_width > 0.0]
    open_arms = [arm for arm in useful if arm.trials_done + grants[arm.name] < arm.max_trials]
    first = min(
        (a for a in useful if a.trials_done < a.max_trials and a.cost_per_trial_usd <= budget),
        key=lambda a: (-a.uncertainty_width / a.cost_per_trial_usd, a.name),
        default=None,
    )
    total = sum(grants.values())
    cap = rng.randint(0, total + 1)
    capped = dict(impl.allocate(arms, budget, max_batch_trials=cap).trials)
    return {
        "one-count-for-each-arm-in-name-order": True,
        "counts-are-non-negative-whole-numbers": all(type(count) is int and count >= 0 for count in grants.values()),
        "spend-never-exceeds-remaining-budget": spent <= Fraction(budget),
        "max-trials-respected": all(by_name[n].trials_done + count <= by_name[n].max_trials for n, count in grants.items()),
        "reported-spend-and-rest-equal-the-exact-sums": (plan.spent_usd, plan.unspent_usd) == (float(spent), float(left)),
        "no-trial-for-an-arm-without-uncertainty": all(grants[a.name] == 0 for a in arms if a.uncertainty_width == 0.0),
        "no-affordable-useful-trial-left": total == MAX_BATCH_TRIALS
        or all(Fraction(arm.cost_per_trial_usd) > left for arm in open_arms),
        "first-trial-goes-to-the-most-efficient-affordable-arm": first is None or grants[first.name] >= 1,
        "batch-cap-keeps-a-prefix-of-the-greedy-sequence": capped.keys() == grants.keys()
        and sum(capped.values()) == min(cap, total)
        and all(capped[name] <= count for name, count in grants.items()),
        "input-order-never-changes-the-plan": impl.allocate(rng.sample(arms, len(arms)), budget) == plan,
    }


def _allocator(impl: Impl, rng: Random) -> Checks:
    checks: Checks = {}
    for tight in (True, False):
        arms, budget = _budget_case(rng, tight)
        _merge(checks, _plan_checks(impl, rng, arms, budget))
    return checks


_SECTIONS: dict[str, Callable[[Impl, Random], Checks]] = {
    "martingale": _martingale,
    "adversarial": _adversarial,
    "decision": _decisions,
    "pareto": _pareto,
    "allocator": _allocator,
}
_MUTANTS: tuple[tuple[str, Impl, str, str], ...] = (
    ("lookahead-stake-leak", Impl(update=_lookahead_update), "martingale", "null-expected-wealth-equals-one"),
    ("negative-wealth-stake", Impl(update=_unclamped_update), "adversarial", "wealth-strictly-positive-and-finite"),
    ("ignore-futility-stop", Impl(decide=_never_futile), "decision",
     "stops-futile-exactly-when-confidence-sequence-is-inside-the-band"),
    ("pareto-keep-dominated", Impl(frontier=_keep_dominated), "pareto", "no-frontier-arm-is-dominated"),
    ("allocator-overspend-budget", Impl(allocate=_overspend), "allocator", "spend-never-exceeds-remaining-budget"),
)


def _rng(seed: int, part: str) -> Random:
    return Random(f"{seed}:sequential:{part}")


def _sections(seed: int, require: Require) -> None:
    real = Impl()
    for section, check in _SECTIONS.items():
        for invariant, holds in check(real, _rng(seed, section)).items():
            require(f"sequential/{section}", invariant, holds)
    caught = 0
    for name, mutant, section, invariant in _MUTANTS:
        checks = _SECTIONS[section](mutant, _rng(seed, section))
        failed = sorted(key for key, holds in checks.items() if not holds)
        hit = checks.get(invariant) is False
        caught += hit
        require(f"sequential/mutant/{name}", f"mutant-breaks-{invariant}", hit, f"broke {failed}")
    require("sequential/mutant", "every-seeded-mutant-caught", caught == len(_MUTANTS) >= 5,
            f"{caught}/{len(_MUTANTS)} caught")


def _accepted(build: Callable[..., object], base: dict[str, Any], rejects: dict[str, tuple[Any, ...]]) -> list[str]:
    return [
        f"{field}={bad!r}"
        for field, values in rejects.items()
        for bad in values
        if not _raises(lambda field=field, bad=bad: build(**{**base, field: bad}))
    ]


def _rejections(require: Require) -> None:
    step = "sequential/reject"
    state = BettingEProcess()
    differences: tuple[Any, ...] = (*_BAD_NUMBERS, 1.0 + 1e-12, -1.0000001, 2, -3, 10**400)
    kept = [repr(bad) for bad in differences if not _raises(lambda bad=bad: update_paired_eprocess(state, bad))]
    require(step, "invalid-difference-raises-value-error", not kept, ", ".join(kept))
    require(step, "endpoints-and-whole-numbers-in-range-accepted",
            all(update_paired_eprocess(state, good).steps == 1 for good in (-1.0, 1.0, 0, 1, -1)))
    full = replace(state, steps=MAX_STEPS)
    require(step, "step-bound-raises-value-error", _raises(lambda: update_paired_eprocess(full, 0.0)))
    tables: tuple[tuple[str, Callable[..., object], dict[str, Any], dict[str, tuple[Any, ...]]], ...] = (
        ("config", SequentialConfig, {}, _CONFIG_REJECTS),
        ("observation", ArmObservation, _ARM, _ARM_REJECTS),
        ("budget-arm", ArmBudget, _BUDGET, _BUDGET_REJECTS),
    )
    for label, build, base, rejects in tables:
        accepted = _accepted(build, base, rejects)
        require(step, f"invalid-{label}-value-raises-value-error", not accepted, ", ".join(accepted[:6]))
    arm, lane = ArmObservation(**_ARM), ArmBudget(**_BUDGET)
    crowd = [replace(arm, name=f"a{index}") for index in range(MAX_ARMS + 1)]
    lists: tuple[Any, ...] = ([arm, arm], crowd, [lane], None, iter([arm]))
    require(step, "invalid-observation-list-raises-value-error",
            all(_raises(lambda bad=bad: pareto_frontier(bad)) for bad in lists))
    lanes: tuple[Any, ...] = ([lane, lane], [arm], None, iter([lane]))
    budgets: tuple[Any, ...] = (-0.01, 1e12, *_BAD_NUMBERS)
    caps: tuple[Any, ...] = (-1, 1.5, True, None, MAX_BATCH_TRIALS + 1)
    require(step, "invalid-allocator-input-raises-value-error",
            all(_raises(lambda bad=bad: allocate_next_batch(bad, 5.0)) for bad in lanes)
            and all(_raises(lambda bad=bad: allocate_next_batch([lane], bad)) for bad in budgets)
            and all(_raises(lambda bad=bad: allocate_next_batch([lane], 5.0, max_batch_trials=bad)) for bad in caps))
    require(step, "no-arm-gives-an-empty-report-and-an-untouched-budget",
            pareto_frontier([]) == () and allocate_next_batch([], 5.0) == BatchPlan((), 0.0, 5.0))
    rich = replace(state, steps=1_000, log_e_win=5_000.0, log_e_loss=-5_000.0)
    verdict = decide_sequential_arm(rich)
    require(step, "reported-wealth-stays-strictly-positive-and-finite-at-extreme-log-wealth",
            0.0 < verdict.e_loss < verdict.e_win < math.inf and math.isfinite(verdict.e_value)
            and 0.0 < verdict.anytime_p <= _ALPHA and verdict.decision == "stop_win")
    tiny = decide_sequential_arm(replace(rich, config=SequentialConfig(alpha=5e-324)))
    require(step, "smallest-positive-alpha-never-divides-by-zero",
            tiny.decision == "continue" and -1.0 <= tiny.cs_low <= tiny.cs_high <= 1.0)


def _calibration(rng: Random, require: Require) -> None:
    step = "sequential/null"
    alarms = misses = 0
    healthy = True
    for index in range(_NULL_RUNS):
        center = rng.choice(_CENTERS)
        state = BettingEProcess(SequentialConfig(alpha=_ALPHA, null_mean=center))
        alarm = miss = False
        for difference in _draws(rng, index % 3, center, _NULL_STEPS):
            state = update_paired_eprocess(state, difference)
            verdict = decide_sequential_arm(state)
            healthy = healthy and _alive(state) and 0.0 < verdict.e_value < math.inf and 0.0 < verdict.anytime_p <= 1.0
            alarm = alarm or verdict.decision in _REJECTING
            miss = miss or not verdict.cs_low <= center <= verdict.cs_high
        alarms += alarm
        misses += miss
    limit = _ALPHA + 3.0 * math.sqrt(_ALPHA * (1.0 - _ALPHA) / _NULL_RUNS)
    require(step, "wealth-strictly-positive-and-finite-at-every-peek", healthy)
    for name, count in (("false-alarm", alarms), ("confidence-sequence-miss", misses)):
        require(step, f"{name}-rate-below-alpha-plus-three-binomial-standard-errors", count / _NULL_RUNS <= limit,
                f"{count}/{_NULL_RUNS} = {count / _NULL_RUNS:.4f}; limit {limit:.4f}")


def _power(rng: Random, require: Require) -> None:
    config = SequentialConfig(alpha=_ALPHA)
    for lift, wanted in ((_LIFT, "stop_win"), (-_LIFT, "stop_loss")):
        step = f"sequential/power/{wanted}"
        verdicts = [run_sequential_arm(_draws(rng, 2, lift, _HORIZON), config) for _ in range(_LIFT_RUNS)]
        stops = [verdict.steps for verdict in verdicts]
        saved = 1.0 - sum(stops) / (_LIFT_RUNS * _HORIZON)
        require(step, "true-lift-stops-in-the-correct-direction",
                all(verdict.decision == wanted for verdict in verdicts), str([v.decision for v in verdicts]))
        require(step, "stop-has-anytime-p-at-most-alpha-and-mean-on-the-lift-side",
                all(v.anytime_p <= _ALPHA and v.mean is not None and v.mean * lift > 0.0 for v in verdicts))
        require(step, "early-stop-saves-three-quarters-of-the-horizon", saved >= 0.75,
                f"stops {stops}; saved {saved:.3f}")


def _futility(rng: Random, require: Require) -> None:
    step = "sequential/futility"
    narrow = SequentialConfig(alpha=_ALPHA, futility_band=_FUTILE_BAND)
    wide = replace(narrow, futility_band=2.0 * _FUTILE_BAND)
    for _ in range(_FUTILE_RUNS):
        noise = rng.uniform(0.01, 0.05)
        stream = [rng.uniform(-noise, noise) for _ in range(_HORIZON)]
        verdict, early = run_sequential_arm(stream, narrow), run_sequential_arm(stream, wide)
        require(step, "zero-effect-stops-futile-before-the-horizon",
                verdict.decision == early.decision == "stop_futile" and verdict.steps < _HORIZON,
                f"{verdict.decision} at {verdict.steps}")
        require(step, "futile-stop-has-the-confidence-sequence-inside-the-band",
                -_FUTILE_BAND < verdict.cs_low <= verdict.cs_high < _FUTILE_BAND)
        require(step, "wider-band-never-stops-later", 0 < early.steps <= verdict.steps,
                f"{early.steps} versus {verdict.steps}")


def _trace(seed: int) -> str:
    rng = _rng(seed, "trace")
    config = SequentialConfig(alpha=_ALPHA, futility_band=_WIDE_BAND)
    state = BettingEProcess(config)
    peeks = []
    for difference in _draws(rng, 1, 0.0, _PEEK_STEPS):
        state = update_paired_eprocess(state, difference)
        peeks.append(decide_sequential_arm(state))
    lift = run_sequential_arm(_draws(rng, 2, _LIFT, _HORIZON), config)
    arms, budget = _budget_case(rng, True)
    record = (state, peeks, lift, pareto_frontier(_field(rng)), allocate_next_batch(arms, budget))
    return hashlib.sha256(repr(record).encode()).hexdigest()


def _determinism(seed: int, require: Require) -> None:
    step = "sequential/determinism"
    first, second, other = _trace(seed), _trace(seed), _trace((seed + 1) % 2**64)
    require(step, "same-seed-gives-the-same-digest", first == second, f"{first} versus {second}")
    require(step, "another-seed-gives-another-digest", first != other)
    config = SequentialConfig(alpha=_ALPHA)
    stream = list(_draws(_rng(seed, "replay"), 2, -_LIFT, _HORIZON))
    state = BettingEProcess(config)
    verdict = decide_sequential_arm(state)
    for difference in stream:
        state = update_paired_eprocess(state, difference)
        verdict = decide_sequential_arm(state)
        if verdict.decision != "continue":
            break
    require(step, "one-call-run-equals-step-by-step-peeking", run_sequential_arm(stream, config) == verdict)


def run_checks(seed: int, require_fn: Require) -> None:
    assert type(seed) is int and 0 <= seed < 2**64
    _sections(seed, require_fn)
    _rejections(require_fn)
    _calibration(_rng(seed, "null"), require_fn)
    _power(_rng(seed, "power"), require_fn)
    _futility(_rng(seed, "futility"), require_fn)
    _determinism(seed, require_fn)

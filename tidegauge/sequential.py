from __future__ import annotations

import heapq
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import islice

MAX_STEPS = 100_000
MAX_STAKE = 0.45
MAX_ARMS = 64
MAX_NAME_LENGTH = 64
MAX_TRIALS = 1_000_000
MAX_BATCH_TRIALS = 4_096
MAX_USD = 1e9
MIN_TRIAL_COST_USD = 1e-9
MAX_LATENCY_SEC = 1e9
MAX_WIDTH = 1e6
MAX_FUTILITY_BAND = 2.0
LOG_WEALTH_LIMIT = 700.0
STAKE_PRIOR = 1.0
DECISIONS = ("stop_win", "stop_loss", "stop_futile", "continue")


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
        raise ValueError(f"{label} needs a number in {left}{low:g}, {high:g}{right}. It got {value!r}")
    return float(value)


def _whole(label: str, value: object, low: int, high: int) -> int:
    assert low <= high
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{label} needs a whole number from {low} to {high}. It got {value!r}")
    return value


def _name(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_NAME_LENGTH:
        raise ValueError(f"an arm name needs 1 to {MAX_NAME_LENGTH} characters. It got {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class SequentialConfig:
    alpha: float = 0.05
    max_stake: float = MAX_STAKE
    null_mean: float = 0.0
    futility_band: float = 0.1
    cs_rho: float = 32.0

    def __post_init__(self) -> None:
        _number("alpha", self.alpha, 0.0, 1.0, open_low=True, open_high=True)
        _number("max_stake", self.max_stake, 0.0, MAX_STAKE, open_low=True)
        _number("null_mean", self.null_mean, -1.0, 1.0)
        _number("futility_band", self.futility_band, 0.0, MAX_FUTILITY_BAND, open_low=True)
        _number("cs_rho", self.cs_rho, 0.0, float(MAX_STEPS), open_low=True)
        assert self.max_stake * (1.0 + abs(self.null_mean)) < 1.0


def _wealth(log_wealth: float) -> float:
    assert math.isfinite(log_wealth)
    wealth = math.exp(max(-LOG_WEALTH_LIMIT, min(LOG_WEALTH_LIMIT, log_wealth)))
    assert 0.0 < wealth < math.inf
    return wealth


@dataclass(frozen=True, slots=True)
class BettingEProcess:
    config: SequentialConfig = SequentialConfig()
    steps: int = 0
    centered_sum: float = 0.0
    centered_squares: float = 0.0
    log_e_win: float = 0.0
    log_e_loss: float = 0.0
    last_stake: float = 0.0

    @property
    def e_win(self) -> float:
        return _wealth(self.log_e_win)

    @property
    def e_loss(self) -> float:
        return _wealth(self.log_e_loss)

    @property
    def mean(self) -> float | None:
        if self.steps == 0:
            return None
        return max(-1.0, min(1.0, self.config.null_mean + self.centered_sum / self.steps))


@dataclass(frozen=True, slots=True)
class SequentialDecision:
    decision: str
    reason: str
    steps: int
    mean: float | None
    e_win: float
    e_loss: float
    e_value: float
    anytime_p: float
    cs_low: float
    cs_high: float
    next_stake: float


def _require_state(state: BettingEProcess) -> None:
    assert isinstance(state, BettingEProcess) and isinstance(state.config, SequentialConfig)
    assert type(state.steps) is int and 0 <= state.steps <= MAX_STEPS
    assert abs(state.centered_sum) <= 2.0 * state.steps
    assert 0.0 <= state.centered_squares <= 4.0 * state.steps
    assert math.isfinite(state.log_e_win) and math.isfinite(state.log_e_loss)
    assert abs(state.last_stake) <= state.config.max_stake


def _stake(state: BettingEProcess) -> float:
    limit = state.config.max_stake
    kelly = state.centered_sum / (STAKE_PRIOR + state.centered_squares)
    stake = max(-limit, min(limit, kelly))
    assert -limit <= stake <= limit
    return stake


def predictable_stake(state: BettingEProcess) -> float:
    _require_state(state)
    return _stake(state)


def update_paired_eprocess(state: BettingEProcess, difference: float) -> BettingEProcess:
    _require_state(state)
    observed = _number("a paired difference", difference, -1.0, 1.0)
    if state.steps >= MAX_STEPS:
        raise ValueError(f"a sequential comparison takes at most {MAX_STEPS} paired differences")
    stake = _stake(state)
    centered = observed - state.config.null_mean
    factor = 1.0 + stake * centered
    assert 0.0 < factor < 2.0, "the betting factor must stay strictly positive"
    growth = math.log(factor)
    updated = BettingEProcess(
        state.config,
        state.steps + 1,
        state.centered_sum + centered,
        state.centered_squares + centered * centered,
        state.log_e_win + (growth if stake > 0.0 else 0.0),
        state.log_e_loss + (growth if stake < 0.0 else 0.0),
        stake,
    )
    assert math.isfinite(updated.log_e_win) and math.isfinite(updated.log_e_loss)
    return updated


def _confidence_sequence(state: BettingEProcess) -> tuple[float, float]:
    mean = state.mean
    if mean is None:
        return -1.0, 1.0
    config, steps = state.config, state.steps
    spread = steps + config.cs_rho
    radius = math.sqrt(spread * (math.log(spread / config.cs_rho) - 2.0 * math.log(config.alpha))) / steps
    assert radius > 0.0
    low, high = max(-1.0, mean - radius), min(1.0, mean + radius)
    assert -1.0 <= low <= mean <= high <= 1.0
    return low, high


def confidence_sequence(state: BettingEProcess) -> tuple[float, float]:
    _require_state(state)
    return _confidence_sequence(state)


def decide_sequential_arm(state: BettingEProcess) -> SequentialDecision:
    _require_state(state)
    config = state.config
    low, high = _confidence_sequence(state)
    e_win, e_loss = state.e_win, state.e_loss
    e_value = 0.5 * (e_win + e_loss)
    anytime_p = min(1.0, 1.0 / max(1.0, e_value))
    center, band = config.null_mean, config.futility_band
    interval = f"confidence sequence [{low:.4f}, {high:.4f}]"
    if anytime_p <= config.alpha:
        decision = "stop_win" if e_win >= e_loss else "stop_loss"
        side = "above" if decision == "stop_win" else "below"
        reason = f"anytime p {anytime_p:.4g} <= alpha {config.alpha:g}: the mean paired difference is {side} {center:g}"
    elif state.steps > 0 and center - band < low and high < center + band:
        decision = "stop_futile"
        reason = f"{interval} is inside {center:g} +/- {band:g}: no larger effect is plausible"
    else:
        decision = "continue"
        reason = f"anytime p {anytime_p:.4g} > alpha {config.alpha:g} and {interval} is not inside {center:g} +/- {band:g}"
    assert decision in DECISIONS and 0.0 < anytime_p <= 1.0 and 0.0 < e_value < math.inf
    return SequentialDecision(
        decision, reason, state.steps, state.mean, e_win, e_loss, e_value, anytime_p, low, high, _stake(state)
    )


def run_sequential_arm(differences: Iterable[float], config: SequentialConfig | None = None) -> SequentialDecision:
    state = BettingEProcess(SequentialConfig() if config is None else config)
    verdict = decide_sequential_arm(state)
    for difference in islice(differences, MAX_STEPS + 1):
        state = update_paired_eprocess(state, difference)
        verdict = decide_sequential_arm(state)
        if verdict.decision != "continue":
            break
    assert verdict.steps == state.steps <= MAX_STEPS
    return verdict


@dataclass(frozen=True, slots=True)
class ArmObservation:
    name: str
    reward_mean: float
    pass_pow_k: float
    cost_usd: float
    latency_sec: float

    def __post_init__(self) -> None:
        _name(self.name)
        _number(f"reward_mean of {self.name}", self.reward_mean, 0.0, 1.0)
        _number(f"pass_pow_k of {self.name}", self.pass_pow_k, 0.0, 1.0)
        _number(f"cost_usd of {self.name}", self.cost_usd, 0.0, MAX_USD)
        _number(f"latency_sec of {self.name}", self.latency_sec, 0.0, MAX_LATENCY_SEC)


@dataclass(frozen=True, slots=True)
class ParetoRow:
    arm: ArmObservation
    dominated_by: tuple[str, ...]

    @property
    def on_frontier(self) -> bool:
        return not self.dominated_by


def _by_name[T: (ArmObservation, ArmBudget)](arms: Sequence[T], kind: type[T]) -> dict[str, T]:
    if not isinstance(arms, (list, tuple)) or len(arms) > MAX_ARMS:
        raise ValueError(f"arms need a list of at most {MAX_ARMS} {kind.__name__} values")
    named: dict[str, T] = {}
    for arm in arms:
        if not isinstance(arm, kind) or arm.name in named:
            raise ValueError(f"each arm needs to be a {kind.__name__} with a name of its own. It got {arm!r}")
        named[arm.name] = arm
    assert len(named) == len(arms)
    return named


def _dominates(a: ArmObservation, b: ArmObservation) -> bool:
    no_worse = (
        a.reward_mean >= b.reward_mean
        and a.pass_pow_k >= b.pass_pow_k
        and a.cost_usd <= b.cost_usd
        and a.latency_sec <= b.latency_sec
    )
    better = (
        a.reward_mean > b.reward_mean
        or a.pass_pow_k > b.pass_pow_k
        or a.cost_usd < b.cost_usd
        or a.latency_sec < b.latency_sec
    )
    return no_worse and better


def _pareto_order(row: ParetoRow) -> tuple[bool, float, float, float, float, str]:
    arm = row.arm
    return (not row.on_frontier, arm.cost_usd, arm.latency_sec, -arm.reward_mean, -arm.pass_pow_k, arm.name)


def pareto_frontier(arms: Sequence[ArmObservation]) -> tuple[ParetoRow, ...]:
    named = _by_name(arms, ArmObservation)
    rows = [
        ParetoRow(arm, tuple(sorted(other.name for other in named.values() if _dominates(other, arm))))
        for arm in named.values()
    ]
    rows.sort(key=_pareto_order)
    frontier = {row.arm.name for row in rows if row.on_frontier}
    assert len(rows) == len(named) and bool(frontier) == bool(rows)
    assert all(row.on_frontier or frontier.intersection(row.dominated_by) for row in rows)
    assert all(row.arm.name not in row.dominated_by for row in rows)
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class ArmBudget:
    name: str
    uncertainty_width: float
    cost_per_trial_usd: float
    trials_done: int
    max_trials: int

    def __post_init__(self) -> None:
        _name(self.name)
        _number(f"uncertainty_width of {self.name}", self.uncertainty_width, 0.0, MAX_WIDTH)
        _number(f"cost_per_trial_usd of {self.name}", self.cost_per_trial_usd, MIN_TRIAL_COST_USD, MAX_USD)
        done = _whole(f"trials_done of {self.name}", self.trials_done, 0, MAX_TRIALS)
        _whole(f"max_trials of {self.name}", self.max_trials, done, MAX_TRIALS)


@dataclass(frozen=True, slots=True)
class BatchPlan:
    trials: tuple[tuple[str, int], ...]
    spent_usd: float
    unspent_usd: float


def _efficiency(arm: ArmBudget, granted: int) -> float:
    assert 0 <= granted <= arm.max_trials - arm.trials_done
    shrink = math.sqrt((arm.trials_done + 1) / (arm.trials_done + granted + 1))
    efficiency = arm.uncertainty_width * shrink / arm.cost_per_trial_usd
    assert 0.0 <= efficiency < math.inf
    return efficiency


def allocate_next_batch(
    arms: Sequence[ArmBudget], remaining_budget_usd: float, *, max_batch_trials: int = MAX_BATCH_TRIALS
) -> BatchPlan:
    budget = Fraction(_number("remaining_budget_usd", remaining_budget_usd, 0.0, MAX_USD))
    limit = _whole("max_batch_trials", max_batch_trials, 0, MAX_BATCH_TRIALS)
    named = _by_name(arms, ArmBudget)
    costs = {name: Fraction(arm.cost_per_trial_usd) for name, arm in named.items()}
    grants = dict.fromkeys(sorted(named), 0)
    queue = [
        (-_efficiency(arm, 0), name)
        for name, arm in named.items()
        if arm.uncertainty_width > 0.0 and arm.trials_done < arm.max_trials
    ]
    heapq.heapify(queue)
    spent = Fraction(0)
    granted = 0
    for _ in range(limit + len(queue)):
        if not queue or granted == limit:
            break
        _, name = heapq.heappop(queue)
        arm = named[name]
        if spent + costs[name] > budget:
            continue
        grants[name] += 1
        granted += 1
        spent += costs[name]
        if arm.trials_done + grants[name] < arm.max_trials:
            heapq.heappush(queue, (-_efficiency(arm, grants[name]), name))
    assert 0 <= spent <= budget and granted == sum(grants.values()) <= limit
    assert all(0 <= count <= named[name].max_trials - named[name].trials_done for name, count in grants.items())
    assert spent == sum((costs[name] * count for name, count in grants.items()), Fraction(0))
    return BatchPlan(tuple(grants.items()), float(spent), float(budget - spent))

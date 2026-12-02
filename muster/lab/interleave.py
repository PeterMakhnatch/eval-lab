from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from hashlib import sha256
from random import Random
from typing import Any

from muster.lab import api, episode
from muster.lab.schedule import Scripted, parse

HAZARD_KINDS = ("order_race_witness", "starvation_hazard", "burst_amplification",
                "flaky_pass_under_schedule")
SEVERITIES = ("critical", "high", "medium")
VERDICTS = ("order_invariant", "schedule_sensitive", "race_broken")
BASELINE = "round_robin"
_SCHEMA = "muster-lab-interleave/v1"
_MAX_SEED = 2**64 - 1
_MAX_RANDOM_PROBES = 256
_MAX_BURST_SIZES = 16
_MAX_BURST = 20_000
_MAX_SEATS = 64
_MAX_SEAT_NAME = 128
_MAX_TEXT = 131_072
_MAX_PAIRS = 4
_MAX_PROBES = 2 + _MAX_BURST_SIZES + _MAX_SEATS + _MAX_RANDOM_PROBES
_MAX_HAZARDS = 2 + _MAX_BURST_SIZES + _MAX_SEATS
_MAX_WITNESS_ORDER = 2 * api.MAX_STEPS
Order = tuple[str, ...]
Stats = tuple[float, float, float, float, float]


def _finite(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _count(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _seat_name(seat: object) -> bool:
    return (isinstance(seat, str) and 0 < len(seat) <= _MAX_SEAT_NAME and seat == seat.strip()
            and seat.isprintable() and "," not in seat and ":" not in seat)


def _order_ok(order: object, limit: int) -> bool:
    return (isinstance(order, tuple) and len(order) <= limit
            and all(_seat_name(seat) for seat in order))


@dataclass(frozen=True)
class InterleaveConfig:
    measure: str = "reward"
    pass_threshold: float = 1.0
    random_probes: int = 8
    burst_sizes: tuple[int, ...] = (2, 3)
    max_steps: int = api.MAX_STEPS
    min_seat_share: float = 0.15
    seed: int = 0

    def __post_init__(self) -> None:
        assert isinstance(self.measure, str) and self.measure, "measure must be a name"
        assert _finite(self.pass_threshold), "pass_threshold must be a finite number"
        assert _count(self.random_probes, 0, _MAX_RANDOM_PROBES), "random_probes out of range"
        assert isinstance(self.burst_sizes, tuple), "burst_sizes must be a tuple"
        assert len(self.burst_sizes) <= _MAX_BURST_SIZES, "too many burst sizes"
        assert all(_count(size, 1, _MAX_BURST) for size in self.burst_sizes), (
            "each burst size must be an integer from 1 to 20000")
        assert len(set(self.burst_sizes)) == len(self.burst_sizes), "a burst size repeats"
        assert _count(self.max_steps, 1, api.MAX_STEPS), "max_steps out of range"
        assert _finite(self.min_seat_share) and 0.0 <= self.min_seat_share <= 1.0, (
            "min_seat_share must be a finite number from 0 to 1")
        assert _count(self.seed, 0, _MAX_SEED), "seed must be an unsigned 64-bit integer"


@dataclass(frozen=True)
class ScheduleProbe:
    label: str
    schedule_text: str
    reward: float
    ended: str
    steps: dict[str, int]
    order: Order

    def __post_init__(self) -> None:
        assert isinstance(self.label, str) and self.label, "probe label is empty"
        assert isinstance(self.schedule_text, str) and self.schedule_text, "schedule text is empty"
        assert _finite(self.reward), "probe reward must be a finite number"
        assert self.ended in api.ENDED, f"unknown episode end: {self.ended!r}"
        assert _order_ok(self.order, api.MAX_STEPS), "probe order must be a bounded seat tuple"
        assert isinstance(self.steps, dict) and 0 < len(self.steps) <= _MAX_SEATS, (
            "probe steps must name 1 to 64 seats")
        assert all(_seat_name(seat) and _count(turns, 0, api.MAX_STEPS)
                   for seat, turns in self.steps.items()), "probe steps are invalid"
        assert Counter(self.order) == Counter(self.steps), "probe steps do not match its order"


@dataclass(frozen=True)
class SwapWitness:
    swap_index: int
    seat_first: str
    seat_second: str
    pass_order: Order
    fail_order: Order
    pass_reward: float
    fail_reward: float

    def __post_init__(self) -> None:
        first, second, index = self.pass_order, self.fail_order, self.swap_index
        assert _order_ok(first, _MAX_WITNESS_ORDER) and _order_ok(second, _MAX_WITNESS_ORDER), (
            "witness orders must be bounded seat tuples")
        assert len(first) == len(second), "witness orders must have the same length"
        assert _count(index, 0, len(first) - 2), "swap index out of range"
        assert first[index] == second[index + 1] and first[index + 1] == second[index], (
            "witness orders do not swap the 2 turns")
        assert first[index] != first[index + 1], "witness swaps 2 turns of the same seat"
        assert first[:index] == second[:index] and first[index + 2:] == second[index + 2:], (
            "witness orders differ outside the swap")
        assert (self.seat_first, self.seat_second) == (first[index], first[index + 1]), (
            "witness seats do not match the swap")
        assert _finite(self.pass_reward) and _finite(self.fail_reward), (
            "witness rewards must be finite numbers")
        assert self.pass_reward > self.fail_reward, "pass reward must be above fail reward"


@dataclass(frozen=True)
class HazardFinding:
    kind: str
    severity: str
    seats: Order
    detail: str
    probe_label: str

    def __post_init__(self) -> None:
        assert self.kind in HAZARD_KINDS, f"unknown hazard kind: {self.kind!r}"
        assert self.severity in SEVERITIES, f"unknown severity: {self.severity!r}"
        assert _order_ok(self.seats, _MAX_SEATS) and self.seats, "hazard must name seats"
        assert len(set(self.seats)) == len(self.seats), "hazard repeats a seat"
        assert isinstance(self.detail, str) and self.detail, "hazard detail is empty"
        assert isinstance(self.probe_label, str) and self.probe_label, "hazard probe is empty"


@dataclass(frozen=True)
class InterleaveReport:
    verdict: str
    baseline_reward: float
    min_reward: float
    max_reward: float
    fragility_gap: float
    pass_rate: float
    probes: tuple[ScheduleProbe, ...]
    witness: SwapWitness | None
    hazards: tuple[HazardFinding, ...]
    digest: str

    def __post_init__(self) -> None:
        probes, hazards, witness = self.probes, self.hazards, self.witness
        stats = (self.baseline_reward, self.min_reward, self.max_reward, self.fragility_gap,
                 self.pass_rate)
        assert self.verdict in VERDICTS, f"unknown verdict: {self.verdict!r}"
        assert isinstance(probes, tuple) and 0 < len(probes) <= _MAX_PROBES, "probes out of range"
        assert all(isinstance(probe, ScheduleProbe) for probe in probes), "invalid probe"
        labels = [probe.label for probe in probes]
        rewards = [probe.reward for probe in probes]
        assert labels[0] == BASELINE and len(set(labels)) == len(labels), "invalid probe labels"
        assert all(_finite(value) for value in stats), "report numbers must be finite"
        assert stats[:3] == (rewards[0], min(rewards), max(rewards)), "rewards do not match probes"
        assert self.fragility_gap == self.max_reward - self.min_reward, "gap is not max - min"
        assert 0.0 <= self.pass_rate <= 1.0, "pass_rate out of range"
        assert witness is None or isinstance(witness, SwapWitness), "invalid witness"
        assert isinstance(hazards, tuple) and len(hazards) <= _MAX_HAZARDS, "hazards out of range"
        assert all(isinstance(hazard, HazardFinding) and hazard.probe_label in labels
                   for hazard in hazards), "a hazard names no probe of this report"
        races = sum(hazard.kind == "order_race_witness" for hazard in hazards)
        assert races == (witness is not None), "witness and race finding do not agree"
        assert witness is None or 0.0 < self.pass_rate < 1.0, "witness without pass and fail"
        assert witness is None or self.verdict == "race_broken", "witness without race_broken"
        assert self.verdict != "order_invariant" or (self.fragility_gap == 0.0 and not hazards), (
            "order_invariant with a gap or a hazard")
        assert self.digest == _digest(self.verdict, stats, probes, witness, hazards), (
            "digest does not match the report")


DEFAULT_CONFIG = InterleaveConfig()


def _passes(reward: float, threshold: float) -> bool:
    return reward >= threshold


def _measure(result: api.Episode, measure: str) -> float:
    value = result.rewards.get(measure)
    assert (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value)), f"measure {measure!r} must be a finite number: {value!r}"
    return float(value)


def _seats(lineup: dict[str, str]) -> Order:
    assert isinstance(lineup, dict) and 0 < len(lineup) <= _MAX_SEATS, (
        "lineup must name 1 to 64 seats")
    assert all(_seat_name(seat) for seat in lineup), "lineup has an invalid seat name"
    return tuple(sorted(lineup))


def _pad(order: Order, own: Counter[str], most: dict[str, int]) -> Order:
    return (*order, *(seat for seat in sorted(most) for _ in range(most[seat] - own[seat])))


def _trim(order: Order, least: dict[str, int]) -> Order:
    left = dict(least)
    kept = []
    for seat in order:
        if left[seat] > 0:
            left[seat] -= 1
            kept.append(seat)
    return tuple(kept)


def _align(first: Order, second: Order) -> tuple[tuple[Order, Order], ...]:
    counts = Counter(first), Counter(second)
    if counts[0] == counts[1]:
        return ((first, second),)
    seats = sorted(set(first) | set(second))
    most = {seat: max(counts[0][seat], counts[1][seat]) for seat in seats}
    least = {seat: min(counts[0][seat], counts[1][seat]) for seat in seats}
    padded = _pad(first, counts[0], most), _pad(second, counts[1], most)
    trimmed = _trim(first, least), _trim(second, least)
    assert Counter(padded[0]) == Counter(padded[1]) and Counter(trimmed[0]) == Counter(trimmed[1])
    return (padded, trimmed) if len(trimmed[0]) >= 2 else (padded,)


def _swap_path(start: Order, target: Order) -> tuple[int, ...]:
    assert Counter(start) == Counter(target), "orders must hold the same turns for each seat"
    assert len(start) <= _MAX_WITNESS_ORDER, "order too long"
    rest = list(start)
    distances = []
    for seat in target:
        distance = rest.index(seat)
        distances.append(distance)
        del rest[distance]
    assert not rest and len(distances) == len(target)
    return tuple(distances)


def _order_at(start: Order, target: Order, distances: tuple[int, ...], count: int) -> Order:
    assert 0 <= count <= sum(distances), "swap count outside the path"
    rest, placed, left = list(start), 0, count
    for distance in distances:
        if left < distance:
            break
        del rest[distance]
        left -= distance
        placed += 1
    if left:
        rest.insert(distances[placed] - left, rest.pop(distances[placed]))
    order = (*target[:placed], *rest)
    assert len(order) == len(start)
    return order


def _boundary(passes_at: Callable[[int], bool], total: int) -> int:
    assert total >= 1, "path must hold at least 1 swap"
    low, high = 0, total
    for _ in range(total.bit_length() + 1):
        if high - low <= 1:
            break
        middle = (low + high) // 2
        if passes_at(middle):
            low = middle
        else:
            high = middle
    assert low >= 0 and high == low + 1 and high <= total
    return low


def _witness(first: Order, second: Order, pass_reward: float, fail_reward: float) -> SwapWitness:
    assert len(first) == len(second), "orders must have the same length"
    differ = [index for index in range(len(first)) if first[index] != second[index]]
    assert differ and differ[0] + 1 < len(first), "orders do not differ"
    index = differ[0]
    return SwapWitness(index, first[index], first[index + 1], first, second, pass_reward,
                       fail_reward)


def _narrow(reward_of: Callable[[Order], float], start: Order, target: Order,
            threshold: float) -> SwapWitness | None:
    ends = reward_of(start), reward_of(target)
    if not _passes(ends[0], threshold) or _passes(ends[1], threshold):
        return None
    distances = _swap_path(start, target)
    total = sum(distances)
    if total == 0:
        return None
    seen = {0: ends[0], total: ends[1]}

    def passes_at(count: int) -> bool:
        seen[count] = reward_of(_order_at(start, target, distances, count))
        return _passes(seen[count], threshold)

    low = _boundary(passes_at, total)
    first = _order_at(start, target, distances, low)
    second = _order_at(start, target, distances, low + 1)
    replay = reward_of(first), reward_of(second)
    stable = seen.get(low, replay[0]) == replay[0] and seen.get(low + 1, replay[1]) == replay[1]
    if not stable or not _passes(replay[0], threshold) or _passes(replay[1], threshold):
        return None
    return _witness(first, second, replay[0], replay[1])


def find_swap_witness(
    adapter: Any,
    instance: dict,
    lineup: dict[str, str],
    pass_order: Sequence[str],
    fail_order: Sequence[str],
    *,
    measure: str = "reward",
    pass_threshold: float = 1.0,
    max_steps: int = api.MAX_STEPS,
    zoo: dict[str, api.Policy] | None = None,
) -> SwapWitness | None:
    seats = set(_seats(lineup))
    orders = tuple(pass_order), tuple(fail_order)
    assert isinstance(measure, str) and measure, "measure must be a name"
    assert _finite(pass_threshold), "pass_threshold must be a finite number"
    assert _count(max_steps, 1, api.MAX_STEPS), "max_steps out of range"
    assert all(order and _order_ok(order, api.MAX_STEPS) and set(order) <= seats
               for order in orders), "each order must name 1 or more turns of lineup seats"

    def reward_of(order: Order) -> float:
        result = episode.run(adapter, instance, lineup, Scripted(order), max_steps=max_steps,
                             zoo=zoo)
        return _measure(result, measure)

    for start, target in _align(*orders):
        witness = _narrow(reward_of, start, target, pass_threshold)
        if witness is not None:
            assert witness.pass_reward >= pass_threshold > witness.fail_reward
            return witness
    return None


def _order_text(order: Sequence[str]) -> str:
    return "order:" + ",".join(order)


def _script_length(seats: Order, horizon: int, max_steps: int) -> int:
    longest = max(len(seat) for seat in seats)
    length = min(max(horizon, len(seats)), max_steps, (_MAX_TEXT - 6) // (longest + 1))
    assert length >= 1
    return length


def _starve_order(seats: Order, starved: str, steps: dict[str, int], length: int) -> list[str]:
    others = [seat for seat in seats if seat != starved]
    assert others and length >= 1, "starvation needs 2 or more seats"
    left = {seat: max(steps.get(seat, 0), 1) for seat in others}
    front: list[str] = []
    for _ in range(length):
        ready = [seat for seat in others if left[seat] > 0]
        if not ready or len(front) >= length:
            break
        front.extend(ready)
        for seat in ready:
            left[seat] -= 1
    order = [*front, *[starved] * max(steps.get(starved, 0), 1)][:length]
    assert starved not in order[:len(front)]
    return order


def _plan(seats: Order, baseline: ScheduleProbe, config: InterleaveConfig) -> list[tuple[str, str]]:
    length = _script_length(seats, len(baseline.order), config.max_steps)
    reverse = seats[::-1]
    plan = [("reverse_round", _order_text([reverse[i % len(seats)] for i in range(length)]))]
    plan += [(f"burst:{size}", f"bursty:{(config.seed + index) & _MAX_SEED}:{size}")
             for index, size in enumerate(config.burst_sizes)]
    if len(seats) > 1 and config.min_seat_share > 0.0:
        plan += [(f"starve:{seat}",
                  _order_text(_starve_order(seats, seat, baseline.steps, length)))
                 for seat in seats]
    rng = Random(config.seed)
    plan += [(f"random:{index}", f"seed:{rng.getrandbits(64)}")
             for index in range(config.random_probes)]
    assert len(plan) < _MAX_PROBES
    return plan


def _contention_share(probe: ScheduleProbe, seat: str) -> float:
    order = probe.order
    if probe.steps.get(seat, 0) == 0:
        return 0.0 if probe.ended == "step_limit" else 1.0
    last_own = max(index for index, name in enumerate(order) if name == seat)
    last_other = max((index for index, name in enumerate(order) if name != seat), default=-1)
    window = min(last_own, last_other) + 1
    if window == 0:
        return 1.0
    return order[:window].count(seat) / window


def _starvation(probes: Sequence[ScheduleProbe], seats: Order,
                config: InterleaveConfig) -> list[HazardFinding]:
    threshold = config.pass_threshold
    if len(seats) < 2 or not _passes(probes[0].reward, threshold):
        return []
    failing = [probe for probe in probes if not _passes(probe.reward, threshold)]
    found = []
    for seat in seats:
        direct = [(probe, "high") for probe in failing if probe.label == f"starve:{seat}"]
        starved = [(probe, "medium") for probe in failing
                   if _contention_share(probe, seat) < config.min_seat_share]
        for probe, severity in [*direct, *starved][:1]:
            share = _contention_share(probe, seat)
            detail = (f"seat {seat} has a share of {share:.3f} of the turns under contention; "
                      f"reward {probe.reward!r} is below {threshold!r}")
            found.append(HazardFinding("starvation_hazard", severity, (seat,), detail,
                                       probe.label))
    return found


def _longest_runs(order: Order) -> dict[str, int]:
    longest: dict[str, int] = {}
    run, last = 0, None
    for seat in order:
        run = run + 1 if seat == last else 1
        last = seat
        longest[seat] = max(longest.get(seat, 0), run)
    return longest


def _burst_amplification(probes: Sequence[ScheduleProbe], threshold: float) -> list[HazardFinding]:
    if not _passes(probes[0].reward, threshold):
        return []
    found = []
    for probe in probes:
        if not probe.label.startswith("burst:") or _passes(probe.reward, threshold):
            continue
        runs = _longest_runs(probe.order)
        longest = max(runs.values(), default=0)
        seats = tuple(sorted(seat for seat, run in runs.items() if run == longest))
        detail = (f"{probe.label} has a longest run of {longest} turns; "
                  f"reward {probe.reward!r} is below {threshold!r}")
        found.append(HazardFinding("burst_amplification", "high",
                                   seats or tuple(sorted(probe.steps)), detail, probe.label))
    return found


def _flaky(probes: Sequence[ScheduleProbe], threshold: float) -> list[HazardFinding]:
    baseline = probes[0]
    lucky = [probe for probe in probes[1:] if _passes(probe.reward, threshold)]
    if _passes(baseline.reward, threshold) or not lucky:
        return []
    detail = (f"{BASELINE} reward {baseline.reward!r} is below {threshold!r}; "
              f"{len(lucky)} of {len(probes) - 1} other schedules pass")
    return [HazardFinding("flaky_pass_under_schedule", "medium", tuple(sorted(baseline.steps)),
                          detail, lucky[0].label)]


def _witness_search(
    adapter: Any,
    instance: dict,
    lineup: dict[str, str],
    probes: Sequence[ScheduleProbe],
    config: InterleaveConfig,
    zoo: dict[str, api.Policy] | None,
) -> tuple[SwapWitness, ScheduleProbe] | None:
    threshold = config.pass_threshold
    usable = [probe for probe in probes if probe.order]
    passing = [probe for probe in usable if _passes(probe.reward, threshold)][:_MAX_PAIRS]
    failing = [probe for probe in usable if not _passes(probe.reward, threshold)][:_MAX_PAIRS]
    pairs = sorted((i + j, i, j) for i in range(len(passing)) for j in range(len(failing)))
    for _, i, j in pairs[:_MAX_PAIRS]:
        witness = find_swap_witness(
            adapter, instance, lineup, passing[i].order, failing[j].order,
            measure=config.measure, pass_threshold=threshold, max_steps=config.max_steps, zoo=zoo)
        if witness is not None:
            return witness, failing[j]
    return None


def _race(witness: SwapWitness, source: ScheduleProbe) -> HazardFinding:
    index = witness.swap_index
    detail = (f"{witness.seat_first} before {witness.seat_second} at turns {index} and "
              f"{index + 1} gives reward {witness.pass_reward!r}; the opposite order gives "
              f"{witness.fail_reward!r}")
    return HazardFinding("order_race_witness", "critical",
                         (witness.seat_first, witness.seat_second), detail, source.label)


def _verdict(probes: Sequence[ScheduleProbe], witness: SwapWitness | None,
             hazards: Sequence[HazardFinding], threshold: float) -> str:
    baseline = probes[0]
    crossing = len({_passes(probe.reward, threshold) for probe in probes}) == 2
    if witness is not None or crossing:
        return "race_broken"
    same = all((probe.reward, probe.ended) == (baseline.reward, baseline.ended)
               for probe in probes)
    return "order_invariant" if same and not hazards else "schedule_sensitive"


def _stats(probes: Sequence[ScheduleProbe], threshold: float) -> Stats:
    rewards = [probe.reward for probe in probes]
    passed = sum(_passes(reward, threshold) for reward in rewards)
    return rewards[0], min(rewards), max(rewards), max(rewards) - min(rewards), passed / len(rewards)


def _digest(verdict: str, stats: Stats, probes: Sequence[ScheduleProbe],
            witness: SwapWitness | None, hazards: Sequence[HazardFinding]) -> str:
    payload = {
        "schema": _SCHEMA, "verdict": verdict, "stats": list(stats),
        "probes": sorted((asdict(probe) for probe in probes), key=lambda row: row["label"]),
        "witness": None if witness is None else asdict(witness),
        "hazards": sorted((asdict(hazard) for hazard in hazards),
                          key=lambda row: (row["kind"], row["probe_label"], row["seats"])),
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(text.encode()).hexdigest()


def analyze_interleavings(
    adapter: Any,
    instance: dict,
    lineup: dict[str, str],
    *,
    config: InterleaveConfig = DEFAULT_CONFIG,
    zoo: dict[str, api.Policy] | None = None,
) -> InterleaveReport:
    assert isinstance(config, InterleaveConfig), "config must be an InterleaveConfig"
    assert isinstance(instance, dict) and instance, "instance must be a dict with content"
    seats = _seats(lineup)
    threshold = config.pass_threshold

    def run(label: str, text: str) -> ScheduleProbe:
        result = episode.run(adapter, instance, lineup, parse(text), max_steps=config.max_steps,
                             zoo=zoo)
        return ScheduleProbe(label, text, _measure(result, config.measure), result.ended,
                             dict(result.steps), result.order)

    probes = [run(BASELINE, "round")]
    probes += [run(label, text) for label, text in _plan(seats, probes[0], config)]
    found = _witness_search(adapter, instance, lineup, probes, config, zoo)
    witness = None if found is None else found[0]
    hazards = (
        *([] if found is None else [_race(*found)]),
        *_starvation(probes, seats, config),
        *_burst_amplification(probes, threshold),
        *_flaky(probes, threshold),
    )
    verdict = _verdict(probes, witness, hazards, threshold)
    stats = _stats(probes, threshold)
    report = InterleaveReport(verdict, *stats, tuple(probes), witness, hazards,
                              _digest(verdict, stats, probes, witness, hazards))
    assert len(report.probes) == len({probe.label for probe in report.probes})
    return report

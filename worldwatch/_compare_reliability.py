from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

_ASSERT_EPS = 1e-12
_MAX_POWER_OF_TWO_EXPONENT = 62


def _pass_at_k_for_task(n: int, c: int, k: int) -> float:
    assert 0 <= c <= n and 1 <= k <= n
    if n - c < k:
        return 1.0
    ordered_draws = math.perm(n, k)
    value = (ordered_draws - math.perm(n - c, k)) / ordered_draws
    assert 0.0 <= value <= 1.0
    return value


def _pass_pow_k_for_task(n: int, c: int, k: int) -> float:
    assert 0 <= c <= n and 1 <= k <= n
    if c < k:
        return 0.0
    if c == n:
        return 1.0
    value = math.perm(c, k) / math.perm(n, k)
    assert 0.0 <= value < 1.0
    return value


def _eligible_ks(limit: int) -> list[int]:
    assert 1 <= limit < (1 << _MAX_POWER_OF_TWO_EXPONENT)
    ks = {1, *range(5, limit + 1, 5)}
    for exponent in range(1, _MAX_POWER_OF_TWO_EXPONENT):
        if (1 << exponent) > limit:
            break
        ks.add(1 << exponent)
    ordered = sorted(ks)
    assert ordered[0] == 1 and ordered[-1] <= limit
    return ordered


def _measured_counts(groups: Mapping[Any, Sequence[bool]], max_trials: int) -> list[tuple[int, int]]:
    assert max_trials >= 1 and len(groups) <= max_trials
    counts: list[tuple[int, int]] = []
    for outcomes in groups.values():
        assert all(type(flag) is bool for flag in outcomes)
        if len(outcomes) > 0:
            counts.append((len(outcomes), sum(outcomes)))
    assert sum(n for n, _ in counts) <= max_trials
    return counts


def summarize_arm_reliability(groups: Mapping[Any, Sequence[bool]], max_trials: int) -> dict[str, Any]:
    counts = _measured_counts(groups, max_trials)
    pass_at: dict[str, float] = {}
    pass_pow: dict[str, float] = {}
    gap: dict[str, float] = {}
    min_measured = min((n for n, _ in counts), default=0)
    ks = _eligible_ks(min_measured) if counts else []
    for k in ks:
        raw_at = math.fsum(_pass_at_k_for_task(n, c, k) for n, c in counts) / len(counts)
        raw_pow = math.fsum(_pass_pow_k_for_task(n, c, k) for n, c in counts) / len(counts)
        assert 0.0 - _ASSERT_EPS <= raw_pow <= raw_at <= 1.0 + _ASSERT_EPS
        pass_at[str(k)] = round(raw_at, 6)
        pass_pow[str(k)] = round(raw_pow, 6)
        gap[str(k)] = round(raw_at - raw_pow, 6)
    assert len(pass_at) == len(pass_pow) == len(gap) == len(ks)
    assert not ks or ks[-1] <= min_measured <= max_trials
    return {
        "min_measured_per_key": min_measured,
        "pass_at_k": pass_at,
        "pass_pow_k": pass_pow,
        "consistency_gap": gap,
    }


def _shared_k_deltas(left: Any, right: Any) -> dict[str, float]:
    assert isinstance(left, Mapping) and isinstance(right, Mapping)
    shared = sorted((k for k in left if k in right), key=int)
    deltas: dict[str, float] = {}
    for k in shared:
        left_value, right_value = float(left[k]), float(right[k])
        assert math.isfinite(left_value) and math.isfinite(right_value)
        deltas[k] = round(left_value - right_value, 6) + 0.0
    return deltas


def compare_reliability_deltas(
    left_summary: Mapping[str, Any],
    right_summary: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, float]]:
    at_deltas = _shared_k_deltas(left_summary["pass_at_k"], right_summary["pass_at_k"])
    pow_deltas = _shared_k_deltas(left_summary["pass_pow_k"], right_summary["pass_pow_k"])
    assert at_deltas.keys() == pow_deltas.keys()
    return at_deltas, pow_deltas

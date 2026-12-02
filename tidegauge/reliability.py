from __future__ import annotations

import math
from itertools import pairwise

from tidegauge.model import Arm, Counting, Trial

MAX_K = 1_000
MAX_KS = 32
MIN_STABILITY_TRIALS = 2
STABILITY = ("always_pass", "flaky", "always_fail", "insufficient")
TRANSITIONS = ("stabilized", "improved", "still_flaky", "unchanged", "regressed", "insufficient")
_RANK = {"always_fail": 0, "flaky": 1, "always_pass": 2}
Counts = dict[str, tuple[int, int]]
Pair = tuple[float | None, float | None]


def _computable(n: int, c: int, k: int) -> bool:
    assert type(n) is int and type(c) is int and type(k) is int
    return 1 <= k <= n and 0 <= c <= n


def unbiased_pass_at_k(n: int, c: int, k: int) -> float | None:
    if not _computable(n, c, k):
        return None
    if n - c < k:
        return 1.0
    draws = math.comb(n, k)
    value = (draws - math.comb(n - c, k)) / draws
    assert 0.0 <= value <= 1.0
    return value


def unbiased_pass_pow_k(n: int, c: int, k: int) -> float | None:
    if not _computable(n, c, k):
        return None
    if c < k:
        return 0.0
    value = math.comb(c, k) / math.comb(n, k)
    assert 0.0 <= value <= 1.0
    return value


def parse_pass_ks(raw: str) -> tuple[int, ...]:
    assert isinstance(raw, str)
    parts = [part.strip() for part in raw.split(",")]
    if len(parts) > MAX_KS:
        raise ValueError(f"--pass-k takes at most {MAX_KS} values")
    digits = len(str(MAX_K))
    ks: set[int] = set()
    for part in parts:
        number = part.isascii() and part.isdigit() and len(part) <= digits
        if not number or not 1 <= int(part) <= MAX_K:
            raise ValueError(
                f"--pass-k needs whole numbers from 1 to {MAX_K} with commas between them, as in 1,2,3. "
                f"It got {raw!r}"
            )
        ks.add(int(part))
    result = tuple(sorted(ks))
    _require_ks(result)
    return result


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def require_threshold(threshold: float) -> float:
    if not _finite_number(threshold):
        raise ValueError(f"--pass-threshold needs a finite number. It got {threshold!r}")
    return float(threshold)


def _require_ks(ks: tuple[int, ...]) -> None:
    assert isinstance(ks, tuple) and 1 <= len(ks) <= MAX_KS
    assert all(type(k) is int and 1 <= k <= MAX_K for k in ks)
    assert all(low < high for low, high in pairwise(ks))


def roster_key(seats: tuple[str, ...]) -> tuple[str, ...]:
    assert all(isinstance(seat, str) for seat in seats)
    return tuple(sorted(seats))


def _task_counts(arm: Arm, counting: Counting, threshold: float) -> tuple[Counts, int]:
    counts: Counts = {}
    rejected = 0
    for task, values in arm.outcomes("reward", counting).items():
        usable = [value for value in values if _finite_number(value)]
        rejected += len(values) - len(usable)
        n = len(values) if counting is Counting.ALL else len(usable)
        c = sum(1 for value in usable if value >= threshold)
        assert 0 <= c <= n
        if n:
            counts[task] = (n, c)
    return counts, rejected


def _macro(pairs: list[tuple[int, int]], k: int) -> Pair:
    at = [v for n, c in pairs if (v := unbiased_pass_at_k(n, c, k)) is not None]
    power = [v for n, c in pairs if (v := unbiased_pass_pow_k(n, c, k)) is not None]
    assert len(at) == len(power) == len(pairs)
    if not pairs:
        return None, None
    mean_at, mean_power = math.fsum(at) / len(at), math.fsum(power) / len(power)
    assert 0.0 <= mean_power <= mean_at <= 1.0
    return mean_at, mean_power


def _stability(n: int, c: int) -> str:
    assert 0 <= c <= n and n >= 1
    if n < MIN_STABILITY_TRIALS:
        return "insufficient"
    if c == n:
        return "always_pass"
    return "always_fail" if c == 0 else "flaky"


def _summary(arm: Arm, ks: tuple[int, ...], counting: Counting, threshold: float) -> dict:
    counts, rejected = _task_counts(arm, counting, threshold)
    pairs = list(counts.values())
    stability = dict.fromkeys(STABILITY, 0)
    for n, c in pairs:
        stability[_stability(n, c)] += 1
    eligible: dict[str, int] = {}
    pass_at: dict[str, float | None] = {}
    pass_pow: dict[str, float | None] = {}
    for k in ks:
        rows = [pair for pair in pairs if pair[0] >= k]
        eligible[str(k)] = len(rows)
        pass_at[str(k)], pass_pow[str(k)] = _macro(rows, k)
    assert sum(stability.values()) == len(pairs)
    return {
        "total_tasks": len(pairs),
        "trials": sum(n for n, _ in pairs),
        "rejected_values": rejected,
        "eligible_tasks": eligible,
        "pass_at_k": pass_at,
        "pass_pow_k": pass_pow,
        "stability": stability,
    }


def arm_reliability(arm: Arm, ks: tuple[int, ...], counting: Counting, threshold: float = 1.0) -> dict:
    _require_ks(ks)
    threshold = require_threshold(threshold)
    rosters: dict[tuple[str, ...], list[Trial]] = {}
    for trial in arm.trials:
        if trial.seats:
            rosters.setdefault(roster_key(trial.seats), []).append(trial)
    by_roster: list[dict] = [
        {"roster": list(key), **_summary(Arm(arm.name, tuple(rosters[key])), ks, counting, threshold)}
        for key in sorted(rosters)
    ]
    report: dict = {"name": arm.name, "threshold": threshold, **_summary(arm, ks, counting, threshold)}
    assert sum(row["trials"] for row in by_roster) <= report["trials"]
    report["by_roster"] = by_roster
    return report


def _paired(base: float | None, candidate: float | None) -> dict:
    if base is None or candidate is None:
        assert base is None and candidate is None
        return {"base": None, "candidate": None, "delta": None}
    return {"base": base, "candidate": candidate, "delta": candidate - base + 0.0}


def _transition(before: str, after: str) -> str:
    assert before in STABILITY and after in STABILITY
    if "insufficient" in (before, after):
        return "insufficient"
    if before == after:
        return "still_flaky" if before == "flaky" else "unchanged"
    if _RANK[after] < _RANK[before]:
        return "regressed"
    return "stabilized" if before == "flaky" else "improved"


def compare_reliability(
    base: Arm, candidate: Arm, ks: tuple[int, ...], counting: Counting, threshold: float = 1.0
) -> dict:
    _require_ks(ks)
    threshold = require_threshold(threshold)
    a, rejected_a = _task_counts(base, counting, threshold)
    b, rejected_b = _task_counts(candidate, counting, threshold)
    shared = sorted(set(a) & set(b))
    eligible: dict[str, int] = {}
    pass_at: dict[str, dict] = {}
    pass_pow: dict[str, dict] = {}
    for k in ks:
        tasks = [task for task in shared if a[task][0] >= k and b[task][0] >= k]
        base_at, base_pow = _macro([a[task] for task in tasks], k)
        candidate_at, candidate_pow = _macro([b[task] for task in tasks], k)
        eligible[str(k)] = len(tasks)
        pass_at[str(k)] = _paired(base_at, candidate_at)
        pass_pow[str(k)] = _paired(base_pow, candidate_pow)
    transitions = dict.fromkeys(TRANSITIONS, 0)
    for task in shared:
        transitions[_transition(_stability(*a[task]), _stability(*b[task]))] += 1
    assert sum(transitions.values()) == len(shared)
    return {
        "threshold": threshold,
        "shared_tasks": len(shared),
        "rejected_values": {"base": rejected_a, "candidate": rejected_b},
        "eligible_tasks": eligible,
        "pass_at_k": pass_at,
        "pass_pow_k": pass_pow,
        "transitions": transitions,
    }

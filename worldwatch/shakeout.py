from __future__ import annotations

import itertools
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from worldwatch._audit_discover import discover_arm_specs
from worldwatch._compare_arms import _extract_pairing_key
from worldwatch._render_github import _finish, _fmt_num, _fmt_pct, _md_table
from worldwatch._trial import TrialBundle, load_trial_bundle
from worldwatch.model import (
    DEFAULT_STALL_SECONDS,
    MAX_SEATS,
    MAX_TRIALS,
    InputError,
    as_list,
    as_map,
    finite_float,
    sanitize_surrogates,
)
from worldwatch.render import num, pct, table
from worldwatch.validity import (
    _load_validity_logs,
    _world_seat_counts,
    classify_trial_validity,
    fisher_exact_two_sided,
)

MAX_RATE_GAP = 0.20
MIN_COUNT_GAP = 2
CHECK_NAMES = ("reward_drift", "attrition_parity", "seat_liveness", "verifier_faults", "telemetry")

_MAX_SEED = 2**64 - 1
_MAX_METRIC_ABS = 1e9
_EXACT_PERM_LIMIT = 20_000
_MC_PERMS = 10_000
_MAX_TRIAL_NAMES = 200
_MAX_SEAT_REASONS = 16
_GAP_TOL = 1e-12
_FAULT_KINDS = frozenset({"missing-seat", "lost-seat", "agent-stalled", "zero-activity"})
_VERIFIER_CRASHES = frozenset({"RewardFileNotFoundError", "RewardFileEmptyError", "VerifierOutputParseError"})


@dataclass(frozen=True, slots=True)
class _TrialFacts:
    trial: str
    path: str
    key: tuple[str, str, str]
    measured: bool
    reason: str
    reward: float | None
    world_events: int
    agent_steps: int
    seat_names: frozenset[str]
    seat_slots: int
    active_slots: int
    active: frozenset[str]
    traced: frozenset[str]
    faulted: frozenset[str]
    timeout: bool
    verifier_fault: str | None


@dataclass(frozen=True, slots=True)
class _Arm:
    label: str
    path: Path
    facts: tuple[_TrialFacts, ...]


def _verifier_fault(bundle: TrialBundle) -> str | None:
    if bundle.result_state == "missing":
        return None
    if bundle.result_state == "unreadable":
        return "unreadable-result"
    exception = bundle.exception or ""
    if "Verifier" in exception and "Timeout" in exception:
        return "verifier-timeout"
    if exception in _VERIFIER_CRASHES or "Verifier" in exception:
        return "verifier-crash"
    if bundle.not_started is not None:
        return None
    if bundle.reward is None:
        return "missing-reward"
    if not bundle.reward_valid:
        return "invalid-reward"
    return None


def _load_facts(trial_dir: Path, ecosystem: str, stall_seconds: float) -> _TrialFacts:
    bundle = load_trial_bundle(trial_dir, ecosystem)
    logs = _load_validity_logs(trial_dir, ecosystem, bundle)
    row = classify_trial_validity(trial_dir, ecosystem, stall_seconds, bundle=bundle, logs=logs)
    key = _extract_pairing_key(trial_dir, bundle)
    events = logs[0]
    measured, reason, reward = bool(row["measured"]), str(row["reason"]), bundle.reward
    if reward is not None and (not math.isfinite(reward) or abs(reward) > _MAX_METRIC_ABS):
        reward, measured, reason = None, False, "invalid_reward_magnitude"
    assert not measured or reward is not None
    world_counts = _world_seat_counts(events, bundle)
    traced = frozenset(
        seat.seat for seat in bundle.seats
        if seat.atif is not None and seat.atif.problem is None and seat.atif.agent_steps > 0
    )
    active_flags = [seat.seat in traced or world_counts[seat.seat] > 0 for seat in bundle.seats]
    faulted = frozenset(
        str(issue.get("seat")) for issue in as_list(row.get("seat_issues"))
        if isinstance(issue, Mapping) and issue.get("kind") in _FAULT_KINDS
    )
    timeout = "Timeout" in (bundle.exception or "") or any("Timeout" in (seat.exception or "") for seat in bundle.seats)
    return _TrialFacts(
        trial=bundle.trial_name, path=str(trial_dir), key=key, measured=measured, reason=reason,
        reward=float(reward) if measured and reward is not None else None,
        world_events=len(events),
        agent_steps=sum(
            seat.atif.agent_steps for seat in bundle.seats if seat.atif is not None and seat.atif.problem is None
        ),
        seat_names=frozenset(seat.seat for seat in bundle.seats),
        seat_slots=len(bundle.seats),
        active_slots=sum(1 for flag in active_flags if flag),
        active=frozenset(seat.seat for seat, flag in zip(bundle.seats, active_flags, strict=True) if flag),
        traced=traced, faulted=faulted, timeout=timeout, verifier_fault=_verifier_fault(bundle),
    )


def _sort_key(fact: _TrialFacts) -> tuple[tuple[str, str, str], str, str]:
    return fact.key, fact.trial, fact.path


def _split_facts(facts: Sequence[_TrialFacts], seed: int) -> tuple[list[_TrialFacts], list[_TrialFacts]]:
    assert 0 <= seed <= _MAX_SEED and 4 <= len(facts) <= MAX_TRIALS
    ordered = sorted(facts, key=_sort_key)
    rng = Random(f"shakeout-split:{seed}")
    arm_a: list[_TrialFacts] = []
    arm_b: list[_TrialFacts] = []
    for idx in range(0, len(ordered) - 1, 2):
        first, second = ordered[idx], ordered[idx + 1]
        if rng.getrandbits(1) == 0:
            arm_a.append(first)
            arm_b.append(second)
        else:
            arm_a.append(second)
            arm_b.append(first)
    if len(ordered) % 2 == 1:
        (arm_a if rng.getrandbits(1) == 0 else arm_b).append(ordered[-1])
    assert len(arm_a) + len(arm_b) == len(ordered) and abs(len(arm_a) - len(arm_b)) <= 1
    return arm_a, arm_b


def _validate_inputs(
    targets: Sequence[str], split: bool, alpha: float, stall_seconds: float, max_reward_gap: float, seed: int,
) -> tuple[list[str], float, float, float]:
    if isinstance(targets, (str, bytes)) or not isinstance(targets, Sequence) or not targets:
        raise InputError("targets must be a non-empty sequence of directory paths")
    if not isinstance(split, bool):
        raise InputError("split must be a bool")
    expected = 1 if split else 2
    if len(targets) != expected:
        mode = "--split needs exactly one target" if split else "shakeout needs exactly two targets without --split"
        raise InputError(f"{mode}, got {len(targets)}")
    if any(not isinstance(target, str) or not target for target in targets):
        raise InputError("every target must be a non-empty string")
    alpha_f, stall_f, gap_f = finite_float(alpha), finite_float(stall_seconds), finite_float(max_reward_gap)
    if alpha_f is None or not (0.0 < alpha_f < 1.0):
        raise InputError("--alpha must be in (0.0, 1.0)")
    if stall_f is None or stall_f <= 0.0:
        raise InputError("--stall-seconds must be positive")
    if gap_f is None or gap_f < 0.0:
        raise InputError("--max-reward-gap must be non-negative")
    if isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed <= _MAX_SEED):
        raise InputError("--seed must be in [0, 2**64 - 1]")
    return list(targets), alpha_f, stall_f, gap_f


def _load_arms(targets: list[str], split: bool, stall_seconds: float, seed: int) -> tuple[_Arm, _Arm]:
    specs = discover_arm_specs(targets, split=False)
    assert len(specs) == len(targets)
    if split:
        spec = specs[0]
        if len(spec.trials) < 4:
            raise InputError(f"--split needs at least 4 trials in {spec.path}, found {len(spec.trials)}")
        facts = [_load_facts(trial_dir, ecosystem, stall_seconds) for trial_dir, ecosystem in spec.trials]
        arm_a, arm_b = _split_facts(facts, seed)
        return _Arm("arm_a", spec.path, tuple(arm_a)), _Arm("arm_b", spec.path, tuple(arm_b))
    first, second = specs
    if first.path == second.path:
        raise InputError(f"both arms resolve to the same directory: {first.path}")
    shared = {path for path, _ in first.trials} & {path for path, _ in second.trials}
    if shared:
        raise InputError(f"trial directory appears in both arms: {sorted(shared)[0]}")
    arms: list[_Arm] = []
    for spec in specs:
        if len(spec.trials) < 2:
            raise InputError(f"arm {spec.label!r} needs at least 2 trials, found {len(spec.trials)}")
        facts = sorted((_load_facts(trial_dir, eco, stall_seconds) for trial_dir, eco in spec.trials), key=_sort_key)
        arms.append(_Arm(spec.label, spec.path, tuple(facts)))
    arms.sort(key=lambda arm: (arm.label, str(arm.path)))
    assert arms[0].label != arms[1].label
    return arms[0], arms[1]


def _rate_parity(count_a: int, total_a: int, count_b: int, total_b: int, alpha_used: float) -> dict[str, Any]:
    assert 0 <= count_a <= total_a and 0 <= count_b <= total_b
    assert 0.0 < alpha_used < 1.0
    rate_a = count_a / total_a if total_a else 0.0
    rate_b = count_b / total_b if total_b else 0.0
    fisher_p = round(fisher_exact_two_sided(count_a, total_a - count_a, count_b, total_b - count_b), 8)
    significant = fisher_p <= alpha_used
    gap_exceeded = abs(rate_a - rate_b) > MAX_RATE_GAP + _GAP_TOL and abs(count_a - count_b) >= MIN_COUNT_GAP
    return {
        "count_a": count_a, "total_a": total_a, "count_b": count_b, "total_b": total_b,
        "rate_a": round(rate_a, 6), "rate_b": round(rate_b, 6), "rate_gap": round(abs(rate_a - rate_b), 6),
        "fisher_p": fisher_p, "significant": significant, "gap_exceeded": gap_exceeded,
        "drift": significant or gap_exceeded,
    }


def _trial_parity(arm_a: _Arm, arm_b: _Arm, alpha_used: float, attr: str) -> dict[str, Any]:
    count_a = sum(1 for fact in arm_a.facts if getattr(fact, attr))
    count_b = sum(1 for fact in arm_b.facts if getattr(fact, attr))
    return _rate_parity(count_a, len(arm_a.facts), count_b, len(arm_b.facts), alpha_used)


def _check_record(name: str, reasons: list[str], fields: dict[str, Any]) -> dict[str, Any]:
    assert name in CHECK_NAMES
    return {"check": name, "status": "fail" if reasons else "pass", "reasons": reasons, **fields}


def _permutation_test(rewards_a: list[float], rewards_b: list[float], seed: int) -> tuple[float, bool, int]:
    assert rewards_a and rewards_b and len(rewards_a) + len(rewards_b) <= 2 * MAX_TRIALS
    pool = sorted(rewards_a + rewards_b)
    n, k = len(pool), min(len(rewards_a), len(rewards_b))
    total = math.fsum(pool)
    center = k * total / n
    tol = 1e-12 * max(1.0, math.fsum(abs(value) for value in pool))
    if len(rewards_a) == len(rewards_b):
        observed = abs(math.fsum(rewards_a) - math.fsum(rewards_b)) / 2.0
    else:
        observed = abs(math.fsum(rewards_a if len(rewards_a) == k else rewards_b) - center)
    if pool[0] == pool[-1] or observed <= tol:
        return 1.0, True, 0
    count = math.comb(n, k)
    if count <= _EXACT_PERM_LIMIT:
        hits = sum(1 for subset in itertools.combinations(pool, k) if abs(math.fsum(subset) - center) >= observed - tol)
        p = hits / count
        assert 0.0 < p <= 1.0
        return p, True, count
    rng = Random(f"shakeout-perm:{seed}")
    hits = 0
    for _ in range(_MC_PERMS):
        if abs(math.fsum(rng.sample(pool, k)) - center) >= observed - tol:
            hits += 1
    p = (hits + 1) / (_MC_PERMS + 1)
    assert 0.0 < p <= 1.0
    return p, False, _MC_PERMS


def _check_reward_drift(arm_a: _Arm, arm_b: _Arm, alpha: float, max_reward_gap: float, seed: int) -> dict[str, Any]:
    rewards_a = [fact.reward for fact in arm_a.facts if fact.measured and fact.reward is not None]
    rewards_b = [fact.reward for fact in arm_b.facts if fact.measured and fact.reward is not None]
    raw_a = math.fsum(rewards_a) / len(rewards_a) if rewards_a else None
    raw_b = math.fsum(rewards_b) / len(rewards_b) if rewards_b else None
    reasons: list[str] = []
    mean_gap: float | None = None
    perm_p: float | None = None
    exact, perms, gap_exceeded, significant = False, 0, False, False
    if raw_a is None or raw_b is None:
        reasons.append("no-measured-rewards")
    else:
        mean_gap = round(abs(raw_a - raw_b), 6)
        gap_exceeded = mean_gap > max_reward_gap + _GAP_TOL
        raw_p, exact, perms = _permutation_test(rewards_a, rewards_b, seed)
        perm_p = round(raw_p, 8)
        significant = perm_p <= alpha
    if gap_exceeded:
        reasons.append("mean-gap-exceeded")
    if significant:
        reasons.append("permutation-significant")
    return _check_record("reward_drift", reasons, {
        "n_a": len(rewards_a), "n_b": len(rewards_b),
        "mean_a": round(raw_a, 6) if raw_a is not None else None,
        "mean_b": round(raw_b, 6) if raw_b is not None else None,
        "mean_gap": mean_gap, "max_reward_gap": max_reward_gap, "gap_exceeded": gap_exceeded,
        "permutation_p": perm_p, "permutation_exact": exact, "permutations": perms, "significant": significant,
    })


def _check_attrition(arm_a: _Arm, arm_b: _Arm, alpha: float) -> dict[str, Any]:
    count_a = sum(1 for fact in arm_a.facts if not fact.measured)
    count_b = sum(1 for fact in arm_b.facts if not fact.measured)
    parity = _rate_parity(count_a, len(arm_a.facts), count_b, len(arm_b.facts), alpha)
    reasons = (["fisher-significant"] if parity["significant"] else []) + (
        ["rate-gap-exceeded"] if parity["gap_exceeded"] else []
    )
    return _check_record("attrition_parity", reasons, {"unmeasured": parity})


def _seat_rows(arm_a: _Arm, arm_b: _Arm, alpha: float) -> tuple[list[dict[str, Any]], float]:
    names = sorted({name for fact in (*arm_a.facts, *arm_b.facts) for name in fact.seat_names})
    if len(names) > MAX_SEATS:
        raise InputError(f"shakeout supports at most {MAX_SEATS} seat names, found {len(names)}")
    seat_alpha = alpha / max(1, len(names))
    counts: list[dict[str, Counter[str]]] = []
    for arm in (arm_a, arm_b):
        tallies: dict[str, Counter[str]] = {"active": Counter(), "traced": Counter(), "faulted": Counter()}
        for fact in arm.facts:
            tallies["active"].update(fact.active)
            tallies["traced"].update(fact.traced)
            tallies["faulted"].update(fact.faulted & fact.seat_names)
        counts.append(tallies)
    total_a, total_b = len(arm_a.facts), len(arm_b.facts)
    rows: list[dict[str, Any]] = []
    for name in names:
        row: dict[str, Any] = {"seat": name}
        for kind in ("active", "traced", "faulted"):
            row[kind] = _rate_parity(counts[0][kind][name], total_a, counts[1][kind][name], total_b, seat_alpha)
        row["drift"] = bool(row["active"]["drift"] or row["traced"]["drift"] or row["faulted"]["drift"])
        rows.append(row)
    return rows, seat_alpha


def _check_seat_liveness(arm_a: _Arm, arm_b: _Arm, alpha: float) -> dict[str, Any]:
    slots_a = sum(fact.seat_slots for fact in arm_a.facts)
    slots_b = sum(fact.seat_slots for fact in arm_b.facts)
    idle_a = slots_a - sum(fact.active_slots for fact in arm_a.facts)
    idle_b = slots_b - sum(fact.active_slots for fact in arm_b.facts)
    inactive = _rate_parity(idle_a, slots_a, idle_b, slots_b, alpha)
    faulted = _trial_parity(arm_a, arm_b, alpha, "faulted")
    rows, seat_alpha = _seat_rows(arm_a, arm_b, alpha)
    reasons = (["inactive-slots-drift"] if inactive["drift"] else []) + (
        ["faulted-trials-drift"] if faulted["drift"] else []
    )
    reasons.extend(f"seat-drift:{row['seat']}" for row in [row for row in rows if row["drift"]][:_MAX_SEAT_REASONS])
    return _check_record("seat_liveness", reasons, {
        "inactive_slots": inactive, "faulted_trials": faulted, "seat_alpha": seat_alpha, "seats": rows,
    })


def _check_verifier_faults(arm_a: _Arm, arm_b: _Arm, alpha: float) -> dict[str, Any]:
    faults = _trial_parity(arm_a, arm_b, alpha, "verifier_fault")
    timeouts = _trial_parity(arm_a, arm_b, alpha, "timeout")
    kinds_a = Counter(fact.verifier_fault for fact in arm_a.facts if fact.verifier_fault is not None)
    kinds_b = Counter(fact.verifier_fault for fact in arm_b.facts if fact.verifier_fault is not None)
    reasons = (["verifier-fault-drift"] if faults["drift"] else []) + (["timeout-drift"] if timeouts["drift"] else [])
    return _check_record("verifier_faults", reasons, {
        "faults": faults, "timeouts": timeouts,
        "by_kind_a": dict(sorted(kinds_a.items())), "by_kind_b": dict(sorted(kinds_b.items())),
    })


def _is_zero_telemetry(fact: _TrialFacts) -> bool:
    return fact.world_events == 0 and fact.agent_steps == 0


def _check_telemetry(arm_a: _Arm, arm_b: _Arm, alpha: float) -> dict[str, Any]:
    events = [sum(fact.world_events for fact in arm.facts) for arm in (arm_a, arm_b)]
    steps = [sum(fact.agent_steps for fact in arm.facts) for arm in (arm_a, arm_b)]
    empty = [arm.label for arm, ev, st in zip((arm_a, arm_b), events, steps, strict=True) if ev + st == 0]
    zero_a = sum(1 for fact in arm_a.facts if _is_zero_telemetry(fact))
    zero_b = sum(1 for fact in arm_b.facts if _is_zero_telemetry(fact))
    zero = _rate_parity(zero_a, len(arm_a.facts), zero_b, len(arm_b.facts), alpha)
    reasons = [f"empty-telemetry:{label}" for label in empty]
    if zero["drift"]:
        reasons.append("zero-telemetry-trials-drift")
    return _check_record("telemetry", reasons, {
        "world_events_a": events[0], "world_events_b": events[1],
        "agent_steps_a": steps[0], "agent_steps_b": steps[1],
        "empty_arms": empty, "zero_trials": zero,
    })


def _arm_summary(arm: _Arm) -> dict[str, Any]:
    facts = arm.facts
    total = len(facts)
    assert 2 <= total <= MAX_TRIALS
    rewards = [fact.reward for fact in facts if fact.measured and fact.reward is not None]
    unmeasured = total - len(rewards)
    by_reason = Counter(fact.reason for fact in facts if not fact.measured)
    return {
        "arm": arm.label,
        "path": str(arm.path),
        "total_trials": total,
        "measured": len(rewards),
        "unmeasured": unmeasured,
        "unmeasured_rate": round(unmeasured / total, 6),
        "mean_reward": round(math.fsum(rewards) / len(rewards), 6) if rewards else None,
        "attrition_by_reason": dict(sorted(by_reason.items())),
        "seat_slots": sum(fact.seat_slots for fact in facts),
        "active_slots": sum(fact.active_slots for fact in facts),
        "faulted_trials": sum(1 for fact in facts if fact.faulted),
        "verifier_faults": sum(1 for fact in facts if fact.verifier_fault is not None),
        "timeouts": sum(1 for fact in facts if fact.timeout),
        "world_events": sum(fact.world_events for fact in facts),
        "agent_steps": sum(fact.agent_steps for fact in facts),
        "zero_telemetry_trials": sum(1 for fact in facts if _is_zero_telemetry(fact)),
        "trial_names": sorted(fact.trial for fact in facts)[:_MAX_TRIAL_NAMES],
    }


def run_shakeout(
    targets: Sequence[str],
    *,
    split: bool = False,
    alpha: float = 0.05,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    max_reward_gap: float = 0.10,
    seed: int = 0,
) -> tuple[dict[str, Any], int]:
    target_list, alpha_f, stall_f, gap_f = _validate_inputs(targets, split, alpha, stall_seconds, max_reward_gap, seed)
    arm_a, arm_b = _load_arms(target_list, split, stall_f, seed)
    checks = [
        _check_reward_drift(arm_a, arm_b, alpha_f, gap_f, seed),
        _check_attrition(arm_a, arm_b, alpha_f),
        _check_seat_liveness(arm_a, arm_b, alpha_f),
        _check_verifier_faults(arm_a, arm_b, alpha_f),
        _check_telemetry(arm_a, arm_b, alpha_f),
    ]
    assert tuple(check["check"] for check in checks) == CHECK_NAMES
    failed = [str(check["check"]) for check in checks if check["status"] == "fail"]
    report: dict[str, Any] = {"command": "shakeout", "mode": "split" if split else "arms"}
    if split:
        report["source"] = str(arm_a.path)
    report.update({
        "alpha": alpha_f, "stall_seconds": stall_f, "max_reward_gap": gap_f,
        "max_rate_gap": MAX_RATE_GAP, "min_count_gap": MIN_COUNT_GAP, "seed": seed,
        "passed": not failed, "failed_checks": failed,
        "arms": [_arm_summary(arm_a), _arm_summary(arm_b)],
        "checks": checks,
    })
    return report, 0 if not failed else 1


def _parity_text(parity: Any) -> str:
    item = as_map(parity)
    return (
        f"{item.get('count_a', 0)}/{item.get('total_a', 0)} vs {item.get('count_b', 0)}/{item.get('total_b', 0)}"
        f" (p={num(finite_float(item.get('fisher_p')), 4)})"
    )


def _check_summary(check: Mapping[str, Any]) -> str:
    name = check.get("check")
    if name == "reward_drift":
        return (
            f"mean {num(finite_float(check.get('mean_a')))} vs {num(finite_float(check.get('mean_b')))},"
            f" gap {num(finite_float(check.get('mean_gap')))}, perm p={num(finite_float(check.get('permutation_p')), 6)}"
        )
    if name == "attrition_parity":
        return f"unmeasured {_parity_text(check.get('unmeasured'))}"
    if name == "seat_liveness":
        return (
            f"inactive slots {_parity_text(check.get('inactive_slots'))},"
            f" faulted trials {_parity_text(check.get('faulted_trials'))}"
        )
    if name == "verifier_faults":
        return f"faults {_parity_text(check.get('faults'))}, timeouts {_parity_text(check.get('timeouts'))}"
    if name == "telemetry":
        return (
            f"events {check.get('world_events_a', 0)} vs {check.get('world_events_b', 0)},"
            f" steps {check.get('agent_steps_a', 0)} vs {check.get('agent_steps_b', 0)},"
            f" zero trials {_parity_text(check.get('zero_trials'))}"
        )
    return ""


def _checks(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [as_map(raw) for raw in as_list(report.get("checks"))[: len(CHECK_NAMES)]]


def _arms(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [as_map(raw) for raw in as_list(report.get("arms"))[:2]]


def _headline(report: Mapping[str, Any]) -> str:
    alpha = finite_float(report.get("alpha"))
    gap = finite_float(report.get("max_reward_gap"))
    stall = finite_float(report.get("stall_seconds"))
    return (
        f"mode={report.get('mode')}, alpha={alpha if alpha is None else format(alpha, 'g')},"
        f" max_reward_gap={gap if gap is None else format(gap, 'g')},"
        f" stall={stall if stall is None else format(stall, 'g')}s, seed={report.get('seed')}"
    )


def render_shakeout(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping)
    verdict = "PASS" if report.get("passed") else "FAIL"
    lines = [f"shakeout: {verdict} ({_headline(report)})"]
    if report.get("source") is not None:
        lines.append(f"source: {report.get('source')}")
    arm_rows = [
        [
            arm.get("arm"), arm.get("total_trials", 0), arm.get("measured", 0),
            pct(finite_float(arm.get("unmeasured_rate"))), num(finite_float(arm.get("mean_reward"))),
            f"{arm.get('active_slots', 0)}/{arm.get('seat_slots', 0)}", arm.get("faulted_trials", 0),
            arm.get("verifier_faults", 0), arm.get("timeouts", 0), arm.get("world_events", 0),
            arm.get("agent_steps", 0), arm.get("zero_telemetry_trials", 0),
        ]
        for arm in _arms(report)
    ]
    lines.extend(["", table(
        ["arm", "trials", "measured", "unmeas", "mean", "active", "faulted", "verifier", "timeouts", "events", "steps", "zero_tel"],
        arm_rows, right=(1, 2, 3, 4, 6, 7, 8, 9, 10, 11),
    )])
    check_rows = [[check.get("check"), str(check.get("status", "")).upper(), _check_summary(check)] for check in _checks(report)]
    lines.extend(["", table(["check", "status", "summary"], check_rows)])
    failed = [check for check in _checks(report) if check.get("status") == "fail"]
    if failed:
        lines.append("")
        lines.extend(
            f"FAIL {check.get('check')}: {', '.join(str(reason) for reason in as_list(check.get('reasons'))[:64])}"
            for check in failed
        )
    return sanitize_surrogates("\n".join(lines))


def render_shakeout_github(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping)
    verdict = "PASS" if report.get("passed") else "FAIL"
    failed = [str(name) for name in as_list(report.get("failed_checks"))[: len(CHECK_NAMES)]]
    lines = ["## Harbor Shakeout", "", f"**{verdict}** ({_headline(report)})"]
    if failed:
        lines.append(f"Failed checks: {', '.join(failed)}")
    if report.get("source") is not None:
        lines.append(f"Source: {report.get('source')}")
    arm_rows = [
        [
            arm.get("arm"), arm.get("total_trials", 0), arm.get("measured", 0), _fmt_pct(arm.get("unmeasured_rate")),
            _fmt_num(arm.get("mean_reward")), f"{arm.get('active_slots', 0)}/{arm.get('seat_slots', 0)}",
            arm.get("faulted_trials", 0), arm.get("verifier_faults", 0), arm.get("timeouts", 0),
            arm.get("world_events", 0), arm.get("agent_steps", 0), arm.get("zero_telemetry_trials", 0),
        ]
        for arm in _arms(report)
    ]
    check_rows = [
        [
            check.get("check"), str(check.get("status", "")).upper(), _check_summary(check),
            ", ".join(str(reason) for reason in as_list(check.get("reasons"))[:64]) or "none",
        ]
        for check in _checks(report)
    ]
    lines.extend([
        "", "### Arms", "",
        *_md_table(
            ["Arm", "Trials", "Measured", "Unmeas %", "Mean Reward", "Active Slots", "Faulted",
             "Verifier Faults", "Timeouts", "World Events", "Agent Steps", "Zero Telemetry"],
            arm_rows,
        ),
        "", "### Checks", "",
        *_md_table(["Check", "Status", "Summary", "Reasons"], check_rows),
    ])
    return _finish(lines)

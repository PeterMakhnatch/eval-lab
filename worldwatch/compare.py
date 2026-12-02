from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from worldwatch._compare_arms import (
    _extract_pairing_key,
    _parse_arm_spec,
    resolve_arm_groups,
)
from worldwatch._compare_arms import (
    _key_from_task_path as _key_from_task_path,
)
from worldwatch._compare_arms import (
    _key_from_trial_name as _key_from_trial_name,
)
from worldwatch._compare_html import write_compare_html
from worldwatch._compare_reliability import compare_reliability_deltas, summarize_arm_reliability
from worldwatch._compare_triad import compute_triad_decomposition, extract_trial_tokens
from worldwatch._io import discover_trials
from worldwatch._trial import load_trial_bundle
from worldwatch.detectors import analyze_trial_detectors
from worldwatch.model import (
    DEFAULT_STALL_SECONDS,
    DETECTOR_NAMES,
    MAX_TRIALS,
    InputError,
    finite_float,
)
from worldwatch.validity import classify_trial_validity, fisher_exact_two_sided

_PASS_THRESHOLD = 1.0 - 1e-6
_MAX_ARMS = 64
_MAX_SEED = 2**64 - 1
_MAX_METRIC_ABS = 1e9
_EXACT_FLIP_LIMIT = 16
_MC_FLIPS = 10_000


@dataclass(frozen=True, slots=True)
class _TrialEntry:
    trial: str
    path: str
    key: tuple[str, str, str]
    measured: bool
    unmeasured_reason: str
    reward: float | None
    reward_valid: bool
    cost_usd: float | None
    triggered: frozenset[str]
    tokens: int | None = None
    comms_mode: str | None = None


@dataclass(frozen=True, slots=True)
class _ArmEval:
    summary: dict[str, Any]
    entries: tuple[_TrialEntry, ...]
    by_exact_key: dict[tuple[str, str, str], tuple[_TrialEntry, ...]]


def _evaluate_compare_arm(
    name: str,
    path: Path,
    stall_seconds: float,
    trials: Sequence[tuple[Path, str]] | None = None,
) -> _ArmEval:
    if not path.exists():
        raise InputError(f"arm path does not exist: {path}")
    if not path.is_dir():
        raise InputError(f"arm path is not a directory: {path}")
    discovered = tuple(trials) if trials is not None else discover_trials(path)
    if not discovered:
        raise InputError(f"arm {name!r} ({path}) contains no trials")
    assert len(discovered) <= MAX_TRIALS
    entries: list[_TrialEntry] = []
    for trial_dir, ecosystem in discovered:
        bundle = load_trial_bundle(trial_dir, ecosystem)
        val_row = classify_trial_validity(trial_dir, ecosystem, stall_seconds, bundle=bundle)
        det_row = analyze_trial_detectors(trial_dir, ecosystem, bundle=bundle)
        key = _extract_pairing_key(trial_dir, bundle)
        toks = extract_trial_tokens(trial_dir, ecosystem, bundle)
        rew = bundle.reward
        rew_valid = bundle.reward_valid
        meas = bool(val_row["measured"])
        reason = str(val_row["reason"])
        if rew is not None and (not math.isfinite(rew) or abs(rew) > _MAX_METRIC_ABS):
            rew, rew_valid, meas, reason = None, False, False, "invalid_reward_magnitude"
        cost_v = bundle.cost_usd
        if cost_v is not None and (not math.isfinite(cost_v) or cost_v < 0.0 or cost_v > _MAX_METRIC_ABS):
            cost_v = None
        raw_mode = bundle.extra_meta.get("comms_mode")
        comms_mode = raw_mode.strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else None
        entries.append(
            _TrialEntry(
                trial=bundle.trial_name, path=str(trial_dir), key=key, measured=meas,
                unmeasured_reason=reason, reward=rew, reward_valid=rew_valid,
                cost_usd=cost_v, triggered=frozenset(str(x) for x in det_row["triggered"]),
                tokens=toks, comms_mode=comms_mode,
            )
        )
    entries.sort(key=lambda item: (item.key, item.trial, item.path))
    return _summarize_arm(name, path, tuple(entries))


def _safe_ratio(numerator: float | None, denominator: float | None, digits: int = 6) -> float | None:
    if numerator is None or denominator is None or denominator <= 1e-12:
        return None
    value = numerator / denominator
    return round(value, digits) if math.isfinite(value) else None


def _summarize_arm(name: str, path: Path, entries: tuple[_TrialEntry, ...]) -> _ArmEval:
    assert 1 <= len(entries) <= MAX_TRIALS
    total = len(entries)
    measured_rews = [float(e.reward) for e in entries if e.measured and e.reward is not None]
    all_valid_rews = [float(e.reward) for e in entries if e.reward_valid and e.reward is not None]
    measured_n = len(measured_rews)
    unmeasured_n = total - measured_n
    by_reason = Counter(e.unmeasured_reason for e in entries if not e.measured)
    costs = [float(e.cost_usd) for e in entries if e.cost_usd is not None and 0.0 <= e.cost_usd <= _MAX_METRIC_ABS]
    meas_costs = [float(e.cost_usd) for e in entries if e.measured and e.cost_usd is not None and 0.0 <= e.cost_usd <= _MAX_METRIC_ABS]
    toks = [int(e.tokens) for e in entries if e.tokens is not None and e.tokens > 0]
    meas_toks = [int(e.tokens) for e in entries if e.measured and e.tokens is not None and e.tokens > 0]
    pass_n = sum(1 for r in measured_rews if r >= _PASS_THRESHOLD)
    mean_reward = math.fsum(measured_rews) / measured_n if measured_rews else None
    all_costs_complete = len(costs) == total and total > 0
    meas_costs_complete = len(meas_costs) == measured_n and measured_n > 0
    mean_cost = math.fsum(meas_costs) / measured_n if meas_costs_complete else None
    mean_tokens = sum(meas_toks) / len(meas_toks) if meas_toks else None
    pass_rate = pass_n / measured_n if measured_rews else None
    det_counts = {d: sum(1 for e in entries if d in e.triggered) for d in DETECTOR_NAMES}
    det_rates = {d: round(det_counts[d] / total, 6) for d in DETECTOR_NAMES}
    grouped: dict[tuple[str, str, str], list[_TrialEntry]] = {}
    outcomes: dict[tuple[str, str, str], list[bool]] = {}
    for entry in entries:
        grouped.setdefault(entry.key, []).append(entry)
        if entry.measured and entry.reward is not None:
            outcomes.setdefault(entry.key, []).append(bool(entry.reward >= _PASS_THRESHOLD))
    exact_groups = {k: tuple(v) for k, v in sorted(grouped.items())}
    summary: dict[str, Any] = {
        "arm": name,
        "path": str(path),
        "total_trials": total,
        "valid_reward_trials": len(all_valid_rews),
        "measured": measured_n,
        "unmeasured": unmeasured_n,
        "unmeasured_rate": round(unmeasured_n / total, 6),
        "attrition_by_reason": dict(sorted(by_reason.items())),
        "mean_reward": round(math.fsum(all_valid_rews) / len(all_valid_rews), 6) if all_valid_rews else None,
        "mean_measured_reward": round(mean_reward, 6) if mean_reward is not None else None,
        "binary_pass_rate": round(pass_rate, 6) if pass_rate is not None else None,
        "mean_cost_usd": round(math.fsum(costs) / total, 6) if all_costs_complete else None,
        "mean_measured_cost_usd": round(mean_cost, 6) if mean_cost is not None else None,
        "total_cost_usd": round(math.fsum(costs), 6) if all_costs_complete else None,
        "cost_per_success_usd": _safe_ratio(mean_cost, pass_rate),
        "cost_per_reward_usd": _safe_ratio(mean_cost, mean_reward),
        "reward_per_usd": _safe_ratio(mean_reward, mean_cost),
        "success_per_100_usd": _safe_ratio(100.0 * pass_rate if pass_rate is not None else None, mean_cost),
        "mean_tokens": round(sum(toks) / len(toks), 3) if toks else None,
        "mean_measured_tokens": round(mean_tokens, 3) if mean_tokens is not None else None,
        "total_tokens": int(sum(toks)) if toks else None,
        "tokens_per_success": _safe_ratio(mean_tokens, pass_rate, 3),
        "detector_rates": det_rates,
        "detector_counts": det_counts,
        "unique_keys": len(exact_groups),
    }
    summary.update(summarize_arm_reliability(outcomes, MAX_TRIALS))
    return _ArmEval(summary=summary, entries=entries, by_exact_key=exact_groups)


def _sign_flip_two_sided(deltas: list[float], seed: int) -> tuple[float, bool]:
    assert 0 <= seed <= _MAX_SEED and len(deltas) <= MAX_TRIALS
    if any(not math.isfinite(d) for d in deltas):
        raise InputError("non-finite reward delta in paired sign-flip test")
    nonzero = [d for d in deltas if abs(d) > 1e-15]
    if not nonzero:
        return 1.0, True
    m = len(nonzero)
    scale = max(abs(v) for v in nonzero)
    unit = [v / scale for v in nonzero]
    abs_sum = math.fsum(abs(v) for v in unit)
    min_abs = min(abs(v) for v in unit)
    tol = min(1e-12 * abs_sum, 0.25 * min_abs)
    if m <= _EXACT_FLIP_LIMIT:
        sums = [0.0]
        for val in unit:
            sums = [s + val for s in sums] + [s - val for s in sums]
        assert len(sums) == (1 << m)
        obs = abs(sums[0])
        hits = sum(1 for s in sums if abs(s) >= obs - tol)
        p = min(1.0, max(0.0, hits / float(1 << m)))
        assert 0.0 < p <= 1.0 and math.isfinite(p)
        return p, True
    rng = Random(seed)
    obs = abs(math.fsum(unit))
    hits = 0
    for _ in range(_MC_FLIPS):
        mask = rng.getrandbits(m)
        flipped = math.fsum(val if ((mask >> idx) & 1) else -val for idx, val in enumerate(unit))
        if abs(flipped) >= obs - tol:
            hits += 1
    p = min(1.0, max(0.0, (hits + 1) / float(_MC_FLIPS + 1)))
    assert 0.0 < p <= 1.0 and math.isfinite(p)
    return p, False


def _mcnemar_two_sided(pass_pairs: list[tuple[bool, bool]]) -> tuple[float, int, int]:
    assert len(pass_pairs) <= MAX_TRIALS
    a_only = sum(1 for pa, pb in pass_pairs if pa and not pb)
    b_only = sum(1 for pa, pb in pass_pairs if not pa and pb)
    n_disc = a_only + b_only
    if n_disc == 0:
        return 1.0, 0, 0
    k_min = min(a_only, b_only)
    tail = sum(math.comb(n_disc, idx) for idx in range(k_min + 1))
    p = min(1.0, max(0.0, float((2 * tail) / (1 << n_disc))))
    assert 0.0 <= p <= 1.0 and math.isfinite(p)
    return p, a_only, b_only


def _pair_key_groups(
    left: _ArmEval,
    right: _ArmEval,
) -> tuple[str, list[tuple[tuple[str, str, str], tuple[_TrialEntry, ...], tuple[_TrialEntry, ...]]], int, int]:
    all_fams = sorted({k[0] for k in left.by_exact_key} | {k[0] for k in right.by_exact_key})
    matched: list[tuple[tuple[str, str, str], tuple[_TrialEntry, ...], tuple[_TrialEntry, ...]]] = []
    modes_used: set[str] = set()
    only_a = only_b = 0
    for fam in all_fams:
        l_keys = {k for k in left.by_exact_key if k[0] == fam}
        r_keys = {k for k in right.by_exact_key if k[0] == fam}
        if not l_keys or not r_keys:
            only_a += len(l_keys)
            only_b += len(r_keys)
            continue
        shared_exact = sorted(l_keys & r_keys)
        if shared_exact:
            modes_used.add("family_condition_instance")
            for k in shared_exact:
                matched.append((k, left.by_exact_key[k], right.by_exact_key[k]))
            only_a += len(l_keys - r_keys)
            only_b += len(r_keys - l_keys)
            continue
        l_conds = {k[1] for k in l_keys}
        r_conds = {k[1] for k in r_keys}
        if len(l_conds) == 1 and len(r_conds) == 1 and l_conds != r_conds:
            l_inst: dict[tuple[str, str, str], list[_TrialEntry]] = {}
            r_inst: dict[tuple[str, str, str], list[_TrialEntry]] = {}
            for k in sorted(l_keys):
                l_inst.setdefault((fam, "*", k[2]), []).extend(left.by_exact_key[k])
            for k in sorted(r_keys):
                r_inst.setdefault((fam, "*", k[2]), []).extend(right.by_exact_key[k])
            shared_inst = sorted(set(l_inst) & set(r_inst))
            if shared_inst:
                modes_used.add("family_instance")
                for ik in shared_inst:
                    matched.append((ik, tuple(l_inst[ik]), tuple(r_inst[ik])))
                only_a += len(set(l_inst) - set(r_inst))
                only_b += len(set(r_inst) - set(l_inst))
                continue
        only_a += len(l_keys)
        only_b += len(r_keys)
    mode = "family_instance" if modes_used == {"family_instance"} else ("mixed" if len(modes_used) > 1 else "family_condition_instance")
    return mode, matched, only_a, only_b


def _delta(left: Any, right: Any, digits: int = 6) -> float | None:
    left_value, right_value = finite_float(left), finite_float(right)
    if left_value is None or right_value is None:
        return None
    return round(left_value - right_value, digits)


def _compare_pair(left: _ArmEval, right: _ArmEval, *, alpha: float, seed: int) -> dict[str, Any]:
    mode, matched, only_a, only_b = _pair_key_groups(left, right)
    paired_a: list[float] = []
    paired_b: list[float] = []
    deltas: list[float] = []
    pass_pairs: list[tuple[bool, bool]] = []
    for _, l_rows, r_rows in matched:
        l_meas = [float(e.reward) for e in l_rows if e.measured and e.reward is not None]
        r_meas = [float(e.reward) for e in r_rows if e.measured and e.reward is not None]
        if not l_meas or not r_meas:
            continue
        ma = math.fsum(l_meas) / len(l_meas)
        mb = math.fsum(r_meas) / len(r_meas)
        delta = ma - mb
        if not math.isfinite(delta):
            continue
        paired_a.append(ma)
        paired_b.append(mb)
        deltas.append(delta)
        pass_pairs.append((ma >= _PASS_THRESHOLD, mb >= _PASS_THRESHOLD))
    n_paired = len(deltas)
    if n_paired > 0:
        sf_p_raw, sf_exact = _sign_flip_two_sided(deltas, seed)
        mc_p_raw, a_only, b_only = _mcnemar_two_sided(pass_pairs)
        sf_p: float | None = round(sf_p_raw, 8)
        mc_p: float | None = round(mc_p_raw, 8)
    else:
        sf_p, sf_exact, mc_p, a_only, b_only = None, False, None, 0, 0
    ls, rs = left.summary, right.summary
    at_deltas, pow_deltas = compare_reliability_deltas(ls, rs)
    fisher_p = fisher_exact_two_sided(ls["unmeasured"], ls["measured"], rs["unmeasured"], rs["measured"])
    mc_a, mc_b = finite_float(ls["mean_cost_usd"]), finite_float(rs["mean_cost_usd"])
    tc_a, tc_b = finite_float(ls["total_cost_usd"]), finite_float(rs["total_cost_usd"])
    det_deltas = {
        d: round(ls["detector_rates"][d] - rs["detector_rates"][d], 6)
        for d in DETECTOR_NAMES
        if ls["detector_rates"][d] > 0.0 or rs["detector_rates"][d] > 0.0
    }
    return {
        "arm_a": ls["arm"],
        "arm_b": rs["arm"],
        "pairing_mode": mode,
        "n_paired": n_paired,
        "zero_paired_keys": n_paired == 0,
        "only_in_a": only_a,
        "only_in_b": only_b,
        "mean_a": round(math.fsum(paired_a) / n_paired, 6) if n_paired else None,
        "mean_b": round(math.fsum(paired_b) / n_paired, 6) if n_paired else None,
        "mean_delta": round(math.fsum(deltas) / n_paired, 6) if n_paired else None,
        "sign_flip_p": sf_p,
        "sign_flip_exact": sf_exact,
        "discordant_a_only": a_only,
        "discordant_b_only": b_only,
        "mcnemar_p": mc_p,
        "attrition_table": [[ls["unmeasured"], ls["measured"]], [rs["unmeasured"], rs["measured"]]],
        "attrition_fisher_p": round(fisher_p, 8),
        "differential_attrition": fisher_p < alpha,
        "cost_delta_usd": round(mc_a - mc_b, 6) if (mc_a is not None and mc_b is not None) else None,
        "total_cost_delta_usd": round(tc_a - tc_b, 6) if (tc_a is not None and tc_b is not None) else None,
        "cost_ratio": _safe_ratio(mc_a, mc_b),
        "cost_per_success_delta_usd": _delta(ls["cost_per_success_usd"], rs["cost_per_success_usd"]),
        "cost_per_success_ratio": _safe_ratio(finite_float(ls["cost_per_success_usd"]), finite_float(rs["cost_per_success_usd"])),
        "reward_per_usd_delta": _delta(ls["reward_per_usd"], rs["reward_per_usd"]),
        "token_delta": _delta(ls["mean_tokens"], rs["mean_tokens"], 3),
        "detector_deltas": det_deltas,
        "pass_at_k_deltas": at_deltas,
        "pass_pow_k_deltas": pow_deltas,
    }


def _validate_options(alpha: float, stall_seconds: float, seed: int) -> tuple[float, float]:
    alpha_f = finite_float(alpha)
    stall_f = finite_float(stall_seconds)
    if alpha_f is None or not (0.0 < alpha_f < 1.0):
        raise InputError("--alpha must be in (0.0, 1.0)")
    if stall_f is None or stall_f <= 0.0:
        raise InputError("--stall-seconds must be positive")
    if isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed <= _MAX_SEED):
        raise InputError("--seed must be in [0, 2**64 - 1]")
    return alpha_f, stall_f


def _condition_hints(evaluated: Sequence[_ArmEval]) -> dict[str, set[str]]:
    hints: dict[str, set[str]] = {}
    for evaluation in evaluated:
        values = {key[1] for key in evaluation.by_exact_key if key[1] != "default"}
        values.update(entry.comms_mode for entry in evaluation.entries if entry.comms_mode is not None)
        hints[str(evaluation.summary["arm"])] = values
    return hints


def _build_comparison(
    evaluated: list[_ArmEval], *, command: str, html_path: Path | None,
    alpha: float, stall_seconds: float, seed: int, require_triad: bool,
) -> tuple[dict[str, Any], int]:
    pairs: list[dict[str, Any]] = []
    for idx_a in range(len(evaluated)):
        for idx_b in range(idx_a + 1, len(evaluated)):
            pairs.append(_compare_pair(evaluated[idx_a], evaluated[idx_b], alpha=alpha, seed=seed))
    arm_summaries = [evaluation.summary for evaluation in evaluated]
    triad_summary = compute_triad_decomposition(
        arm_summaries, pairs=pairs, condition_hints=_condition_hints(evaluated), require_triad=require_triad
    )
    diff_pairs = [f"{p['arm_a']} vs {p['arm_b']}" for p in pairs if p["differential_attrition"]]
    zero_pairs = [f"{p['arm_a']} vs {p['arm_b']}" for p in pairs if p["zero_paired_keys"]]
    rc = 1 if (diff_pairs or zero_pairs) else 0
    report: dict[str, Any] = {
        "command": command, "alpha": alpha, "stall_seconds": stall_seconds, "seed": seed,
        "passed": rc == 0, "differential_pairs": diff_pairs, "zero_paired_pairs": zero_pairs,
        "arms": arm_summaries, "pairs": pairs, "triad": triad_summary,
    }
    if html_path is not None:
        try:
            write_compare_html(Path(html_path), report)
        except (OSError, ValueError) as exc:
            raise InputError(f"cannot write --html {html_path}: {exc}") from None
    return report, rc


def run_compare(
    arm_specs: list[str],
    *,
    html_path: Path | None = None,
    alpha: float = 0.05,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    seed: int = 0,
    triad: bool = False,
) -> tuple[dict[str, Any], int]:
    if not isinstance(arm_specs, list) or len(arm_specs) < 2:
        raise InputError("at least two arm paths are required")
    if len(arm_specs) > _MAX_ARMS:
        raise InputError(f"at most {_MAX_ARMS} arms may be compared at once")
    alpha_f, stall_f = _validate_options(alpha, stall_seconds, seed)
    parsed = [_parse_arm_spec(spec) for spec in arm_specs]
    raw_names = [label or path.resolve().name for label, path in parsed]
    names = raw_names if len(set(raw_names)) == len(raw_names) else [label or str(path) for label, path in parsed]
    if len(set(names)) != len(names):
        raise InputError("arm labels must be distinct")
    evaluated = [_evaluate_compare_arm(name, path, stall_f) for name, (_, path) in zip(names, parsed, strict=True)]
    return _build_comparison(
        evaluated, command="compare", html_path=html_path, alpha=alpha_f,
        stall_seconds=stall_f, seed=seed, require_triad=bool(triad),
    )


def _run_targets(
    targets: list[str], *, split: bool, min_arms: int, command: str, require_triad: bool,
    html_path: Path | None, alpha: float, stall_seconds: float, seed: int,
) -> tuple[dict[str, Any], int]:
    if not isinstance(targets, list) or not targets:
        raise InputError("at least one target is required")
    if len(targets) > _MAX_ARMS:
        raise InputError(f"at most {_MAX_ARMS} arms may be compared at once")
    alpha_f, stall_f = _validate_options(alpha, stall_seconds, seed)
    groups = resolve_arm_groups(targets, split=split, min_arms=min_arms)
    if len(groups) > _MAX_ARMS:
        raise InputError(f"at most {_MAX_ARMS} arms may be compared at once")
    evaluated = [
        _evaluate_compare_arm(spec.label, spec.path, stall_f, spec.trials)
        for spec in groups
    ]
    return _build_comparison(
        evaluated, command=command, html_path=html_path, alpha=alpha_f,
        stall_seconds=stall_f, seed=seed, require_triad=require_triad,
    )


def run_diff(
    targets: list[str], *, split: bool = False, html_path: Path | None = None,
    alpha: float = 0.05, stall_seconds: float = DEFAULT_STALL_SECONDS, seed: int = 0,
    triad: bool = False,
) -> tuple[dict[str, Any], int]:
    return _run_targets(
        targets, split=split, min_arms=2, command="diff", require_triad=triad,
        html_path=html_path, alpha=alpha, stall_seconds=stall_seconds, seed=seed,
    )


def run_pace(
    targets: list[str], *, split: bool = False, html_path: Path | None = None,
    alpha: float = 0.05, stall_seconds: float = DEFAULT_STALL_SECONDS, seed: int = 0,
) -> tuple[dict[str, Any], int]:
    return _run_targets(
        targets, split=split, min_arms=3, command="pace", require_triad=True,
        html_path=html_path, alpha=alpha, stall_seconds=stall_seconds, seed=seed,
    )

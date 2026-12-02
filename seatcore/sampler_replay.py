from __future__ import annotations

import hashlib
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from seatcore.chain import canonical_json

MAX_SAMPLES = 4096
MAX_TOKENS = 65_536
MAX_SPANS = 4096
MAX_TOP_K = 64
MAX_SUPPORT = 4096
MAX_GROUP = 4096
MAX_TOKEN_ID = 2**31 - 1
MAX_EXPERT_ID = 65_535
MAX_VERSION = 2**53
MAX_ID_CHARS = 256
MIN_LOGPROB = -500.0
MAX_ABS_LOGIT = 1.0e6
MAX_ABS_REWARD = 1.0e9
MAX_KL_LIMIT = 1.0e6
MAX_RATIO_LIMIT = 1.0e6
WEIGHT_SUM_TOLERANCE = 1.0e-6
ZERO_VARIANCE_EPS = 1.0e-12
CONSISTENCY_SLACK = 1.0e-9
NON_AGENT_KINDS = ("tool", "environment", "peer")
DIVERGENCE_VERDICTS = ("ok", "warn", "reject")
REJECT_REASONS = ("expert_flip_exceeded", "kl_exceeded", "sequence_ratio_exceeded")
WARN_REASONS = ("expert_routing_unverified", "partial_logprobs", "token_ratio_breach")
GATE_SOFT_REPORT_REASONS = ("expert_routing_unverified", "token_ratio_breach")
GATE_VERDICTS = ("PASS", "CONDITIONAL_PASS", "FAIL")
GATE_STATUSES = ("conditional", "fail", "pass")
_FLOAT_MAX = sys.float_info.max
_SAMPLE_REQUIRED = frozenset(
    {"completion_ids", "loss_mask", "policy_version", "prompt_ids", "sample_id", "seat_id", "trainer_version"}
)
_SAMPLE_OPTIONAL = frozenset({"non_agent_spans", "rollout_logprobs", "routed_experts", "sampler_support"})
_SPAN_KEYS = frozenset({"start", "end", "kind"})
_LIMIT_KEYS = frozenset({"max_expert_flip_rate", "max_kl", "max_ratio"})
_REPORT_FLOATS = ("ess", "kl_max", "kl_mean", "ratio_geo_mean", "ratio_max", "ratio_mean", "ratio_min")
_REPORT_KEYS = frozenset(
    {*_REPORT_FLOATS, "active_tokens", "expert_flip_rate", "expert_flip_tokens", "expert_routing", "limits"}
    | {"ratio_breaches", "reasons", "report_sha256", "sample_id", "scored_tokens", "seat_id", "verdict"}
)


class SamplerReplayInputError(ValueError):
    pass


@dataclass(frozen=True)
class _Body:
    sample_id: str
    seat_id: str
    policy_version: int
    trainer_version: int
    prompt_tokens: int
    completion_ids: tuple[int, ...]
    loss_mask: tuple[int, ...]
    logprobs: tuple[float | None, ...]
    experts: tuple[frozenset[int], ...] | None
    spans: tuple[tuple[int, int, str], ...]
    support_tokens: int


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SamplerReplayInputError(message)


def _integer(value: Any, name: str, low: int, high: int) -> int:
    assert low <= high, name
    _require(isinstance(value, int) and not isinstance(value, bool), f"{name} must be an int, got {type(value).__name__}")
    _require(low <= value <= high, f"{name} must be in [{low}, {high}], got {value}")
    return value


def _number(value: Any, name: str, low: float, high: float) -> float:
    assert low <= high <= _FLOAT_MAX, name
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    _require(is_number, f"{name} must be a number, got {type(value).__name__}")
    _require(not isinstance(value, float) or math.isfinite(value), f"{name} must be finite, got {value!r}")
    _require(low <= value <= high, f"{name} must be in [{low}, {high}], got {value!r}")
    return float(value)


def _text(value: Any, name: str) -> str:
    is_text = isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS
    _require(is_text, f"{name} must be a string of 1..{MAX_ID_CHARS} chars")
    return value


def _items(value: Any, name: str, low: int, high: int) -> Sequence[Any]:
    assert 0 <= low <= high, name
    _require(isinstance(value, (list, tuple)), f"{name} must be a list, got {type(value).__name__}")
    _require(low <= len(value) <= high, f"{name} must hold {low}..{high} items, got {len(value)}")
    return value


def _require_unique(values: Sequence[Any], name: str) -> None:
    seen: set[Any] = set()
    for value in values:
        _require(value not in seen, f"{name} repeats {value!r}")
        seen.add(value)


def _logprob_row(value: Any, name: str, count: int) -> tuple[float | None, ...]:
    if value is None:
        return (None,) * count
    row = _items(value, name, count, count)
    return tuple(
        None if entry is None else _number(entry, f"{name}[{index}]", MIN_LOGPROB, 0.0)
        for index, entry in enumerate(row)
    )


def _check_weight_sum(weights: Sequence[float], name: str) -> None:
    drift = abs(math.fsum(weights) - 1.0)
    _require(drift <= WEIGHT_SUM_TOLERANCE, f"{name} expert weights drift from a sum of 1 by {drift!r}")


def _expert_set(pairs: Sequence[Any], name: str) -> frozenset[int]:
    ids: list[int] = []
    weights: list[float] = []
    for pair in pairs:
        is_pair = isinstance(pair, (list, tuple)) and len(pair) == 2
        _require(is_pair, f"{name} entries must be [expert_id, weight] pairs")
        ids.append(_integer(pair[0], f"{name} expert id", 0, MAX_EXPERT_ID))
        weights.append(_number(pair[1], f"{name} expert weight", 0.0, 1.0))
    _require_unique(ids, f"{name} expert id")
    _check_weight_sum(weights, name)
    return frozenset(ids)


def _expert_rows(value: Any, name: str, count: int) -> tuple[frozenset[int], ...]:
    rows: list[frozenset[int]] = []
    width = 0
    for index, entry in enumerate(_items(value, name, count, count)):
        pairs = _items(entry, f"{name}[{index}]", 1, MAX_TOP_K)
        width = width or len(pairs)
        _require(len(pairs) == width, f"{name}[{index}] top-k drifts from {width} to {len(pairs)}")
        rows.append(_expert_set(pairs, f"{name}[{index}]"))
    assert len(rows) == count >= 1, name
    return tuple(rows)


def _span_rows(value: Any, where: str, count: int) -> tuple[tuple[int, int, str], ...]:
    spans: list[tuple[int, int, str]] = []
    raw = [] if value is None else value
    for index, entry in enumerate(_items(raw, f"{where} non_agent_spans", 0, MAX_SPANS)):
        name = f"{where} non_agent_spans[{index}]"
        is_span = isinstance(entry, Mapping) and set(entry) == _SPAN_KEYS
        _require(is_span, f"{name} must hold exactly start, end and kind")
        start = _integer(entry["start"], f"{name} start", 0, count - 1)
        end = _integer(entry["end"], f"{name} end", start + 1, count)
        kind = entry["kind"]
        is_kind = isinstance(kind, str) and kind in NON_AGENT_KINDS
        _require(is_kind, f"{name} kind must be one of {list(NON_AGENT_KINDS)}")
        spans.append((start, end, kind))
    spans.sort()
    for before, after in zip(spans, spans[1:], strict=False):
        _require(before[1] <= after[0], f"{where} non_agent_spans overlap at token {after[0]}")
    return tuple(spans)


def _support_count(value: Any, where: str, completion: Sequence[int], mask: Sequence[int]) -> int:
    if value is None:
        return 0
    name = f"{where} sampler_support"
    covered = 0
    for index, entry in enumerate(_items(value, name, len(completion), len(completion))):
        if entry is None:
            continue
        row = _items(entry, f"{name}[{index}]", 1, MAX_SUPPORT)
        ids = [_integer(token, f"{name}[{index}] token", 0, MAX_TOKEN_ID) for token in row]
        _require_unique(ids, f"{name}[{index}] token")
        in_support = mask[index] == 0 or completion[index] in ids
        _require(in_support, f"{name}[{index}] excludes the sampled token {completion[index]}")
        covered += mask[index]
    assert 0 <= covered <= sum(mask), name
    return covered


def _parse_body(sample: Any) -> _Body:
    _require(isinstance(sample, Mapping), f"sample must be a mapping, got {type(sample).__name__}")
    keys = set(sample)
    missing = sorted(_SAMPLE_REQUIRED - keys)
    unknown = sorted(str(key) for key in keys - _SAMPLE_REQUIRED - _SAMPLE_OPTIONAL)
    _require(not missing and not unknown, f"sample fields drift: missing {missing}, unknown {unknown}")
    sample_id = _text(sample["sample_id"], "sample_id")
    where = f"sample {sample_id!r}"
    tokens = _items(sample["completion_ids"], f"{where} completion_ids", 1, MAX_TOKENS)
    completion = tuple(_integer(token, f"{where} completion_ids", 0, MAX_TOKEN_ID) for token in tokens)
    count = len(completion)
    prompt = _items(sample["prompt_ids"], f"{where} prompt_ids", 0, MAX_TOKENS)
    for token in prompt:
        _integer(token, f"{where} prompt_ids", 0, MAX_TOKEN_ID)
    flags = _items(sample["loss_mask"], f"{where} loss_mask", count, count)
    mask = tuple(_integer(flag, f"{where} loss_mask", 0, 1) for flag in flags)
    policy = _integer(sample["policy_version"], f"{where} policy_version", 0, MAX_VERSION)
    routed = sample.get("routed_experts")
    body = _Body(
        sample_id=sample_id,
        seat_id=_text(sample["seat_id"], f"{where} seat_id"),
        policy_version=policy,
        trainer_version=_integer(sample["trainer_version"], f"{where} trainer_version", policy, MAX_VERSION),
        prompt_tokens=len(prompt),
        completion_ids=completion,
        loss_mask=mask,
        logprobs=_logprob_row(sample.get("rollout_logprobs"), f"{where} rollout_logprobs", count),
        experts=None if routed is None else _expert_rows(routed, f"{where} routed_experts", count),
        spans=_span_rows(sample.get("non_agent_spans"), where, count),
        support_tokens=_support_count(sample.get("sampler_support"), where, completion, mask),
    )
    assert len(body.loss_mask) == len(body.logprobs) == len(body.completion_ids) == count >= 1
    return body


def _staleness(body: _Body) -> int:
    return body.trainer_version - body.policy_version


def _missing_logprobs(body: _Body) -> int:
    return sum(1 for flag, value in zip(body.loss_mask, body.logprobs, strict=True) if flag and value is None)


def _span_leaks(body: _Body) -> list[tuple[int, int, str, int]]:
    leaks: list[tuple[int, int, str, int]] = []
    for start, end, kind in body.spans:
        unmasked = sum(body.loss_mask[start:end])
        if unmasked:
            leaks.append((start, end, kind, unmasked))
    return leaks


def validate_sample_body(sample: Any) -> dict[str, Any]:
    body = _parse_body(sample)
    active = sum(body.loss_mask)
    missing = _missing_logprobs(body)
    leaks = _span_leaks(body)
    issues = [
        name
        for name, hit in (("missing_logprobs", missing > 0), ("unmasked_non_agent_tokens", bool(leaks)))
        if hit
    ]
    assert 0 <= missing <= active <= len(body.completion_ids), "token counts must nest"
    assert _staleness(body) >= 0, "a policy cannot be newer than its trainer"
    return {
        "active_tokens": active,
        "completion_tokens": len(body.completion_ids),
        "expert_top_k": 0 if body.experts is None else len(body.experts[0]),
        "issues": issues,
        "missing_logprobs": missing,
        "ok": not issues,
        "policy_version": body.policy_version,
        "prompt_tokens": body.prompt_tokens,
        "sample_id": body.sample_id,
        "seat_id": body.seat_id,
        "staleness_steps": _staleness(body),
        "support_tokens": body.support_tokens,
        "trainer_version": body.trainer_version,
        "unmasked_non_agent_tokens": sum(leak[3] for leak in leaks),
        "unmasked_spans": [
            {"start": start, "end": end, "kind": kind, "unmasked_tokens": unmasked}
            for start, end, kind, unmasked in leaks
        ],
    }


def _limits(max_kl: Any, max_ratio: Any, max_expert_flip_rate: Any) -> dict[str, float]:
    limits = {
        "max_expert_flip_rate": _number(max_expert_flip_rate, "max_expert_flip_rate", 0.0, 1.0),
        "max_kl": _number(max_kl, "max_kl", 0.0, MAX_KL_LIMIT),
        "max_ratio": _number(max_ratio, "max_ratio", 1.0, MAX_RATIO_LIMIT),
    }
    _require(limits["max_ratio"] > 1.0, "max_ratio must exceed 1.0")
    return limits


def _k3(delta: float) -> float:
    return max(0.0, math.expm1(delta) - delta)


def _ess(deltas: Sequence[float]) -> float:
    assert len(deltas) >= 1
    peak = max(deltas)
    first = math.fsum(math.exp(delta - peak) for delta in deltas)
    second = math.fsum(math.exp(2.0 * (delta - peak)) for delta in deltas)
    assert second >= 1.0, "the peak term contributes exactly 1"
    return min(float(len(deltas)), max(1.0, first * first / second))


def _flip_count(rollout: Sequence[frozenset[int]], trainer: Sequence[frozenset[int]], mask: Sequence[int]) -> int:
    rows = zip(rollout, trainer, mask, strict=True)
    return sum(1 for before, after, flag in rows if flag and before != after)


def _expert_flips(body: _Body, trainer_experts: Any, where: str) -> tuple[str, int | None]:
    if trainer_experts is None:
        return ("absent" if body.experts is None else "unverified"), None
    if body.experts is None:
        raise SamplerReplayInputError(f"{where} has trainer_experts but no routed_experts")
    rows = _expert_rows(trainer_experts, f"{where} trainer_experts", len(body.experts))
    same_width = len(rows[0]) == len(body.experts[0])
    _require(same_width, f"{where} trainer_experts top-k differs from routed_experts")
    return "checked", _flip_count(body.experts, rows, body.loss_mask)


def _judge(report: Mapping[str, Any]) -> list[str]:
    limits = report["limits"]
    rate = report["expert_flip_rate"]
    geo = report["ratio_geo_mean"]
    checks = (
        ("expert_flip_exceeded", rate is not None and rate > limits["max_expert_flip_rate"]),
        ("expert_routing_unverified", report["expert_routing"] == "unverified"),
        ("kl_exceeded", report["kl_mean"] > limits["max_kl"]),
        ("partial_logprobs", report["scored_tokens"] < report["active_tokens"]),
        ("sequence_ratio_exceeded", geo > limits["max_ratio"] or geo * limits["max_ratio"] < 1.0),
        ("token_ratio_breach", report["ratio_breaches"] > 0),
    )
    reasons = [name for name, hit in checks if hit]
    assert all(name in REJECT_REASONS or name in WARN_REASONS for name in reasons)
    return reasons


def _verdict(reasons: Sequence[str]) -> str:
    if any(reason in REJECT_REASONS for reason in reasons):
        return "reject"
    return "warn" if reasons else "ok"


def _digest(document: Mapping[str, Any], digest_key: str) -> str:
    body = {key: value for key, value in document.items() if key != digest_key}
    try:
        encoded = canonical_json(body).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise SamplerReplayInputError(f"document is not canonical JSON: {error}") from error
    return hashlib.sha256(encoded).hexdigest()


def _verify_routing(report: Mapping[str, Any], body: _Body, active: int) -> None:
    mode, flips, rate = report["expert_routing"], report["expert_flip_tokens"], report["expert_flip_rate"]
    if body.experts is None or mode != "checked":
        expected = "absent" if body.experts is None else "unverified"
        agrees = mode == expected and flips is None and rate is None
        _require(agrees, "report routing disagrees with the sample")
        return
    count = _integer(flips, "report expert_flip_tokens", 0, active)
    agrees = _number(rate, "report expert_flip_rate", 0.0, 1.0) == count / active
    _require(agrees, "report flip rate disagrees with its counts")


def _verify_report(report: Mapping[str, Any], body: _Body) -> None:
    _require(set(report) == _REPORT_KEYS, "report fields drift")
    _require(report["report_sha256"] == _digest(report, "report_sha256"), "report digest mismatch")
    _require(report["seat_id"] == body.seat_id, "report seat disagrees with the sample")
    active = sum(body.loss_mask)
    scored = active - _missing_logprobs(body)
    _require(scored >= 1, "report covers no scored token")
    _integer(report["active_tokens"], "report active_tokens", active, active)
    _integer(report["scored_tokens"], "report scored_tokens", scored, scored)
    breaches = _integer(report["ratio_breaches"], "report ratio_breaches", 0, scored)
    raw = report["limits"]
    _require(isinstance(raw, Mapping) and set(raw) == _LIMIT_KEYS, "report limits drift")
    limits = _limits(raw["max_kl"], raw["max_ratio"], raw["max_expert_flip_rate"])
    values = {name: _number(report[name], f"report {name}", 0.0, _FLOAT_MAX) for name in _REPORT_FLOATS}
    slack = 1.0 + CONSISTENCY_SLACK
    low, geo, mean, high = (values[name] for name in ("ratio_min", "ratio_geo_mean", "ratio_mean", "ratio_max"))
    ordered = 0.0 < low <= geo * slack and geo <= mean * slack and mean <= high * slack
    _require(ordered, "report ratios are out of order")
    _require(values["kl_mean"] <= values["kl_max"] * slack, "report mean KL exceeds its max KL")
    ess_floor = scored * mean / high / slack
    _require(max(1.0, ess_floor) <= values["ess"] <= scored, "report ESS is out of range")
    identity = mean - 1.0 - math.log(geo)
    kl_agrees = math.isclose(values["kl_mean"], identity, rel_tol=CONSISTENCY_SLACK, abs_tol=CONSISTENCY_SLACK)
    _require(kl_agrees, "report KL disagrees with its ratios")
    outside = high > limits["max_ratio"] or low * limits["max_ratio"] < 1.0
    _require((breaches > 0) == outside, "report breach count disagrees with its ratio range")
    _verify_routing(report, body, active)
    reasons = _judge(report)
    agrees = report["reasons"] == reasons and report["verdict"] == _verdict(reasons)
    _require(agrees, "report verdict disagrees with its metrics")


def _report_flaw(report: Mapping[str, Any], body: _Body) -> str | None:
    try:
        _verify_report(report, body)
    except SamplerReplayInputError as error:
        return str(error)
    return None


def compute_sampler_divergence(
    sample: Any,
    trainer_logprobs: Any,
    *,
    trainer_experts: Any = None,
    max_kl: float = 0.15,
    max_ratio: float = 2.0,
    max_expert_flip_rate: float = 0.25,
) -> dict[str, Any]:
    body = _parse_body(sample)
    limits = _limits(max_kl, max_ratio, max_expert_flip_rate)
    count, where = len(body.completion_ids), f"sample {body.sample_id!r}"
    row = _items(trainer_logprobs, f"{where} trainer_logprobs", count, count)
    trainer = [_number(entry, f"{where} trainer_logprobs", MIN_LOGPROB, 0.0) for entry in row]
    pairs = zip(trainer, body.logprobs, body.loss_mask, strict=True)
    deltas = [new - old for new, old, flag in pairs if flag and old is not None]
    _require(len(deltas) >= 1, f"{where} has no active token with a rollout logprob")
    routing, flips = _expert_flips(body, trainer_experts, where)
    active = sum(body.loss_mask)
    ratios = [math.exp(delta) for delta in deltas]
    kls = [_k3(delta) for delta in deltas]
    top = limits["max_ratio"]
    report: dict[str, Any] = {
        "active_tokens": active,
        "ess": _ess(deltas),
        "expert_flip_rate": None if flips is None else flips / active,
        "expert_flip_tokens": flips,
        "expert_routing": routing,
        "kl_max": max(kls),
        "kl_mean": math.fsum(kls) / len(kls),
        "limits": limits,
        "ratio_breaches": sum(1 for ratio in ratios if ratio > top or ratio * top < 1.0),
        "ratio_geo_mean": math.exp(math.fsum(deltas) / len(deltas)),
        "ratio_max": max(ratios),
        "ratio_mean": math.fsum(ratios) / len(ratios),
        "ratio_min": min(ratios),
        "sample_id": body.sample_id,
        "scored_tokens": len(deltas),
        "seat_id": body.seat_id,
    }
    report["reasons"] = _judge(report)
    report["verdict"] = _verdict(report["reasons"])
    report["report_sha256"] = _digest(report, "report_sha256")
    assert report["verdict"] in DIVERGENCE_VERDICTS and report["kl_mean"] >= 0.0, "KL must not be negative"
    assert _report_flaw(report, body) is None, "a fresh divergence report must verify"
    return report


def _baseline(row: Sequence[float], probs: Sequence[float]) -> float:
    return math.fsum(prob * value for prob, value in zip(probs, row, strict=True))


def _is_flat(rewards: Sequence[float], scale: float) -> bool:
    largest = max(abs(reward) for reward in rewards)
    return max(rewards) == min(rewards) or scale <= ZERO_VARIANCE_EPS * max(1.0, largest)


def score_center_logits(logits: Any, *, group_rewards: Any) -> dict[str, Any]:
    raw = _items(logits, "logits", 1, MAX_SUPPORT)
    row = [_number(value, f"logits[{index}]", -MAX_ABS_LOGIT, MAX_ABS_LOGIT) for index, value in enumerate(raw)]
    group = _items(group_rewards, "group_rewards", 1, MAX_GROUP)
    rewards = [_number(value, "group_rewards", -MAX_ABS_REWARD, MAX_ABS_REWARD) for value in group]
    peak = max(row)
    weights = [math.exp(value - peak) for value in row]
    total = math.fsum(weights)
    probs = [weight / total for weight in weights]
    baseline = _baseline(row, probs)
    centered = [value - baseline for value in row]
    mean = math.fsum(rewards) / len(rewards)
    deviations = [reward - mean for reward in rewards]
    scale = math.sqrt(math.fsum(deviation * deviation for deviation in deviations) / len(rewards))
    flat = _is_flat(rewards, scale)
    advantages = [0.0 if flat else deviation / scale for deviation in deviations]
    residual = math.fsum(prob * value for prob, value in zip(probs, centered, strict=True))
    spread = max(1.0, peak - min(row))
    assert total >= 1.0 and abs(residual) <= CONSISTENCY_SLACK * spread, "the centered score must have zero mean"
    assert abs(math.fsum(advantages)) <= CONSISTENCY_SLACK * len(rewards), "advantages must be centered"
    return {
        "advantages": advantages,
        "centered_logits": centered,
        "log_partition": peak + math.log(total),
        "probs": probs,
        "reward_mean": mean,
        "reward_std": 0.0 if flat else scale,
        "zero_variance": flat,
    }


def _index_reports(reports: Any, bodies: Mapping[str, _Body]) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    raw = [] if reports is None else reports
    for index, report in enumerate(_items(raw, "divergence_reports", 0, MAX_SAMPLES)):
        name = f"divergence_reports[{index}]"
        _require(isinstance(report, Mapping), f"{name} must be a mapping")
        sample_id = report.get("sample_id")
        _require(isinstance(sample_id, str) and sample_id in bodies, f"{name} names an unknown sample")
        _require(sample_id not in indexed, f"divergence_reports repeats sample {sample_id!r}")
        indexed[sample_id] = report
    return indexed


def _admission_reasons(
    body: _Body, report: Mapping[str, Any] | None, flaw: str | None, mixed_limits: bool, horizon: int, partial: bool
) -> tuple[list[str], list[str]]:
    hard: list[str] = []
    soft: list[str] = []
    if _staleness(body) > horizon:
        hard.append("stale_policy")
    if _missing_logprobs(body) > 0:
        (soft if partial else hard).append("partial_logprobs" if partial else "missing_logprobs")
    if _span_leaks(body):
        hard.append("unmasked_non_agent_tokens")
    if report is None:
        soft.append("divergence_unchecked")
    elif flaw is not None:
        hard.append("report_inconsistent")
    else:
        if mixed_limits:
            hard.append("mixed_divergence_limits")
        hard.extend(reason for reason in report["reasons"] if reason in REJECT_REASONS)
        soft.extend(reason for reason in report["reasons"] if reason in GATE_SOFT_REPORT_REASONS)
    return hard, soft


def _ordered(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: row["sample_id"])


def _gate_document(rows: Sequence[dict[str, Any]], max_staleness_steps: int, allow_partial: bool) -> dict[str, Any]:
    counts = dict.fromkeys(GATE_STATUSES, 0)
    seats: dict[str, dict[str, int]] = {}
    for row in rows:
        counts[row["status"]] += 1
        seats.setdefault(row["seat_id"], dict.fromkeys(GATE_STATUSES, 0))[row["status"]] += 1
    verdict = "FAIL" if counts["fail"] else "CONDITIONAL_PASS" if counts["conditional"] else "PASS"
    gate: dict[str, Any] = {
        "counts": counts,
        "limits": {"allow_partial_logprobs": allow_partial, "max_staleness_steps": max_staleness_steps},
        "reasons": sorted({reason for row in rows for reason in row["reasons"]}),
        "sample_count": len(rows),
        "samples": list(rows),
        "seats": seats,
        "verdict": verdict,
    }
    gate["gate_sha256"] = _digest(gate, "gate_sha256")
    assert sum(counts.values()) == len(rows) >= 1, "every sample gets exactly one status"
    assert verdict in GATE_VERDICTS and (verdict == "PASS") == (not gate["reasons"]), "only a PASS has no reason"
    return gate


def evaluate_rlvr_export_gate(
    samples: Any,
    divergence_reports: Any = None,
    *,
    max_staleness_steps: int = 4,
    allow_partial_logprobs: bool = False,
) -> dict[str, Any]:
    _require(isinstance(allow_partial_logprobs, bool), "allow_partial_logprobs must be a bool")
    horizon = _integer(max_staleness_steps, "max_staleness_steps", 0, MAX_VERSION)
    bodies = [_parse_body(sample) for sample in _items(samples, "samples", 1, MAX_SAMPLES)]
    _require_unique([body.sample_id for body in bodies], "sample_id")
    by_id = {body.sample_id: body for body in bodies}
    reports = _index_reports(divergence_reports, by_id)
    flaws = {sample_id: _report_flaw(report, by_id[sample_id]) for sample_id, report in reports.items()}
    sound = [dict(reports[sample_id]["limits"]) for sample_id, flaw in flaws.items() if flaw is None]
    mixed = any(limits != sound[0] for limits in sound)
    rows: list[dict[str, Any]] = []
    for body in bodies:
        report, flaw = reports.get(body.sample_id), flaws.get(body.sample_id)
        hard, soft = _admission_reasons(body, report, flaw, mixed, horizon, allow_partial_logprobs)
        status = "fail" if hard else "conditional" if soft else "pass"
        row = {"reasons": sorted({*hard, *soft}), "report_flaw": flaw, "sample_id": body.sample_id}
        rows.append({**row, "seat_id": body.seat_id, "staleness_steps": _staleness(body), "status": status})
    return _gate_document(_ordered(rows), horizon, allow_partial_logprobs)

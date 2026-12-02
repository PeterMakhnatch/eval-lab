from __future__ import annotations

import copy
import hashlib
import json
import math
import random
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from fractions import Fraction
from functools import partial
from typing import Any

from seatcore import sampler_replay as engine
from seatcore.chain import canonical_json
from seatcore.sampler_replay import (
    SamplerReplayInputError,
    compute_sampler_divergence,
    evaluate_rlvr_export_gate,
    score_center_logits,
    validate_sample_body,
)

SEEDS = (17, 29, 43, 71, 113)
SUITE_DIGEST = "1710f90fa01f8b6d7ebe388d2208611c3c9f725cccd8b122ed52926fa67dadc8"
_SAMPLES_PER_SEED = 12
_EXPERTS = 8
_VOCAB = 50_000
Sample = dict[str, Any]
Case = tuple[Sample, Sample | None, str, list[str]]


def _route(rng: random.Random) -> list[list[Any]]:
    first, second = rng.sample(range(_EXPERTS), 2)
    weight = rng.uniform(0.5, 0.9)
    return [[first, weight], [second, 1.0 - weight]]


def _make_sample(rng: random.Random, name: str, seat: str, lag: int = 0) -> Sample:
    count = 4 * rng.randrange(3, 7)
    cut = rng.randrange(1, count - 5)
    spans = [
        {"start": cut, "end": cut + 2, "kind": rng.choice(engine.NON_AGENT_KINDS)},
        {"start": count - 2, "end": count, "kind": rng.choice(engine.NON_AGENT_KINDS)},
    ]
    tokens = [rng.randrange(_VOCAB) for _ in range(count)]
    version = rng.randrange(100)
    return {
        "sample_id": name,
        "seat_id": seat,
        "prompt_ids": [rng.randrange(_VOCAB) for _ in range(rng.randrange(1, 6))],
        "completion_ids": tokens,
        "loss_mask": [0 if cut <= index < cut + 2 or index >= count - 2 else 1 for index in range(count)],
        "rollout_logprobs": [-rng.uniform(1.25, 3.0) for _ in range(count)],
        "routed_experts": [_route(rng) for _ in range(count)],
        "sampler_support": [[token, *(_VOCAB + extra for extra in rng.sample(range(64), 3))] for token in tokens],
        "policy_version": version,
        "trainer_version": version + lag,
        "non_agent_spans": spans,
    }


def _active(sample: Sample) -> list[int]:
    return [index for index, flag in enumerate(sample["loss_mask"]) if flag == 1]


def _trainer_routes(sample: Sample, flipped: Collection[int]) -> list[list[list[Any]]]:
    routes = copy.deepcopy(sample["routed_experts"])
    for index in sorted(flipped):
        taken = {pair[0] for pair in routes[index]}
        routes[index][0][0] = min(set(range(_EXPERTS)) - taken)
    return routes


def _scramble(rng: random.Random, sample: Sample) -> Sample:
    twin = {key: copy.deepcopy(sample[key]) for key in list(sample)[::-1]}
    rng.shuffle(twin["non_agent_spans"])
    for row in (*twin["routed_experts"], *twin["sampler_support"]):
        rng.shuffle(row)
    return twin


def _bytes(value: Any) -> str:
    return canonical_json(value)


def _seal(report: Sample) -> Sample:
    body = {key: value for key, value in report.items() if key != "report_sha256"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {**body, "report_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()}


def _replay(
    sample: Sample,
    shift: float = 0.0,
    extra: Mapping[int, float] | None = None,
    flipped: Collection[int] = (),
    max_kl: float = 0.15,
) -> Sample:
    trainer = [(value or -2.0) + shift for value in sample["rollout_logprobs"]]
    for index, delta in (extra or {}).items():
        trainer[index] += delta
    routes = _trainer_routes(sample, flipped)
    return compute_sampler_divergence(sample, trainer, trainer_experts=routes, max_kl=max_kl)


def _reference_divergence(sample: Sample, trainer: list[float], routes: Any, limits: Mapping[str, float]) -> Sample:
    rollout = sample["rollout_logprobs"]
    active = _active(sample)
    scored = [index for index in active if rollout[index] is not None]
    ratios = [math.exp(trainer[index]) / math.exp(rollout[index]) for index in scored]
    kls = [ratio - 1.0 - math.log(ratio) for ratio in ratios]
    geo = math.prod(ratios) ** (1.0 / len(ratios))
    top = limits["max_ratio"]
    flips = None
    if routes is not None:
        before = [{pair[0] for pair in sample["routed_experts"][index]} for index in active]
        after = [{pair[0] for pair in routes[index]} for index in active]
        flips = sum(1 for old, new in zip(before, after, strict=True) if old != new)
    hits = {
        "expert_flip_exceeded": flips is not None
        and Fraction(flips, len(active)) > Fraction(limits["max_expert_flip_rate"]),
        "expert_routing_unverified": routes is None,
        "kl_exceeded": sum(kls) / len(kls) > limits["max_kl"],
        "partial_logprobs": len(scored) < len(active),
        "sequence_ratio_exceeded": not 1.0 / top <= geo <= top,
        "token_ratio_breach": any(ratio > top or ratio < 1.0 / top for ratio in ratios),
    }
    reasons = sorted(name for name, hit in hits.items() if hit)
    rejects = {"expert_flip_exceeded", "kl_exceeded", "sequence_ratio_exceeded"} & set(reasons)
    return {
        "active_tokens": len(active),
        "scored_tokens": len(scored),
        "kl_mean": sum(kls) / len(kls),
        "kl_max": max(kls),
        "ratio_mean": sum(ratios) / len(ratios),
        "ratio_max": max(ratios),
        "ratio_min": min(ratios),
        "ratio_geo_mean": geo,
        "ess": sum(ratios) ** 2 / sum(ratio * ratio for ratio in ratios),
        "ratio_breaches": sum(1 for ratio in ratios if ratio > top or ratio < 1.0 / top),
        "expert_flip_tokens": flips,
        "expert_flip_rate": None if flips is None else float(Fraction(flips, len(active))),
        "reasons": reasons,
        "verdict": "reject" if rejects else "warn" if reasons else "ok",
    }


def _match(report: Sample, expected: Sample) -> None:
    for key, value in expected.items():
        if isinstance(value, float):
            close = math.isclose(report[key], value, rel_tol=1e-9, abs_tol=1e-12)
            assert close, f"differential: {key} must match the reference"
        else:
            assert report[key] == value, f"differential: {key} must match the reference"
    assert report["kl_mean"] >= 0.0 and report["kl_max"] >= 0.0, "differential: KL is never negative"
    assert 1.0 <= report["ess"] <= report["scored_tokens"], "differential: ESS stays in [1, N]"


def _differential(rng: random.Random) -> Sample:
    rows: list[list[Any]] = []
    for index in range(_SAMPLES_PER_SEED):
        sample = _make_sample(rng, f"d{index}-{rng.randrange(1000):03d}", f"seat-{index % 3}")
        active = _active(sample)
        if index % 3 == 0:
            for hole in rng.sample(active, 2):
                sample["rollout_logprobs"][hole] = None
        spread = rng.choice((0.05, 0.4, 1.2))
        trainer = [(value or -2.0) + rng.uniform(-spread, spread) for value in sample["rollout_logprobs"]]
        masked = sample["non_agent_spans"][0]["start"]
        flipped = {masked, *rng.sample(active, rng.randrange(len(active) // 2))}
        routes = _trainer_routes(sample, flipped) if index % 4 else None
        limits = {
            "max_kl": rng.choice((0.05, 0.15, 0.5)),
            "max_ratio": rng.choice((1.5, 2.0, 4.0)),
            "max_expert_flip_rate": rng.choice((0.125, 0.25, 0.5)),
        }
        report = compute_sampler_divergence(sample, trainer, trainer_experts=routes, **limits)
        _match(report, _reference_divergence(sample, trainer, routes, limits))
        assert _seal(report) == report, "differential: the digest is the sha256 of the canonical report"
        assert json.loads(_bytes(report)) == report, "differential: a report survives a JSON round trip"
        twin_routes = None if routes is None else [pairs[::-1] for pairs in routes]
        twin = compute_sampler_divergence(_scramble(rng, sample), tuple(trainer), trainer_experts=twin_routes, **limits)
        assert _bytes(twin) == _bytes(report), "differential: report bytes must ignore input order"
        summary = validate_sample_body(sample)
        counted = [summary["active_tokens"], summary["missing_logprobs"], summary["unmasked_non_agent_tokens"]]
        expected = [len(active), len(active) - report["scored_tokens"], 0]
        assert counted == expected and summary["ok"] == (index % 3 != 0), "differential: the summary counts tokens"
        rows.append([report["verdict"], report["reasons"], report["scored_tokens"], report["ratio_breaches"]])
    return {"reports": rows}


def _ladder(rng: random.Random) -> Sample:
    sample = _make_sample(rng, f"l{rng.randrange(1000):03d}", "seat-l")
    active = _active(sample)
    exact = _replay(sample)
    assert exact["verdict"] == "ok" and exact["reasons"] == [], "ladder: an exact replay is ok"
    assert exact["kl_mean"] == 0.0 and exact["ess"] == len(active), "ladder: an exact replay has zero KL and full ESS"
    spike = _replay(sample, extra={active[0]: math.log(3.0)})
    assert spike["verdict"] == "warn" and spike["reasons"] == ["token_ratio_breach"], "ladder: 1 outlier token warns"
    assert spike["ratio_breaches"] == 1 and spike["ess"] < len(active), "ladder: 1 outlier token is 1 breach"
    drift = _replay(sample, shift=1.0)
    expected = ["kl_exceeded", "sequence_ratio_exceeded", "token_ratio_breach"]
    assert drift["verdict"] == "reject" and drift["reasons"] == expected, "ladder: a uniform shift is rejected"
    full = math.isclose(drift["ess"], len(active), rel_tol=1e-9)
    assert full and drift["ratio_breaches"] == len(active), "ladder: a uniform shift keeps ESS full"
    quarter = active[: len(active) // 4]
    edge = _replay(sample, flipped=quarter)
    assert edge["verdict"] == "ok" and edge["expert_flip_rate"] == 0.25, "ladder: a flip rate at the limit passes"
    over = _replay(sample, flipped=[*quarter, active[-1]])
    assert over["verdict"] == "reject" and over["reasons"] == ["expert_flip_exceeded"], "ladder: routing flips reject"
    blind = compute_sampler_divergence(sample, list(sample["rollout_logprobs"]))
    unverified = blind["reasons"] == ["expert_routing_unverified"] and blind["expert_flip_rate"] is None
    assert blind["verdict"] == "warn" and unverified, "ladder: routing with no trainer replay warns"
    holes = copy.deepcopy(sample)
    holes["rollout_logprobs"][active[1]] = None
    partial_report = _replay(holes)
    scored = partial_report["scored_tokens"] == len(active) - 1
    assert partial_report["reasons"] == ["partial_logprobs"] and scored, "ladder: a missing logprob warns"
    return {"active": len(active), "verdicts": [exact["verdict"], spike["verdict"], drift["verdict"], over["verdict"]]}


_HOSTILE_FIELDS: tuple[tuple[str, str, Callable[[Any], Any]], ...] = (
    ("nan-logprob", "rollout_logprobs", lambda row: [math.nan, *row[1:]]),
    ("inf-logprob", "rollout_logprobs", lambda row: [-math.inf, *row[1:]]),
    ("positive-logprob", "rollout_logprobs", lambda row: [0.25, *row[1:]]),
    ("bool-logprob", "rollout_logprobs", lambda row: [False, *row[1:]]),
    ("text-logprob", "rollout_logprobs", lambda row: ["-0.5", *row[1:]]),
    ("logprob-length-drift", "rollout_logprobs", lambda row: row[:-1]),
    ("bool-token", "completion_ids", lambda row: [True, *row[1:]]),
    ("float-token", "completion_ids", lambda row: [1.0, *row[1:]]),
    ("negative-prompt-token", "prompt_ids", lambda row: [-1, *row]),
    ("bool-mask", "loss_mask", lambda row: [True, *row[1:]]),
    ("mask-out-of-range", "loss_mask", lambda row: [2, *row[1:]]),
    ("mask-length-drift", "loss_mask", lambda row: [*row, 1]),
    ("negative-span", "non_agent_spans", lambda rows: [{**rows[0], "start": -1}]),
    ("span-out-of-bounds", "non_agent_spans", lambda rows: [{**rows[0], "end": 10_000}]),
    ("empty-span", "non_agent_spans", lambda rows: [{**rows[0], "end": rows[0]["start"]}]),
    ("bool-span", "non_agent_spans", lambda rows: [{**rows[0], "start": False}]),
    ("unknown-span-kind", "non_agent_spans", lambda rows: [{**rows[0], "kind": "agent"}]),
    ("overlapping-spans", "non_agent_spans", lambda rows: [rows[0], rows[0]]),
    ("expert-weight-drift", "routed_experts", lambda rows: [[[0, 0.5], [1, 0.4]], *rows[1:]]),
    ("expert-weight-nan", "routed_experts", lambda rows: [[[0, math.nan], [1, 0.5]], *rows[1:]]),
    ("expert-weight-negative", "routed_experts", lambda rows: [[[0, 1.5], [1, -0.5]], *rows[1:]]),
    ("duplicate-expert", "routed_experts", lambda rows: [[[3, 0.5], [3, 0.5]], *rows[1:]]),
    ("negative-expert", "routed_experts", lambda rows: [[[-1, 0.5], [3, 0.5]], *rows[1:]]),
    ("bool-expert", "routed_experts", lambda rows: [[[True, 0.5], [3, 0.5]], *rows[1:]]),
    ("expert-top-k-drift", "routed_experts", lambda rows: [[[3, 1.0]], *rows[1:]]),
    ("expert-length-drift", "routed_experts", lambda rows: rows[1:]),
    ("support-misses-sample", "sampler_support", lambda rows: [rows[0][1:], *rows[1:]]),
    ("duplicate-support", "sampler_support", lambda rows: [[rows[0][0], rows[0][0]], *rows[1:]]),
    ("bool-version", "policy_version", lambda value: True),
    ("policy-ahead-of-trainer", "policy_version", lambda value: value + 1000),
    ("empty-sample-id", "sample_id", lambda value: ""),
    ("non-string-seat", "seat_id", lambda value: 7),
    ("unknown-field", "loss_masks", lambda value: [1]),
)


def _rejected(name: str, call: Callable[[], Any]) -> str:
    try:
        call()
    except SamplerReplayInputError as error:
        assert str(error), f"hostile {name}: the rejection must say why"
        return name
    raise AssertionError(f"hostile {name}: must be rejected")


def _hostile(rng: random.Random) -> Sample:
    sample = _make_sample(rng, f"h{rng.randrange(1000):03d}", "seat-h")
    trainer = list(sample["rollout_logprobs"])
    report = _replay(sample)
    bare = {key: value for key, value in sample.items() if key != "routed_experts"}
    narrow = [[[0, 1.0]]] * len(trainer)
    flag: Any = 1
    diverge, gate, center = compute_sampler_divergence, evaluate_rlvr_export_gate, score_center_logits
    calls: tuple[tuple[str, Callable[[], Any]], ...] = (
        ("non-mapping-sample", lambda: validate_sample_body([sample])),
        ("missing-field", lambda: validate_sample_body({key: sample[key] for key in sample if key != "seat_id"})),
        ("trainer-nan", lambda: diverge(sample, [math.nan, *trainer[1:]])),
        ("trainer-positive", lambda: diverge(sample, [0.5, *trainer[1:]])),
        ("trainer-bool", lambda: diverge(sample, [False, *trainer[1:]])),
        ("trainer-length-drift", lambda: diverge(sample, trainer[:-1])),
        ("nan-max-kl", lambda: diverge(sample, trainer, max_kl=math.nan)),
        ("unit-max-ratio", lambda: diverge(sample, trainer, max_ratio=1.0)),
        ("bool-flip-rate", lambda: diverge(sample, trainer, max_expert_flip_rate=True)),
        ("trainer-experts-without-routing", lambda: diverge(bare, trainer, trainer_experts=sample["routed_experts"])),
        ("trainer-experts-top-k-drift", lambda: diverge(sample, trainer, trainer_experts=narrow)),
        ("no-scored-token", lambda: diverge({**sample, "rollout_logprobs": None}, trainer)),
        ("duplicate-sample-id", lambda: gate([sample, dict(sample)])),
        ("empty-batch", lambda: gate([])),
        ("unknown-report", lambda: gate([sample], [{**report, "sample_id": "ghost"}])),
        ("duplicate-report", lambda: gate([sample], [report, report])),
        ("bool-staleness", lambda: gate([sample], max_staleness_steps=True)),
        ("int-partial-flag", lambda: gate([sample], allow_partial_logprobs=flag)),
        ("nan-logit", lambda: center([0.0, math.nan], group_rewards=[1.0, 2.0])),
        ("inf-reward", lambda: center([0.0, 1.0], group_rewards=[1.0, math.inf])),
        ("bool-reward", lambda: center([0.0, 1.0], group_rewards=[True, 2.0])),
        ("empty-logits", lambda: center([], group_rewards=[1.0])),
        ("empty-group", lambda: center([0.0], group_rewards=[])),
    )
    names: list[str] = []
    for name, field, change in _HOSTILE_FIELDS:
        hostile = {**sample, field: change(copy.deepcopy(sample.get(field)))}
        names.append(_rejected(name, partial(validate_sample_body, hostile)))
    names.extend(_rejected(name, call) for name, call in calls)
    assert validate_sample_body(sample)["ok"] is True, "hostile: the untouched sample stays valid"
    return {"rejected": names}


def _close_rows(found: list[float], expected: list[float]) -> bool:
    pairs = zip(found, expected, strict=True)
    return all(math.isclose(got, want, rel_tol=1e-9, abs_tol=1e-9) for got, want in pairs)


def _centering(rng: random.Random) -> Sample:
    width, size = rng.randrange(2, 9), rng.randrange(2, 8)
    logits = [rng.uniform(-6.0, 6.0) for _ in range(width)]
    rewards = [7.0, *(float(rng.randrange(-5, 6)) for _ in range(size - 1))]
    result = score_center_logits(logits, group_rewards=rewards)
    weights = [math.exp(value) for value in logits]
    probs = [weight / sum(weights) for weight in weights]
    baseline = sum(prob * value for prob, value in zip(probs, logits, strict=True))
    assert _close_rows(result["probs"], probs), "centering: probabilities are the support softmax"
    centered = _close_rows(result["centered_logits"], [value - baseline for value in logits])
    assert centered, "centering: logits are centered on their support expectation"
    residual = sum(prob * value for prob, value in zip(probs, result["centered_logits"], strict=True))
    assert abs(residual) <= 1e-9, "centering: the centered score has zero mean under the support"
    assert math.isclose(result["log_partition"], math.log(sum(weights)), abs_tol=1e-9), "centering: log partition"
    moved = score_center_logits([value + 40.0 for value in logits], group_rewards=rewards)
    assert _close_rows(moved["centered_logits"], result["centered_logits"]), "centering: a logit shift changes nothing"
    mean = sum(Fraction(reward) for reward in rewards) / size
    scale = math.sqrt(sum((Fraction(reward) - mean) ** 2 for reward in rewards) / size)
    scores = [float(Fraction(reward) - mean) / scale for reward in rewards]
    assert _close_rows(result["advantages"], scores), "centering: advantages are group z-scores"
    assert result["zero_variance"] is False and abs(sum(result["advantages"])) <= 1e-9, "centering: zero mean"
    order = list(range(size))
    rng.shuffle(order)
    twin = score_center_logits(logits[::-1], group_rewards=[rewards[index] for index in order])
    unshuffled = [twin["advantages"][order.index(index)] for index in range(size)]
    stable = twin["centered_logits"][::-1] == result["centered_logits"] and unshuffled == result["advantages"]
    assert stable, "centering: outputs follow the input order exactly"
    flats = ([rewards[0]] * size, [rewards[0]], [0.1 + 0.2, 0.3, 0.3], [0.0, 0.0])
    for flat in flats:
        still = score_center_logits(logits, group_rewards=flat)
        guarded = still["zero_variance"] is True and still["advantages"] == [0.0] * len(flat)
        assert guarded and still["reward_std"] == 0.0, "centering: a flat group gets 0.0 advantages"
    return {"width": width, "size": size, "flat_groups": len(flats)}


def _gate_cases(rng: random.Random, tag: str) -> list[Case]:
    cases: list[Case] = []
    sample = _make_sample(rng, f"{tag}-edge", "seat-a", lag=4)
    cases.append((sample, _replay(sample, shift=-0.01), "pass", []))
    sample = _make_sample(rng, f"{tag}-blind", "seat-b")
    cases.append((sample, None, "conditional", ["divergence_unchecked"]))
    sample = _make_sample(rng, f"{tag}-spike", "seat-c")
    cases.append((sample, _replay(sample, extra={0: math.log(3.0)}), "conditional", ["token_ratio_breach"]))
    sample = _make_sample(rng, f"{tag}-stale", "seat-a", lag=5)
    assert validate_sample_body(sample)["staleness_steps"] == 5, "gate: the summary reports staleness"
    cases.append((sample, _replay(sample), "fail", ["stale_policy"]))
    sample = _make_sample(rng, f"{tag}-leak", "seat-b")
    sample["loss_mask"][sample["non_agent_spans"][0]["start"]] = 1
    leak = validate_sample_body(sample)
    named = leak["issues"] == ["unmasked_non_agent_tokens"] and leak["unmasked_non_agent_tokens"] == 1
    assert named and not leak["ok"], "gate: the summary names the unmasked token"
    cases.append((sample, _replay(sample), "fail", ["unmasked_non_agent_tokens"]))
    sample = _make_sample(rng, f"{tag}-holes", "seat-c")
    sample["rollout_logprobs"][0] = None
    cases.append((sample, _replay(sample), "fail", ["missing_logprobs"]))
    sample = _make_sample(rng, f"{tag}-drift", "seat-a")
    reasons = ["kl_exceeded", "sequence_ratio_exceeded", "token_ratio_breach"]
    cases.append((sample, _replay(sample, shift=1.0), "fail", reasons))
    return cases


def _tampered_cases(rng: random.Random, tag: str) -> list[Case]:
    forged: list[tuple[Sample, Sample]] = []
    sample = _make_sample(rng, f"{tag}-forged-verdict", "seat-a")
    forged.append((sample, {**_replay(sample, shift=1.0), "verdict": "ok", "reasons": []}))
    sample = _make_sample(rng, f"{tag}-resealed-verdict", "seat-b")
    forged.append((sample, _seal({**_replay(sample, shift=1.0), "verdict": "ok", "reasons": []})))
    sample = _make_sample(rng, f"{tag}-resealed-kl", "seat-c")
    swing = {index: 0.9 if rank % 2 else -0.9 for rank, index in enumerate(_active(sample))}
    honest = _replay(sample, extra=swing)
    assert honest["reasons"] == ["kl_exceeded", "token_ratio_breach"], "gate: a symmetric swing breaks only KL"
    forged.append((sample, _seal({**honest, "kl_mean": 0.1, "reasons": ["token_ratio_breach"], "verdict": "warn"})))
    sample = _make_sample(rng, f"{tag}-resealed-ess", "seat-a")
    forged.append((sample, _seal({**_replay(sample, extra={0: math.log(3.0)}), "ess": 1.0})))
    sample = _make_sample(rng, f"{tag}-foreign-report", "seat-b")
    donor = _make_sample(rng, f"{tag}-donor", "seat-c")
    forged.append((sample, _seal({**_replay(donor), "sample_id": sample["sample_id"]})))
    sample = _make_sample(rng, f"{tag}-bool-count", "seat-c")
    forged.append((sample, _seal({**_replay(sample), "ratio_breaches": False})))
    return [(sample, report, "fail", ["report_inconsistent"]) for sample, report in forged]


def _gate_ladder(rng: random.Random, tag: str, cases: list[Case]) -> list[str]:
    edge, edge_report = cases[0][0], cases[0][1]
    fresh = _make_sample(rng, f"{tag}-fresh", "seat-b")
    clean = evaluate_rlvr_export_gate([edge, fresh], [edge_report, _replay(fresh)])
    assert clean["verdict"] == "PASS" and clean["reasons"] == [], "gate: verified fresh samples pass"
    kept = [case for case in cases if case[2] != "fail"]
    soft = evaluate_rlvr_export_gate([case[0] for case in kept], [case[1] for case in kept if case[1] is not None])
    assert soft["verdict"] == "CONDITIONAL_PASS" and soft["counts"]["fail"] == 0, "gate: warnings are conditional"
    strict = evaluate_rlvr_export_gate([edge], [edge_report], max_staleness_steps=3)
    assert strict["verdict"] == "FAIL" and strict["reasons"] == ["stale_policy"], "gate: staleness obeys its limit"
    loose = evaluate_rlvr_export_gate([edge, fresh], [edge_report, _replay(fresh, max_kl=0.5)])
    mixed = loose["verdict"] == "FAIL" and loose["reasons"] == ["mixed_divergence_limits"]
    assert mixed, "gate: reports under different limits cannot share an export"
    return [clean["verdict"], soft["verdict"], strict["verdict"], loose["verdict"]]


def _export_gate(rng: random.Random) -> Sample:
    tag = f"g{rng.randrange(1000):03d}"
    cases = [*_gate_cases(rng, tag), *_tampered_cases(rng, tag)]
    samples = [case[0] for case in cases]
    reports = [case[1] for case in cases if case[1] is not None]
    expected = {case[0]["sample_id"]: [case[2], case[3]] for case in cases}
    gate = evaluate_rlvr_export_gate(samples, reports)
    found = {row["sample_id"]: [row["status"], row["reasons"]] for row in gate["samples"]}
    assert found == expected, "gate: every sample gets its by-construction status and reasons"
    assert [row["sample_id"] for row in gate["samples"]] == sorted(expected), "gate: rows are sorted by sample id"
    tally = Counter(case[2] for case in cases)
    counted = gate["counts"] == {status: tally[status] for status in ("conditional", "fail", "pass")}
    assert gate["verdict"] == "FAIL" and counted, "gate: counts match the constructed batch"
    seat_tally = Counter((case[0]["seat_id"], case[2]) for case in cases)
    by_seat = all(gate["seats"][seat][status] == count for (seat, status), count in seat_tally.items())
    assert by_seat and len(gate["seats"]) == 3, "gate: every seat gets its own tally"
    twin = evaluate_rlvr_export_gate([_scramble(rng, sample) for sample in samples[::-1]], reports[::-1])
    assert _bytes(twin) == _bytes(gate), "gate: bytes must ignore batch order"
    wire = json.loads(_bytes([samples, reports]))
    assert _bytes(evaluate_rlvr_export_gate(*wire)) == _bytes(gate), "gate: a JSON round trip changes nothing"
    lenient = evaluate_rlvr_export_gate(samples, reports, allow_partial_logprobs=True)
    holes = next(row for row in lenient["samples"] if row["sample_id"] == f"{tag}-holes")
    allowed = [holes["status"], holes["reasons"]] == ["conditional", ["partial_logprobs"]]
    assert allowed, "gate: allowed partial logprobs are conditional"
    return {"rows": found, "counts": gate["counts"], "ladder": _gate_ladder(rng, tag, cases)}


_SCENARIOS: tuple[tuple[str, Callable[[random.Random], Sample]], ...] = (
    ("differential", _differential),
    ("ladder", _ladder),
    ("hostile", _hostile),
    ("centering", _centering),
    ("export-gate", _export_gate),
)


def _run_scenarios(seed: int) -> Sample:
    return {name: scenario(random.Random(f"{seed}:{name}")) for name, scenario in _SCENARIOS}


def _pass_non_finite(original: Any, value: Any, name: str, low: float, high: float) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return value
    return original(value, name, low, high)


def _clamp_logprobs(original: Any, value: Any, name: str, count: int) -> Any:
    if not isinstance(value, list):
        return original(value, name, count)
    return original([min(entry, 0.0) if isinstance(entry, float) else entry for entry in value], name, count)


_MUTANTS: tuple[tuple[str, str, Callable[..., Any]], ...] = (
    ("accept-non-finite", "_number", _pass_non_finite),
    (
        "accept-bool-as-int",
        "_integer",
        lambda original, value, name, low, high: original(
            int(value) if isinstance(value, bool) else value, name, low, high
        ),
    ),
    ("clamp-positive-logprob", "_logprob_row", _clamp_logprobs),
    ("accept-weight-drift", "_check_weight_sum", lambda original, weights, name: None),
    ("accept-duplicates", "_require_unique", lambda original, values, name: None),
    ("naive-kl-estimator", "_k3", lambda original, delta: -delta),
    ("ess-ignores-weights", "_ess", lambda original, deltas: float(len(deltas))),
    (
        "flips-ignore-loss-mask",
        "_flip_count",
        lambda original, rollout, trainer, mask: original(rollout, trainer, (1,) * len(mask)),
    ),
    ("never-reject", "_verdict", lambda original, reasons: original(reasons).replace("reject", "warn")),
    ("ignore-unmasked-spans", "_span_leaks", lambda original, body: []),
    ("ignore-staleness", "_staleness", lambda original, body: 0),
    ("staleness-off-by-one", "_staleness", lambda original, body: original(body) + 1),
    ("ignore-missing-logprobs", "_missing_logprobs", lambda original, body: 0),
    ("trust-tampered-report", "_report_flaw", lambda original, report, body: None),
    ("uniform-score-baseline", "_baseline", lambda original, row, probs: math.fsum(row) / len(row)),
    ("divide-by-noise-variance", "_is_flat", lambda original, rewards, scale: scale == 0.0),
    ("input-order-gate-rows", "_ordered", lambda original, rows: list(rows)),
)


def _kill_reason(seed: int, name: str, attribute: str, mutant: Callable[..., Any]) -> str:
    original = getattr(engine, attribute)
    setattr(engine, attribute, partial(mutant, original))
    try:
        _run_scenarios(seed)
    except AssertionError as error:
        return f"AssertionError: {error}"
    except (ArithmeticError, LookupError, TypeError, ValueError) as error:
        return type(error).__name__
    finally:
        setattr(engine, attribute, original)
    raise AssertionError(f"mutant {name} survived seed {seed}")


def check_sampler_replay_suite() -> None:
    assert len(_MUTANTS) >= 10 and len({name for name, _, _ in _MUTANTS}) == len(_MUTANTS)
    suite: list[Sample] = []
    for seed in SEEDS:
        scenarios = _run_scenarios(seed)
        kills = {name: _kill_reason(seed, name, attribute, mutant) for name, attribute, mutant in _MUTANTS}
        assert all(kills.values()), f"seed {seed}: every kill must name the check that caught it"
        assert scenarios == _run_scenarios(seed), f"seed {seed}: replay must be deterministic after the mutants"
        suite.append({"seed": seed, "scenarios": scenarios, "kills": kills})
    digest = hashlib.sha256(_bytes(suite).encode("utf-8")).hexdigest()
    assert digest == SUITE_DIGEST, f"sampler replay suite digest drifted: {digest}"

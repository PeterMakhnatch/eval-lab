from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from fractions import Fraction
from functools import partial
from random import Random
from typing import Any
from unittest.mock import patch

from muster import calibration
from muster.calibration import DEFLATION, INFLATION, BatchScore, LabeledVerdict, Verdict
from muster.sim_fixture import Run
from seatcore.chain import is_sha256_hex

EPS = 1e-9
KINDS = ("balanced", "extreme", "noisy", "inflated", "inverted")
DRIFTS = ("stable", "step", "ramp", "spike")
MUTANTS: dict[str, tuple[str, str, Callable[..., Any]]] = {
    "youden-check-disabled": ("calibration/inverted", "_degenerate", lambda youden, floor: False),
    "rogan-gladen-unclipped": ("calibration/clipping", "_clip_unit", lambda value: value),
    "marginals-asymmetric": ("agreement/symmetry", "_marginals", lambda table: (Fraction(table[2] + table[3], sum(table)),) * 2),
    "duplicate-guard-skipped": ("validation/duplicates", "_reject_duplicates", lambda name, rows: None),
    "cusum-trigger-suppressed": ("drift/trigger", "_crossed", lambda statistic, limit: False),
    "nan-accepted": ("validation/non-finite", "_is_finite", lambda value: True),
    "bool-accepted": ("validation/bool-number", "_is_number", lambda value: isinstance(value, int | float)),
    "bias-sign-flipped": ("agreement/direction", "_signed_bias", lambda gained, lost, total: (lost - gained) / total),
    "alignment-guard-skipped": ("validation/misaligned", "_require_aligned", lambda *names: None),
}
PINNED_DIGESTS = {
    "calibrate": "3b70a569ea72d3863b4e48436da51c7730325ede2aba648c117e38203d1416f6",
    "agreement": "4b99052d3381382f03222e2d06c786440cdb477803e9e6cc39ce6afdad271d0c",
    "drift": "0d483f467e19800d054de2e0b0d1611d0d9596a680cdac2ffb4ad976036ecd13",
}
_NOT_NUMBERS: tuple[Any, ...] = (False, True, "0.5", None, [0.5], Fraction(1, 2))
_NON_FINITE = (float("nan"), float("inf"), float("-inf"))
_TRIGGER_KEYS = ("trigger_step", "trigger_batch", "direction", "onset_step", "kind")
Cells = tuple[int, int, int, int]
Build = Callable[[Any], Callable[[], Any]]


def _need(run: Run, step: str, invariant: str, holds: bool, *evidence: Any) -> None:
    run.require(step, invariant, bool(holds), "" if holds else str(evidence))


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, float) and isinstance(right, float):
        return abs(left - right) <= EPS
    return type(left) is type(right) and left == right


def _ids(tag: str, count: int) -> list[str]:
    assert 1 <= count <= 100_000
    return [f"{tag}-{index:05d}" for index in range(count)]


def _labeled(rng: Random, tp: int, fp: int, tn: int, fn: int) -> list[LabeledVerdict]:
    pairs = [(True, True)] * tp + [(False, True)] * fp + [(False, False)] * tn + [(True, False)] * fn
    rng.shuffle(pairs)
    return [(trial, gold, judge) for trial, (gold, judge) in zip(_ids("cal", len(pairs)), pairs, strict=True)]


def _verdicts(rng: Random, passes: int, fails: int) -> list[Verdict]:
    values = [True] * passes + [False] * fails
    rng.shuffle(values)
    return list(zip(_ids("prod", len(values)), values, strict=True))


def _raters(rng: Random, cells: Cells) -> tuple[list[Verdict], list[Verdict]]:
    both, lost, gained, neither = cells
    pairs = [(True, True)] * both + [(True, False)] * lost + [(False, True)] * gained + [(False, False)] * neither
    rng.shuffle(pairs)
    first = [(trial, pair[0]) for trial, pair in zip(_ids("trial", len(pairs)), pairs, strict=True)]
    second = [(trial, pair[1]) for (trial, _), pair in zip(first, pairs, strict=True)]
    rng.shuffle(second)
    return first, second


def _batches(scores: Sequence[float]) -> list[BatchScore]:
    return [(f"batch-{index:04d}", score) for index, score in enumerate(scores)]


def _flip(rows: Sequence[Verdict]) -> list[Verdict]:
    return [(trial, not verdict) for trial, verdict in rows]


def _judge(kind: str, rng: Random) -> Cells:
    positives, negatives = rng.randint(20, 60), rng.randint(20, 60)
    if kind == "extreme":
        rare, common = rng.randint(2, 4), rng.randint(90, 160)
        positives, negatives = (rare, common) if rng.random() < 0.5 else (common, rare)
    misses: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
        "balanced": ((0, positives // 3), (0, negatives // 3)),
        "extreme": ((0, positives // 10), (0, negatives // 10)),
        "noisy": ((0, positives), (0, negatives)),
        "inflated": ((0, 0), (negatives // 4, negatives // 2)),
        "inverted": ((positives - positives // 4, positives), (negatives - negatives // 4, negatives)),
    }
    fn, fp = rng.randint(*misses[kind][0]), rng.randint(*misses[kind][1])
    return positives - fn, fp, negatives - fp, fn


def _reference(labeled: Sequence[LabeledVerdict], production: Sequence[Verdict], floor: float) -> dict[str, Any]:
    tp = sum(gold and judge for _, gold, judge in labeled)
    fp = sum(judge and not gold for _, gold, judge in labeled)
    fn = sum(gold and not judge for _, gold, judge in labeled)
    tn = len(labeled) - tp - fp - fn
    positives, negatives = tp + fn, tn + fp
    youden = Fraction(tp * tn - fp * fn, positives * negatives)
    raw = sum(judge for _, judge in production) / len(production)
    degenerate = youden <= Fraction(floor)
    return {
        "tp": tp, "fp": fp, "tn": tn, "fn": fn, "labeled": len(labeled), "production": len(production),
        "tpr": tp / positives, "tnr": tn / negatives, "youden_j": float(youden), "raw_pass_rate": raw,
        "degenerate_judge": degenerate, "inverted_judge": tp * tn < fp * fn,
        "calibrated_pass_rate": None if degenerate else min(1.0, max(0.0, (raw - fp / negatives) / (tp / positives - fp / negatives))),
    }


def _check_interval(run: Run, step: str, report: dict[str, Any]) -> None:
    estimate, interval, unclipped = (report[key] for key in ("calibrated_pass_rate", "wilson_interval", "unclipped_pass_rate"))
    if report["degenerate_judge"]:
        holds = estimate is None and interval is None and unclipped is None and not report["clipped"]
        _need(run, step, "degenerate-judge-has-no-estimate", holds, report)
        return
    _need(run, step, "estimate-is-clipped-and-inside-interval", (
        0.0 <= interval[0] <= estimate <= interval[1] <= 1.0
        and estimate == min(1.0, max(0.0, unclipped))
        and report["clipped"] == (not 0.0 <= unclipped <= 1.0)
    ), report)
    rate, total, critical = report["raw_pass_rate"], report["production"], report["z"]
    for endpoint in interval:
        if 0.0 < endpoint < 1.0:
            root = 1.0 - report["tnr"] + report["youden_j"] * endpoint
            residual = (rate - root) ** 2 - critical * critical * root * (1.0 - root) / total
            _need(run, step, "wilson-endpoint-solves-score-equation", abs(residual) <= EPS, residual, report)


def _check_report(
    run: Run, step: str, labeled: list[LabeledVerdict], production: list[Verdict], floor: float, rng: Random
) -> dict[str, Any]:
    report = calibration.calibrate(labeled, production, min_youden=floor)
    expected = _reference(labeled, production, floor)
    holds = all(_same(report[key], value) for key, value in expected.items())
    _need(run, step, "report-matches-independent-reference", holds, report, expected)
    _check_interval(run, step, report)
    shuffled = rng.sample(labeled, len(labeled)), rng.sample(production, len(production))
    reordered = calibration.calibrate(*shuffled, min_youden=floor)
    holds = reordered == report and is_sha256_hex(report["digest"])
    _need(run, step, "row-order-keeps-report-and-digest", holds, report, reordered)
    mirror = [(trial, not gold, not judge) for trial, gold, judge in labeled]
    swapped = calibration.calibrate(mirror, _flip(production), min_youden=floor)
    holds = (
        [swapped[key] for key in ("tp", "fp", "tn", "fn")] == [report[key] for key in ("tn", "fn", "tp", "fp")]
        and (swapped["tpr"], swapped["tnr"], swapped["youden_j"]) == (report["tnr"], report["tpr"], report["youden_j"])
        and (swapped["degenerate_judge"], swapped["clipped"]) == (report["degenerate_judge"], report["clipped"])
    )
    if holds and not report["degenerate_judge"]:
        mirrored = [1.0 - report["calibrated_pass_rate"], *(1.0 - bound for bound in reversed(report["wilson_interval"]))]
        holds = all(map(_same, [swapped["calibrated_pass_rate"], *swapped["wilson_interval"]], mirrored))
    _need(run, step, "label-swap-mirrors-calibration", holds, report, swapped)
    return report


def _check_exact(run: Run, kind: str, rng: Random) -> None:
    step = f"calibration/{kind}"
    tp, fp, tn, fn = _judge(kind, rng)
    scale_pass, scale_fail = rng.randint(1, 4), rng.randint(1, 4)
    true_passes, true_fails = (tp + fn) * scale_pass, (tn + fp) * scale_fail
    judge_passes = tp * scale_pass + fp * scale_fail
    production = _verdicts(rng, judge_passes, true_passes + true_fails - judge_passes)
    if kind == "noisy":
        production = _verdicts(rng, rng.randint(0, 150), rng.randint(1, 150))
    report = _check_report(run, step, _labeled(rng, tp, fp, tn, fn), production, rng.choice((0.0, 0.05, 0.2)), rng)
    truth, raw, estimate = true_passes / (true_passes + true_fails), report["raw_pass_rate"], report["calibrated_pass_rate"]
    if kind == "inverted":
        holds = report["degenerate_judge"] and report["inverted_judge"] and estimate is None
        _need(run, step, "inverted-judge-is-degenerate", holds, report)
    elif kind != "noisy":
        holds = estimate is not None and abs(estimate - truth) <= EPS and not report["clipped"]
        _need(run, step, "rogan-gladen-recovers-true-rate", holds, truth, report)
        holds = holds and (abs(raw - truth) <= EPS or abs(estimate - truth) < abs(raw - truth))
        _need(run, step, "rogan-gladen-beats-raw-rate-on-biased-judge", holds, truth, report)
        if kind == "inflated":
            _need(run, step, "inflated-judge-raw-rate-exceeds-truth", raw > truth + EPS, truth, report)


def _check_perfect(run: Run, step: str, rng: Random) -> None:
    positives, negatives, passes = rng.randint(1, 40), rng.randint(1, 40), rng.randint(0, 60)
    production = _verdicts(rng, passes, rng.randint(1, 60))
    report = calibration.calibrate(_labeled(rng, positives, 0, negatives, 0), production)
    raw = report["raw_pass_rate"]
    _need(run, step, "perfect-judge-keeps-raw-rate", (
        (report["tp"], report["fp"], report["tn"], report["fn"]) == (positives, 0, negatives, 0)
        and report["tpr"] == report["tnr"] == report["youden_j"] == 1.0
        and not report["degenerate_judge"] and not report["inverted_judge"] and not report["clipped"]
        and report["calibrated_pass_rate"] == report["unclipped_pass_rate"] == raw == passes / len(production)
        and report["wilson_interval"][0] <= raw <= report["wilson_interval"][1]
    ), report)
    twin = calibration.agreement(production, rng.sample(production, len(production)))
    _need(run, step, "identical-raters-agree-fully", (
        (twin["agreement"], twin["gwet_ac1"], twin["flip_rate"], twin["directional_bias"]) == (1.0, 1.0, 0.0, 0.0)
        and twin["cohen_kappa"] == (1.0 if passes else None)
        and twin["a_only_pass"] == twin["b_only_pass"] == 0
    ), twin)


def _check_inverted(run: Run, step: str, rng: Random) -> None:
    labeled = _labeled(rng, *_judge(rng.choice(("balanced", "extreme", "inflated")), rng))
    judge = partial(calibration.calibrate, production=_verdicts(rng, rng.randint(1, 50), rng.randint(1, 50)))
    honest = judge(labeled, min_youden=0.0)
    wrong = judge([(trial, gold, not verdict) for trial, gold, verdict in labeled], min_youden=0.0)
    _need(run, step, "inverted-judge-is-degenerate", (
        not honest["degenerate_judge"] and not honest["inverted_judge"]
        and wrong["degenerate_judge"] and wrong["inverted_judge"]
        and wrong["youden_j"] == -honest["youden_j"] < 0.0
        and wrong["calibrated_pass_rate"] is None and wrong["wilson_interval"] is None
    ), honest, wrong)
    half, quarter = rng.randint(1, 20), rng.randint(1, 10)
    coin = judge(_labeled(rng, half, half, half, half), min_youden=0.0)
    holds = coin["youden_j"] == 0.0 and coin["degenerate_judge"] and not coin["inverted_judge"]
    _need(run, step, "coin-flip-judge-is-degenerate", holds, coin)
    edge = _labeled(rng, 3 * quarter, quarter, 3 * quarter, quarter)
    at_floor, below_floor = judge(edge, min_youden=0.5), judge(edge, min_youden=0.25)
    _need(run, step, "youden-floor-is-inclusive", (
        at_floor["youden_j"] == 0.5 and at_floor["degenerate_judge"] and at_floor["calibrated_pass_rate"] is None
        and not below_floor["degenerate_judge"] and below_floor["calibrated_pass_rate"] is not None
    ), at_floor, below_floor)


def _check_clipping(run: Run, step: str, rng: Random) -> None:
    positives, negatives, total = 10 * rng.randint(1, 4), 10 * rng.randint(1, 4), 20 * rng.randint(1, 5)
    labeled = _labeled(rng, positives - positives // 10, negatives // 5, negatives - negatives // 5, positives // 10)
    low = calibration.calibrate(labeled, _verdicts(rng, total // 10, total - total // 10))
    high = calibration.calibrate(labeled, _verdicts(rng, total - total // 20, total // 20))
    inside = calibration.calibrate(labeled, _verdicts(rng, total * 11 // 20, total - total * 11 // 20))
    _need(run, step, "rogan-gladen-estimate-is-clipped-to-unit-interval", (
        low["clipped"] and low["calibrated_pass_rate"] == 0.0 == low["wilson_interval"][0]
        and _same(low["unclipped_pass_rate"], -1 / 7) and 0.0 <= low["wilson_interval"][1] <= 1.0
        and high["clipped"] and high["calibrated_pass_rate"] == 1.0 == high["wilson_interval"][1]
        and _same(high["unclipped_pass_rate"], 15 / 14) and 0.0 <= high["wilson_interval"][0] <= 1.0
        and not inside["clipped"] and _same(inside["calibrated_pass_rate"], 0.5)
    ), low, high, inside)


def _reference_agreement(first: Sequence[Verdict], second: Sequence[Verdict]) -> dict[str, Any]:
    other, total = dict(second), len(first)
    rate_a, rate_b = sum(verdict for _, verdict in first) / total, sum(other.values()) / total
    observed = sum(verdict == other[trial] for trial, verdict in first) / total
    cohen = rate_a * rate_b + (1.0 - rate_a) * (1.0 - rate_b)
    gwet = (rate_a + rate_b) * (1.0 - (rate_a + rate_b) / 2.0)
    return {
        "trials": total, "pass_rate_a": rate_a, "pass_rate_b": rate_b, "agreement": observed,
        "cohen_kappa": None if cohen == 1.0 else (observed - cohen) / (1.0 - cohen),
        "gwet_ac1": (observed - gwet) / (1.0 - gwet), "flip_rate": 1.0 - observed, "directional_bias": rate_b - rate_a,
    }


def _mirrored(forward: dict[str, Any], backward: dict[str, Any], swapped: tuple[str, str]) -> bool:
    same = all(forward[key] == backward[key] for key in ("trials", "agreement", "cohen_kappa", "gwet_ac1", "flip_rate"))
    crossed = (backward[swapped[0]], backward[swapped[1]]) == (forward[swapped[1]], forward[swapped[0]])
    return same and crossed and backward["directional_bias"] == -forward["directional_bias"]


def _check_raters(run: Run, step: str, cells: Cells, rng: Random) -> dict[str, Any]:
    first, second = _raters(rng, cells)
    report = calibration.agreement(first, second)
    expected = _reference_agreement(first, second)
    holds = all(_same(report[key], value) for key, value in expected.items())
    _need(run, step, "report-matches-independent-reference", holds, report, expected)
    observed, kappa = report["agreement"], report["cohen_kappa"]
    _need(run, step, "agreement-counts-and-bounds", (
        (report["both_pass"], report["a_only_pass"], report["b_only_pass"], report["both_fail"]) == cells
        and 2.0 * observed - 1.0 - EPS <= report["gwet_ac1"] <= observed + EPS
        and (kappa is None or -1.0 - EPS <= kappa <= 1.0 + EPS)
    ), report)
    reordered = calibration.agreement(rng.sample(first, len(first)), rng.sample(second, len(second)))
    holds = reordered == report and is_sha256_hex(report["digest"])
    _need(run, step, "row-order-keeps-report-and-digest", holds, report, reordered)
    backward = calibration.agreement(second, first)
    _need(run, step, "rater-swap-symmetry", _mirrored(report, backward, ("a_only_pass", "b_only_pass")), report, backward)
    flipped = calibration.agreement(_flip(first), _flip(second))
    _need(run, step, "label-swap-symmetry", _mirrored(report, flipped, ("both_pass", "both_fail")), report, flipped)
    return report


def _check_table(run: Run, kind: str, rng: Random) -> None:
    lost, common, rare = rng.randint(0, 5), rng.randint(150, 300), rng.randint(0, 2)
    tables: dict[str, Cells] = {
        "balanced": (rng.randint(20, 60), rng.randint(0, 8), rng.randint(0, 8), rng.randint(20, 60)),
        "extreme": (common, rng.randint(0, 3), rng.randint(0, 3), rare) if rng.random() < 0.5 else (rare, 0, 1, common),
        "noisy": (rng.randint(5, 40), rng.randint(5, 40), rng.randint(5, 40), rng.randint(5, 40)),
        "inflated": (rng.randint(10, 40), lost, lost + rng.randint(5, 30), rng.randint(10, 40)),
        "inverted": (0, rng.randint(1, 40), rng.randint(1, 40), 0),
    }
    report = _check_raters(run, f"agreement/{kind}", tables[kind], rng)
    if kind == "inflated":
        _need(run, f"agreement/{kind}", "inflated-rater-has-positive-bias", report["directional_bias"] > 0.0, report)
    if kind == "inverted":
        holds = (report["agreement"], report["flip_rate"]) == (0.0, 1.0) and max(report["cohen_kappa"], report["gwet_ac1"]) <= 0.0
        _need(run, f"agreement/{kind}", "inverted-rater-never-agrees", holds, report)


def _check_symmetry(run: Run, step: str, rng: Random) -> None:
    lost = rng.randint(0, 5)
    _check_raters(run, step, (rng.randint(30, 60), lost, lost + rng.randint(1, 9), rng.randint(1, 10)), rng)


def _check_direction(run: Run, step: str, rng: Random) -> None:
    both, neither, lost = rng.randint(5, 40), rng.randint(5, 40), rng.randint(0, 6)
    gained = lost + rng.randint(1, 20)
    total = both + neither + lost + gained
    report = calibration.agreement(*_raters(rng, (both, lost, gained, neither)))
    _need(run, step, "positive-bias-means-rater-b-passes-more", (
        report["directional_bias"] > 0.0
        and _same(report["directional_bias"], (gained - lost) / total)
        and _same(report["directional_bias"], report["pass_rate_b"] - report["pass_rate_a"])
        and _same(report["flip_rate"], (gained + lost) / total)
        and (report["a_only_pass"], report["b_only_pass"]) == (lost, gained)
    ), report)


def _check_prevalence(run: Run, step: str, rng: Random) -> None:
    flips = rng.randint(1, 5)
    agreeing = 2 * rng.randint(10 * flips, 30 * flips)
    observed = agreeing / (agreeing + 2 * flips)
    even = calibration.agreement(*_raters(rng, (agreeing // 2, flips, flips, agreeing // 2)))
    skewed = calibration.agreement(*_raters(rng, (agreeing, flips, flips, 0)))
    _need(run, step, "gwet-ac1-stable-while-kappa-collapses", (
        even["agreement"] == skewed["agreement"] == observed >= 0.9
        and skewed["cohen_kappa"] < 0.0 < even["cohen_kappa"]
        and 2.0 * observed - 1.0 - EPS <= even["gwet_ac1"] <= skewed["gwet_ac1"] <= observed + EPS
        and skewed["gwet_ac1"] - even["gwet_ac1"] < even["cohen_kappa"] - skewed["cohen_kappa"]
    ), even, skewed)


def _check_trigger(run: Run, step: str, rng: Random) -> None:
    start, level = rng.randint(1, 6), rng.randint(8, 56) / 64
    onset = start + rng.randint(0, 5)
    slack_units, limit_units, excess_units = rng.randint(0, 4), rng.randint(8, 24), rng.randint(1, 4)
    slack, threshold = slack_units / 64, limit_units / 64
    scan = partial(calibration.cusum, reference_batches=start, slack=slack, threshold=threshold)
    jump, tail, needed = slack + threshold + rng.randint(1, 8) / 64, [level] * rng.randint(0, 3), limit_units // excess_units + 1
    ramp = [level] * onset + [level + slack + excess_units / 64] * needed
    for sign, direction in ((1.0, INFLATION), (-1.0, DEFLATION)):
        abrupt = scan(_batches([level] * onset + [level + sign * jump, *tail]))
        holds = [abrupt[key] for key in _TRIGGER_KEYS] == [onset, f"batch-{onset:04d}", direction, onset, calibration.ABRUPT]
        _need(run, step, f"abrupt-{direction}-triggers-at-shift", holds and abrupt["triggered"], abrupt)
        signed = [level + sign * (score - level) for score in ramp]
        sustained = scan(_batches([*signed, *tail]))
        at = onset + needed - 1
        holds = [sustained[key] for key in _TRIGGER_KEYS] == [at, f"batch-{at:04d}", direction, onset, calibration.SUSTAINED]
        _need(run, step, f"sustained-{direction}-triggers-at-exact-step", holds and sustained["triggered"], sustained)
        short = scan(_batches(signed[:-1]))
        holds = not short["triggered"] and [short[key] for key in _TRIGGER_KEYS] == [None] * 5
        _need(run, step, f"{direction}-one-batch-short-does-not-trigger", holds, short)
    quiet = [level + rng.randint(-slack_units, slack_units) / 128 for _ in range(start + rng.randint(1, 20))]
    calm = scan(_batches(quiet))
    holds = not calm["triggered"] and calm["peak_high"] == calm["peak_low"] == 0.0 and calm["kind"] is None
    _need(run, step, "scores-inside-slack-never-trigger", holds, calm)


def _check_paired(run: Run, step: str, rng: Random) -> None:
    lost, few = rng.randint(0, 3), rng.randint(1, 5)
    gained = lost + rng.randint(12, 30)
    baseline, regrade = _raters(rng, (rng.randint(10, 40), lost, gained, rng.randint(10, 40)))
    rise, fall = calibration.paired_shift(baseline, regrade), calibration.paired_shift(regrade, baseline)
    _need(run, step, "discordant-z-flags-inflation-and-mirrors", (
        _same(rise["z"], (gained - lost) / math.sqrt(gained + lost))
        and (rise["direction"], rise["gained"], rise["lost"], rise["discordant"]) == (INFLATION, gained, lost, gained + lost)
        and (fall["direction"], fall["gained"], fall["lost"], fall["z"]) == (DEFLATION, lost, gained, -rise["z"])
    ), rise, fall)
    twin = calibration.paired_shift(baseline, baseline[::-1])
    mild = calibration.paired_shift(*_raters(rng, (rng.randint(10, 40), few, few + 1, rng.randint(10, 40))))
    _need(run, step, "no-flag-without-discordant-excess", (
        (twin["z"], twin["direction"], twin["discordant"]) == (None, None, 0)
        and mild["direction"] is None and 0.0 < mild["z"] < 1.0
    ), twin, mild)


def _check_audit(run: Run, step: str, rng: Random) -> None:
    level = rng.randint(16, 48) / 64
    rising, flat = _batches([level] * 3 + [level + 0.5] * 2), _batches([level] * 5)
    baseline, regrade = _raters(rng, (rng.randint(10, 30), 1, rng.randint(15, 25), rng.randint(10, 30)))
    scan = partial(calibration.cusum, reference_batches=2, slack=1 / 64, threshold=0.25)
    audit = partial(calibration.drift, reference_batches=2, slack=1 / 64, threshold=0.25)
    cases = (
        (rising, baseline, regrade, (True, INFLATION)),
        (rising, regrade, baseline, (True, calibration.CONFLICT)),
        (rising, baseline, baseline, (True, INFLATION)),
        (flat, regrade, baseline, (True, DEFLATION)),
        (flat, baseline, baseline, (False, None)),
    )
    for batches, before, after, expected in cases:
        report = audit(batches, before, after)
        parts = (report["cusum"], report["paired"]) == (scan(batches), calibration.paired_shift(before, after))
        holds = parts and (report["drift"], report["direction"]) == expected
        _need(run, step, "audit-combines-ordered-and-paired-evidence", holds, expected, report)
    report = audit(rising, baseline, regrade)
    replay = audit([*rising], rng.sample(baseline, len(baseline)), rng.sample(regrade, len(regrade)))
    _need(run, step, "replay-keeps-report-and-digest", replay == report and is_sha256_hex(report["digest"]), report, replay)
    renamed = [(rising[1][0], rising[0][1]), (rising[0][0], rising[1][1]), *rising[2:]]
    after = dict(regrade)
    agreed = next(trial for trial, verdict in baseline if after[trial] == verdict)
    turned = [[(trial, verdict != (trial == agreed)) for trial, verdict in rows] for rows in (baseline, regrade)]
    for name, other in (("batch-order", audit(renamed, baseline, regrade)), ("verdicts", audit(rising, *turned))):
        holds = other["digest"] != report["digest"] and other | {"digest": ""} == report | {"digest": ""}
        _need(run, step, f"digest-binds-{name}", holds, report, other)


def _check_pinned(run: Run, step: str, rng: Random) -> None:
    labeled = [("c0", True, True), ("c1", True, False), ("c2", False, False), ("c3", False, True), ("c4", True, True)]
    first = [("t0", True), ("t1", False), ("t2", False), ("t3", True)]
    second = [("t3", True), ("t2", True), ("t1", True), ("t0", True)]
    audit = partial(calibration.drift, reference_batches=2, slack=0.0625, threshold=0.25)
    for whole in (1, 1.0):
        observed = {
            "calibrate": calibration.calibrate(labeled, first, min_youden=0)["digest"],
            "agreement": calibration.agreement(first, second)["digest"],
            "drift": audit([("b0", 0.5), ("b1", 0.5), ("b2", 0.75), ("b3", whole)], first, second)["digest"],
        }
        _need(run, step, "digests-match-pinned-values", observed == PINNED_DIGESTS, observed)
        for rows in (labeled, first, second):
            rng.shuffle(rows)


def _rejects(run: Run, step: str, label: str, keyword: str, call: Callable[[], Any]) -> None:
    try:
        call()
    except ValueError as error:
        holds, detail = keyword in str(error), f"{label}: {error}"
    except Exception as error:
        holds, detail = False, f"{label}: {type(error).__name__}: {error}"
    else:
        holds, detail = False, f"{label}: accepted"
    _need(run, step, f"rejects-with-{keyword.replace(' ', '-')}-diagnostic", holds, detail)


def _row_probes(rng: Random) -> dict[tuple[str, str], list[Callable[[], Any]]]:
    labeled, production = _labeled(rng, 3, 1, 3, 1), _verdicts(rng, 3, 3)
    first, second = _raters(rng, (2, 1, 2, 2))
    batches = _batches([0.5, 0.5, 0.5, 0.75])
    judge, agree, pair = partial(calibration.calibrate, labeled), calibration.agreement, calibration.paired_shift
    scan = partial(calibration.cusum, reference_batches=2, slack=0.0, threshold=0.25)
    audit = partial(calibration.drift, reference_batches=2, slack=0.0, threshold=0.25)
    twin = (labeled[0][0], not labeled[0][1], labeled[0][2])
    stray = [("stray", second[0][1]), *second[1:]]
    return {
        ("validation/empty", "empty"): [
            partial(calibration.calibrate, [], production), partial(judge, []), partial(agree, [], second),
            partial(agree, first, ()), partial(pair, [], []), partial(scan, []), partial(audit, [], first, second),
        ],
        ("validation/duplicates", "duplicate"): [
            partial(calibration.calibrate, [*labeled, labeled[0]], production),
            partial(calibration.calibrate, [*labeled, twin], production), partial(judge, [*production, production[-1]]),
            partial(agree, [*first, first[0]], second), partial(agree, [*first, first[0]], [*second, second[0]]),
            partial(pair, first, [*second, second[0]]), partial(scan, [*batches, batches[1]]),
        ],
        ("validation/misaligned", "misaligned"): [
            partial(agree, first[1:], second), partial(agree, first, second[1:]), partial(agree, first, stray),
            partial(pair, stray, second), partial(pair, first, [*second, ("extra", True)]),
            partial(audit, batches, first[1:], second),
        ],
    }


def _value_probes(rng: Random) -> dict[str, list[tuple[str, Build, tuple[Any, ...]]]]:
    labeled, production, huge = _labeled(rng, 3, 1, 3, 1), _verdicts(rng, 3, 3), 10**400
    batches = _batches([0.5, 0.5, 0.5, 0.75])
    judge = partial(calibration.calibrate, labeled)
    scan = partial(calibration.cusum, batches, reference_batches=2, slack=0.0, threshold=0.25)
    numeric: tuple[Build, ...] = (
        lambda value: partial(judge, production, min_youden=value),
        lambda value: partial(judge, production, z=value),
        lambda value: partial(calibration.paired_shift, production, production, z_threshold=value),
        lambda value: partial(scan, slack=value),
        lambda value: partial(scan, threshold=value),
        lambda value: partial(scan.func, [*batches, ("odd", value)], **scan.keywords),
    )
    return {
        "validation/bool-number": [("int or float", build, _NOT_NUMBERS) for build in numeric],
        "validation/non-finite": [("finite", build, _NON_FINITE) for build in numeric],
        "validation/shape": [
            ("gold", lambda cells: partial(calibration.calibrate, _labeled(rng, *cells), production), ((3, 0, 0, 2), (0, 2, 3, 0))),
            ("verdict must be a bool", lambda value: partial(judge, [*production, ("odd", value)]), (1, 0, "yes", None, 1.0)),
            ("verdict must be a bool", lambda value: partial(calibration.calibrate, [("odd", True, value)], production), (1, None)),
            ("id must", lambda value: partial(judge, [*production, (value, True)]), ("", 7, None, b"id", "x" * 513)),
            ("row of", lambda value: partial(judge, [*production, value]), (("odd",), ("odd", True, True), "ab", None)),
            ("sequence of rows", lambda value: partial(judge, value), ("abc", None, 7, {"odd": True}, b"abc")),
            ("must be in", numeric[0], (-0.1, 1, 1.0, 1.5, -huge)),
            ("must be in", numeric[1], (0, 0.0, -1.0, 101, huge)),
            ("must be in", numeric[3], (-1 / 64, -1, huge)),
            ("must be in", numeric[4], (0, 0.0, -0.25, 1e301)),
            ("must be in", numeric[5], (huge, 1e301, -1e301)),
            ("reference_batches", lambda value: partial(scan, reference_batches=value), (0, len(batches), -1, True, 1.0, None)),
        ],
    }


def _page_hinkley(scores: Sequence[float], start: int, slack: float, threshold: float) -> tuple[int, str] | None:
    values = [Fraction(score) for score in scores]
    reference = sum(values[:start], Fraction(0)) / start
    crossings: list[tuple[int, str]] = []
    for direction, sign in ((INFLATION, 1), (DEFLATION, -1)):
        cumulative = lowest = Fraction(0)
        for step in range(start, len(values)):
            cumulative += sign * (values[step] - reference) - Fraction(slack)
            if cumulative - lowest > Fraction(threshold):
                crossings.append((step, direction))
                break
            lowest = min(lowest, cumulative)
    return min(crossings, default=None)


def _stream(kind: str, rng: Random) -> list[float]:
    count, level, noise = rng.randint(8, 40), rng.uniform(0.2, 0.8), rng.uniform(0.0, 0.05)
    change, size = rng.randrange(count), rng.choice((-1.0, 1.0)) * rng.uniform(0.05, 0.4)
    scores = []
    for gap in range(-change, count - change):
        factor = {"stable": 0.0, "step": 1.0, "ramp": (gap + 1) / 8, "spike": 4.0 * (gap == 0)}[kind]
        scores.append(level + rng.uniform(-noise, noise) + (size * factor if gap >= 0 else 0.0))
    return scores


def _check_stream(run: Run, kind: str, rng: Random) -> None:
    step, scores = f"drift/{kind}", _stream(kind, rng)
    start, slack, threshold = rng.randint(1, len(scores) - 1), rng.uniform(0.0, 0.1), rng.uniform(0.02, 0.5)
    scan = partial(calibration.cusum, reference_batches=start, slack=slack, threshold=threshold)
    report = scan(_batches(scores))
    at, onset = report["trigger_step"], report["onset_step"]
    expected = _page_hinkley(scores, start, slack, threshold)
    observed = None if at is None else (at, report["direction"])
    _need(run, step, "cusum-matches-page-hinkley-reference", observed == expected, report, expected)
    if at is None:
        holds = [report[key] for key in _TRIGGER_KEYS] == [None] * 5 and max(report["peak_high"], report["peak_low"]) <= threshold
    else:
        prefix = scan(_batches(scores[:at + 1]))
        holds = (
            start <= onset <= at < len(scores) and report["trigger_batch"] == f"batch-{at:04d}"
            and report["kind"] == (calibration.ABRUPT if onset == at else calibration.SUSTAINED)
            and [prefix[key] for key in _TRIGGER_KEYS] == [report[key] for key in _TRIGGER_KEYS]
            and (at == start or not scan(_batches(scores[:at]))["triggered"])
        )
    _need(run, step, "trigger-is-causal-and-well-formed", holds and report["triggered"] == (at is not None), report)
    mirror = scan(_batches([-score for score in scores]))
    opposite = {INFLATION: DEFLATION, DEFLATION: INFLATION, None: None}[report["direction"]]
    swapped = {"reference": -report["reference"], "direction": opposite, "peak_high": report["peak_low"], "peak_low": report["peak_high"]}
    _need(run, step, "negated-scores-mirror-direction", mirror == report | swapped, report, mirror)


_DIRECTED: tuple[tuple[str, Callable[[Run, str, Random], None]], ...] = (
    ("calibration/perfect", _check_perfect),
    ("calibration/inverted", _check_inverted),
    ("calibration/clipping", _check_clipping),
    ("agreement/symmetry", _check_symmetry),
    ("agreement/direction", _check_direction),
    ("agreement/prevalence", _check_prevalence),
    ("drift/trigger", _check_trigger),
    ("drift/paired", _check_paired),
    ("drift/audit", _check_audit),
    ("replay/pinned", _check_pinned),
)


def _directed(run: Run, rng: Random) -> None:
    for step, check in _DIRECTED:
        with run.section(step):
            check(run, step, rng)
    probes = {step: [(keyword, call) for call in calls] for (step, keyword), calls in _row_probes(rng).items()}
    for step, groups in _value_probes(rng).items():
        probes[step] = [(keyword, build(value)) for keyword, build, values in groups for value in values]
    for step, cases in probes.items():
        with run.section(step):
            for index, (keyword, call) in enumerate(cases):
                _rejects(run, step, f"probe {index}", keyword, call)


def _check_mutants(run: Run, seed: int) -> None:
    assert len(MUTANTS) >= 6
    for mutation, (step, target, replacement) in MUTANTS.items():
        scratch = Run(run.seed)
        with patch.object(calibration, target, replacement):
            _directed(scratch, Random(seed))
        caught = any(failure.step == step for failure in scratch.failures)
        _need(run, "calibration/mutants", f"{mutation}-is-caught", caught, step, len(scratch.failures))


def exercise_calibration(run: Run, rng: Random) -> None:
    with run.section("calibration"):
        seed = rng.getrandbits(64)
        _directed(run, Random(seed))
        for kind in KINDS:
            with run.section(f"calibration/{kind}"):
                _check_exact(run, kind, rng)
            with run.section(f"agreement/{kind}"):
                _check_table(run, kind, rng)
        for kind in DRIFTS:
            with run.section(f"drift/{kind}"):
                _check_stream(run, kind, rng)
        _check_mutants(run, seed)

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from fractions import Fraction
from operator import itemgetter
from typing import Any

MAX_VERDICTS = 1_000_000
MAX_BATCHES = 100_000
MAX_ID_LENGTH = 512
MAX_MAGNITUDE = 1e300
MAX_Z = 100.0
Z_95 = 1.959963984540054
DEFAULT_MIN_YOUDEN = 0.05
INFLATION = "inflation"
DEFLATION = "deflation"
CONFLICT = "conflict"
ABRUPT = "abrupt"
SUSTAINED = "sustained"

Verdict = tuple[str, bool]
LabeledVerdict = tuple[str, bool, bool]
BatchScore = tuple[str, float]
Table = tuple[int, int, int, int]

_ROW_ID = itemgetter(0)
_SEPARATOR = b"\x1e"
_ENCODER = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _is_finite(value: float) -> bool:
    return math.isfinite(value)


def _number(
    name: str, value: Any, low: float, high: float, *, open_low: bool = False, open_high: bool = False
) -> float:
    assert low < high
    if not _is_number(value):
        raise ValueError(f"{name} must be an int or float, not {type(value).__name__}")
    if isinstance(value, float) and not _is_finite(value):
        raise ValueError(f"{name} must be finite, not {value}")
    if value < low or value > high or (open_low and value == low) or (open_high and value == high):
        bounds = f"{'(' if open_low else '['}{low}, {high}{')' if open_high else ']'}"
        raise ValueError(f"{name} must be in {bounds}")
    return value


def _reject_duplicates(name: str, rows: Sequence[Sequence[Any]]) -> None:
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if row[0] in seen:
            raise ValueError(f"{name}[{index}] has duplicate id {row[0]!r}")
        seen.add(row[0])
    assert len(seen) == len(rows)


def _shape(name: str, rows: Any, width: int, limit: int) -> None:
    assert width >= 2 and limit >= 1
    if isinstance(rows, str | bytes) or not isinstance(rows, Sequence):
        raise ValueError(f"{name} must be a sequence of rows")
    if not rows:
        raise ValueError(f"{name} is empty")
    if len(rows) > limit:
        raise ValueError(f"{name} has more than {limit} rows")
    for index, row in enumerate(rows):
        if not isinstance(row, tuple | list) or len(row) != width:
            raise ValueError(f"{name}[{index}] must be a row of {width} fields")
        if type(row[0]) is not str or not 1 <= len(row[0]) <= MAX_ID_LENGTH:
            raise ValueError(f"{name}[{index}] id must be a string of 1 to {MAX_ID_LENGTH} characters")
    _reject_duplicates(name, rows)


def _verdicts(name: str, rows: Any, width: int) -> None:
    _shape(name, rows, width, MAX_VERDICTS)
    for index, row in enumerate(rows):
        for field in range(1, width):
            if type(row[field]) is not bool:
                raise ValueError(
                    f"{name}[{index}] verdict must be a bool, not {type(row[field]).__name__}"
                )


def _digest(kind: str, streams: Sequence[list[Any]], report: dict[str, Any]) -> str:
    assert kind and "digest" not in report
    hasher = hashlib.sha256(kind.encode("ascii"))
    for document in (*streams, report):
        hasher.update(_SEPARATOR)
        hasher.update(_ENCODER.encode(document).encode("ascii"))
    return hasher.hexdigest()


def _degenerate(youden: Fraction, floor: float) -> bool:
    return youden <= floor


def _clip_unit(value: float) -> float:
    return min(max(value, 0.0), 1.0)


def _wilson(passes: int, total: int, z: float) -> tuple[float, float]:
    assert 0 <= passes <= total and total >= 1 and z > 0
    rate = passes / total
    square = z * z
    denominator = 1.0 + square / total
    center = (rate + square / (2 * total)) / denominator
    spread = math.sqrt(rate * (1.0 - rate) / total + square / (4 * total * total))
    half = z * spread / denominator
    return max(0.0, center - half), min(1.0, center + half)


def _corrected(passes: int, total: int, fpr: Fraction, youden: Fraction, z: float) -> dict[str, Any]:
    assert 0 <= passes <= total and total >= 1 and 0 <= fpr <= 1 and 0 < youden <= 1
    exact = (Fraction(passes, total) - fpr) / youden
    estimate = _clip_unit(float(exact))
    low, high = _wilson(passes, total, z)
    scale, shift = float(youden), float(fpr)
    lower = min(_clip_unit((low - shift) / scale), estimate)
    upper = max(_clip_unit((high - shift) / scale), estimate)
    assert 0.0 <= lower <= estimate <= upper <= 1.0
    return {
        "calibrated_pass_rate": estimate,
        "unclipped_pass_rate": float(exact),
        "clipped": not 0 <= exact <= 1,
        "wilson_interval": [lower, upper],
    }


def calibrate(
    labeled: Sequence[LabeledVerdict],
    production: Sequence[Verdict],
    *,
    min_youden: float = DEFAULT_MIN_YOUDEN,
    z: float = Z_95,
) -> dict[str, Any]:
    _verdicts("labeled", labeled, 3)
    _verdicts("production", production, 2)
    floor = _number("min_youden", min_youden, 0.0, 1.0, open_high=True)
    critical = _number("z", z, 0.0, MAX_Z, open_low=True)
    cells = [0, 0, 0, 0]
    for _, gold, judge in labeled:
        cells[2 * gold + judge] += 1
    tn, fp, fn, tp = cells
    if tp + fn == 0 or tn + fp == 0:
        raise ValueError("labeled needs at least 1 gold pass and 1 gold fail")
    passes = sum(judge for _, judge in production)
    total = len(production)
    tpr, tnr = Fraction(tp, tp + fn), Fraction(tn, tn + fp)
    youden = tpr + tnr - 1
    assert tp + fp + tn + fn == len(labeled) and 0 <= passes <= total and -1 <= youden <= 1
    degenerate = _degenerate(youden, floor)
    report: dict[str, Any] = {
        "labeled": len(labeled),
        "production": total,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "tpr": float(tpr),
        "tnr": float(tnr),
        "youden_j": float(youden),
        "min_youden": float(floor),
        "z": float(critical),
        "judge_passes": passes,
        "raw_pass_rate": passes / total,
        "degenerate_judge": degenerate,
        "inverted_judge": youden < 0,
        "calibrated_pass_rate": None,
        "unclipped_pass_rate": None,
        "clipped": False,
        "wilson_interval": None,
    }
    if not degenerate:
        report |= _corrected(passes, total, 1 - tnr, youden, critical)
    streams = (sorted(labeled, key=_ROW_ID), sorted(production, key=_ROW_ID))
    report["digest"] = _digest("calibrate", streams, report)
    return report


def _require_aligned(
    first_name: str, first: Sequence[Verdict], second_name: str, other: dict[str, bool]
) -> None:
    missing = sum(trial_id not in other for trial_id, _ in first)
    extra = len(other) - (len(first) - missing)
    if missing or extra:
        raise ValueError(
            f"{first_name} and {second_name} are misaligned: {missing} ids only in {first_name}, "
            f"{extra} ids only in {second_name}"
        )


def _paired_table(
    first_name: str, first: Sequence[Verdict], second_name: str, second: Sequence[Verdict]
) -> Table:
    _verdicts(first_name, first, 2)
    _verdicts(second_name, second, 2)
    other: dict[str, bool] = dict(second)
    _require_aligned(first_name, first, second_name, other)
    cells = [0, 0, 0, 0]
    for trial_id, verdict in first:
        cells[2 * verdict + other[trial_id]] += 1
    neither, gained, lost, both = cells
    assert neither + gained + lost + both == len(first) >= 1
    return neither, gained, lost, both


def _marginals(table: Table) -> tuple[Fraction, Fraction]:
    _, gained, lost, both = table
    total = sum(table)
    return Fraction(both + lost, total), Fraction(both + gained, total)


def _signed_bias(gained: int, lost: int, total: int) -> float:
    return (gained - lost) / total


def _agreement_report(table: Table) -> dict[str, Any]:
    neither, gained, lost, both = table
    total = sum(table)
    assert total >= 1 and min(table) >= 0
    observed = Fraction(both + neither, total)
    rate_a, rate_b = _marginals(table)
    cohen_chance = rate_a * rate_b + (1 - rate_a) * (1 - rate_b)
    mean = (rate_a + rate_b) / 2
    gwet_chance = 2 * mean * (1 - mean)
    assert 0 <= cohen_chance <= 1 and 0 <= gwet_chance <= Fraction(1, 2)
    kappa = None if cohen_chance == 1 else float((observed - cohen_chance) / (1 - cohen_chance))
    return {
        "trials": total,
        "both_pass": both,
        "both_fail": neither,
        "a_only_pass": lost,
        "b_only_pass": gained,
        "pass_rate_a": (both + lost) / total,
        "pass_rate_b": (both + gained) / total,
        "agreement": float(observed),
        "cohen_kappa": kappa,
        "gwet_ac1": float((observed - gwet_chance) / (1 - gwet_chance)),
        "flip_rate": (gained + lost) / total,
        "directional_bias": _signed_bias(gained, lost, total),
    }


def agreement(rater_a: Sequence[Verdict], rater_b: Sequence[Verdict]) -> dict[str, Any]:
    report = _agreement_report(_paired_table("rater_a", rater_a, "rater_b", rater_b))
    streams = (sorted(rater_a, key=_ROW_ID), sorted(rater_b, key=_ROW_ID))
    report["digest"] = _digest("agreement", streams, report)
    return report


def paired_shift(
    baseline: Sequence[Verdict], regrade: Sequence[Verdict], *, z_threshold: float = Z_95
) -> dict[str, Any]:
    limit = _number("z_threshold", z_threshold, 0.0, MAX_Z, open_low=True)
    neither, gained, lost, both = _paired_table("baseline", baseline, "regrade", regrade)
    discordant = gained + lost
    score = None if discordant == 0 else (gained - lost) / math.sqrt(discordant)
    direction = None
    if score is not None and abs(score) >= limit:
        direction = INFLATION if score > 0 else DEFLATION
    return {
        "trials": neither + gained + lost + both,
        "gained": gained,
        "lost": lost,
        "discordant": discordant,
        "z": score,
        "z_threshold": float(limit),
        "direction": direction,
    }


def _crossed(statistic: Fraction, limit: Fraction) -> bool:
    return statistic > limit


def _scan(
    batches: Sequence[BatchScore], start: int, reference: Fraction, allowance: Fraction, limit: Fraction
) -> dict[str, Any]:
    assert 1 <= start < len(batches) <= MAX_BATCHES and allowance >= 0 and limit > 0
    zero = Fraction(0)
    sums, peaks, runs = [zero, zero], [zero, zero], [0, 0]
    trigger: tuple[int, int, int] | None = None
    for step in range(start, len(batches)):
        deviation = Fraction(batches[step][1]) - reference
        for side, signed in enumerate((deviation, -deviation)):
            sums[side] = max(zero, sums[side] + signed - allowance)
            runs[side] = runs[side] + 1 if sums[side] > 0 else 0
            peaks[side] = max(peaks[side], sums[side])
            if trigger is None and _crossed(sums[side], limit):
                trigger = (step, side, runs[side])
    result: dict[str, Any] = {
        "triggered": trigger is not None,
        "trigger_step": None,
        "trigger_batch": None,
        "direction": None,
        "onset_step": None,
        "kind": None,
        "peak_high": float(peaks[0]),
        "peak_low": float(peaks[1]),
    }
    if trigger is not None:
        step, side, length = trigger
        assert start <= step < len(batches) and 1 <= length <= step - start + 1
        result |= {
            "trigger_step": step,
            "trigger_batch": batches[step][0],
            "direction": (INFLATION, DEFLATION)[side],
            "onset_step": step - length + 1,
            "kind": ABRUPT if length == 1 else SUSTAINED,
        }
    return result


def cusum(
    batches: Sequence[BatchScore], *, reference_batches: int, slack: float, threshold: float
) -> dict[str, Any]:
    _shape("batches", batches, 2, MAX_BATCHES)
    for index, row in enumerate(batches):
        _number(f"batches[{index}] score", row[1], -MAX_MAGNITUDE, MAX_MAGNITUDE)
    if type(reference_batches) is not int or not 1 <= reference_batches < len(batches):
        raise ValueError(f"reference_batches must be an int from 1 to {len(batches) - 1}")
    allowance = _number("slack", slack, 0.0, MAX_MAGNITUDE)
    limit = _number("threshold", threshold, 0.0, MAX_MAGNITUDE, open_low=True)
    total = Fraction(0)
    for index in range(reference_batches):
        total += Fraction(batches[index][1])
    reference = total / reference_batches
    report: dict[str, Any] = {
        "batches": len(batches),
        "reference_batches": reference_batches,
        "reference": float(reference),
        "slack": float(allowance),
        "threshold": float(limit),
    }
    return report | _scan(batches, reference_batches, reference, Fraction(allowance), Fraction(limit))


def drift(
    batches: Sequence[BatchScore],
    baseline: Sequence[Verdict],
    regrade: Sequence[Verdict],
    *,
    reference_batches: int,
    slack: float,
    threshold: float,
    z_threshold: float = Z_95,
) -> dict[str, Any]:
    ordered = cusum(batches, reference_batches=reference_batches, slack=slack, threshold=threshold)
    paired = paired_shift(baseline, regrade, z_threshold=z_threshold)
    directions = {ordered["direction"], paired["direction"]} - {None}
    assert directions <= {INFLATION, DEFLATION}
    direction = CONFLICT if len(directions) == 2 else next(iter(directions), None)
    report: dict[str, Any] = {
        "cusum": ordered,
        "paired": paired,
        "drift": bool(directions),
        "direction": direction,
    }
    streams = (
        [[row[0], float(row[1])] for row in batches],
        sorted(baseline, key=_ROW_ID),
        sorted(regrade, key=_ROW_ID),
    )
    report["digest"] = _digest("drift", streams, report)
    return report

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import islice
from typing import Any, cast

PHASES = ("setup", "agent_turn", "coord_rpc", "verifier", "regrade", "export")
SEAT_PHASES = ("agent_turn", "coord_rpc")
ANOMALY_KINDS = (
    "check_timeout",
    "phase_timeout",
    "retry_storm",
    "unaccounted_wall_gap",
    "pace_turn_skew",
    "budget_overrun",
    "unpriced_spend_blocked",
)
VERDICTS = ("continue", "throttle_seat", "abort_trial", "halt_campaign")
MAX_SPANS = 4096
MAX_ID_CHARS = 64
MAX_MS = 10**12
MAX_ATTEMPT = 1000
MAX_TOKENS = 10**12
MAX_USD = 1_000_000.0
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_INT_TYPES: tuple[type, ...] = (int,)
_REAL_TYPES: tuple[type, ...] = (int, float)
_HALT_KINDS = frozenset({"budget_overrun", "unpriced_spend_blocked"})
_ABORT_KINDS = frozenset({"check_timeout", "phase_timeout", "retry_storm", "unaccounted_wall_gap"})


class SentinelError(ValueError):
    pass


@dataclass(frozen=True)
class SentinelSpan:
    span_id: str
    trial_id: str
    seat_id: str
    phase: str
    check_name: str
    start_ms: int
    end_ms: int
    attempt: int
    cost_usd: float | None
    tokens: int

    def __post_init__(self) -> None:
        _validate_span(self)


@dataclass(frozen=True)
class SentinelPolicy:
    max_check_ms: int
    max_phase_ms: int
    max_wall_gap_ms: int
    max_retries_per_check: int
    max_seat_turn_skew: int
    max_campaign_usd: float
    allow_unpriced_spend: bool

    def __post_init__(self) -> None:
        _validate_policy(self)


@dataclass(frozen=True)
class SentinelInput:
    campaign_id: str
    spans: Sequence[SentinelSpan]
    policy: SentinelPolicy

    def __post_init__(self) -> None:
        _validate_input(self)


@dataclass(frozen=True)
class PhaseStats:
    phase: str
    count: int
    total_ms: int
    p50_ms: int
    p95_ms: int
    max_ms: int


@dataclass(frozen=True)
class Anomaly:
    kind: str
    trial_id: str | None
    subject: str
    observed: int | float
    limit: int | float


@dataclass(frozen=True)
class SentinelReport:
    campaign_id: str
    span_count: int
    phases: tuple[PhaseStats, ...]
    seat_turns: tuple[tuple[str, int], ...]
    known_cost_usd: float
    unpriced_span_count: int
    anomalies: tuple[Anomaly, ...]
    verdict: str
    digest: str


def _finite(value: float) -> bool:
    return math.isfinite(value)


def _exceeds(observed: int | Fraction, limit: int | Fraction) -> bool:
    return observed > limit


def _enrolled(span: SentinelSpan) -> bool:
    return span.phase in SEAT_PHASES


def _trial_of(span: SentinelSpan) -> str:
    return span.trial_id


def _retries(attempts: Sequence[int]) -> int:
    return max(attempts) - 1


def _unpriced_blocked(unpriced: int, allow: bool) -> bool:
    return unpriced > 0 and not allow


def _verdict(kinds: frozenset[str]) -> str:
    if kinds & _HALT_KINDS:
        return "halt_campaign"
    if kinds & _ABORT_KINDS:
        return "abort_trial"
    if "pace_turn_skew" in kinds:
        return "throttle_seat"
    return "continue"


def _percentile(ascending: Sequence[int], percent: int) -> int:
    assert len(ascending) > 0
    rank = (percent * len(ascending) + 99) // 100
    return ascending[rank - 1]


def _ordered(spans: Sequence[SentinelSpan]) -> list[SentinelSpan]:
    return sorted(spans, key=lambda span: (span.trial_id, span.start_ms, span.end_ms, span.span_id))


def _price(cost: float | int) -> Fraction:
    return Fraction(repr(float(cost) + 0.0))


def _cost_split(spans: Sequence[SentinelSpan]) -> tuple[Fraction, int]:
    known = Fraction(0)
    unpriced = 0
    for span in spans:
        if span.cost_usd is None:
            unpriced += 1
        else:
            known += _price(span.cost_usd)
    return known, unpriced


def _wall_gaps(trial_spans: Sequence[SentinelSpan]) -> list[tuple[str, int]]:
    assert len(trial_spans) > 0
    reach = trial_spans[0].end_ms
    gaps: list[tuple[str, int]] = []
    for span in islice(trial_spans, 1, None):
        gap = span.start_ms - reach
        if gap > 0:
            gaps.append((span.span_id, gap))
        reach = max(reach, span.end_ms)
    return gaps


def _require_unique(spans: Sequence[SentinelSpan]) -> None:
    seen: set[str] = set()
    for span in spans:
        if span.span_id in seen:
            raise SentinelError("spans must not repeat a span_id")
        seen.add(span.span_id)


def _canonical_spans(spans: Sequence[SentinelSpan]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for span in sorted(spans, key=lambda item: item.span_id):
        cost = None if span.cost_usd is None else float(span.cost_usd) + 0.0
        rows.append(
            {
                "span_id": span.span_id,
                "trial_id": span.trial_id,
                "seat_id": span.seat_id,
                "phase": span.phase,
                "check_name": span.check_name,
                "start_ms": span.start_ms,
                "end_ms": span.end_ms,
                "attempt": span.attempt,
                "cost_usd": cost,
                "tokens": span.tokens,
            }
        )
    return rows


def _check_id(name: str, value: object) -> None:
    if type(value) is not str:
        raise SentinelError(f"{name} must be a str")
    if not 1 <= len(value) <= MAX_ID_CHARS or _ID_PATTERN.fullmatch(value) is None:
        raise SentinelError(f"{name} must match [A-Za-z0-9][A-Za-z0-9._:-]* with 1 to {MAX_ID_CHARS} characters")


def _check_int(name: str, value: object, least: int, most: int) -> None:
    if type(value) not in _INT_TYPES:
        raise SentinelError(f"{name} must be an int")
    if not isinstance(value, int) or not least <= value <= most:
        raise SentinelError(f"{name} must be an int from {least} to {most}")


def _check_real(name: str, value: object, allow_none: bool) -> None:
    if value is None and allow_none:
        return
    if type(value) not in _REAL_TYPES or not isinstance(value, (int, float)):
        raise SentinelError(f"{name} must be a real number")
    try:
        finite = _finite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise SentinelError(f"{name} must be finite")
    if not 0 <= value <= MAX_USD:
        raise SentinelError(f"{name} must be from 0 to {MAX_USD:g}")


def _validate_span(span: SentinelSpan) -> None:
    for name in ("span_id", "trial_id", "seat_id", "check_name"):
        _check_id(name, getattr(span, name))
    if type(span.phase) is not str or span.phase not in PHASES:
        raise SentinelError("phase must be one of the known phases")
    _check_int("start_ms", span.start_ms, 0, MAX_MS)
    _check_int("end_ms", span.end_ms, 0, MAX_MS)
    if span.end_ms < span.start_ms:
        raise SentinelError("end_ms must not be before start_ms")
    _check_int("attempt", span.attempt, 1, MAX_ATTEMPT)
    _check_int("tokens", span.tokens, 0, MAX_TOKENS)
    _check_real("cost_usd", span.cost_usd, True)


def _validate_policy(policy: SentinelPolicy) -> None:
    if type(policy) is not SentinelPolicy:
        raise SentinelError("policy must be a SentinelPolicy")
    _check_int("max_check_ms", policy.max_check_ms, 0, MAX_MS)
    _check_int("max_phase_ms", policy.max_phase_ms, 0, MAX_MS)
    _check_int("max_wall_gap_ms", policy.max_wall_gap_ms, 0, MAX_MS)
    _check_int("max_retries_per_check", policy.max_retries_per_check, 0, MAX_ATTEMPT)
    _check_int("max_seat_turn_skew", policy.max_seat_turn_skew, 0, MAX_SPANS)
    _check_real("max_campaign_usd", policy.max_campaign_usd, False)
    if type(policy.allow_unpriced_spend) is not bool:
        raise SentinelError("allow_unpriced_spend must be a bool")


def _validate_spans(spans: object) -> None:
    if type(spans) is not list and type(spans) is not tuple:
        raise SentinelError("spans must be a list or tuple")
    assert isinstance(spans, (list, tuple))
    if len(spans) > MAX_SPANS:
        raise SentinelError(f"spans must hold at most {MAX_SPANS} spans")
    for span in spans:
        if type(span) is not SentinelSpan:
            raise SentinelError("spans must hold only SentinelSpan values")
        _validate_span(span)
    _require_unique(cast(Sequence[SentinelSpan], spans))


def _validate_input(data: SentinelInput) -> None:
    _check_id("campaign_id", data.campaign_id)
    _validate_spans(data.spans)
    _validate_policy(data.policy)


def _group_by_trial(ordered: Sequence[SentinelSpan]) -> dict[str, list[SentinelSpan]]:
    groups: dict[str, list[SentinelSpan]] = {}
    for span in ordered:
        groups.setdefault(_trial_of(span), []).append(span)
    return groups


def _phase_stats(ordered: Sequence[SentinelSpan]) -> tuple[PhaseStats, ...]:
    durations: dict[str, list[int]] = {}
    for span in ordered:
        durations.setdefault(span.phase, []).append(span.end_ms - span.start_ms)
    stats: list[PhaseStats] = []
    for phase in PHASES:
        values = sorted(durations.get(phase, []))
        if values:
            stats.append(
                PhaseStats(
                    phase,
                    len(values),
                    sum(values),
                    _percentile(values, 50),
                    _percentile(values, 95),
                    values[-1],
                )
            )
    return tuple(stats)


def _seat_counts(spans: Sequence[SentinelSpan]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for span in spans:
        if _enrolled(span):
            counts[span.seat_id] = counts.get(span.seat_id, 0) + (1 if span.phase == "agent_turn" else 0)
    return counts


def _seat_turns(ordered: Sequence[SentinelSpan]) -> tuple[tuple[str, int], ...]:
    counts = _seat_counts(ordered)
    return tuple((seat, counts[seat]) for seat in sorted(counts))


def _timeout_anomalies(trial: str, spans: Sequence[SentinelSpan], policy: SentinelPolicy) -> list[Anomaly]:
    found: list[Anomaly] = []
    totals: dict[str, int] = {}
    for span in spans:
        duration = span.end_ms - span.start_ms
        if _exceeds(duration, policy.max_check_ms):
            found.append(Anomaly("check_timeout", trial, span.span_id, duration, policy.max_check_ms))
        totals[span.phase] = totals.get(span.phase, 0) + duration
    for phase, total in totals.items():
        if _exceeds(total, policy.max_phase_ms):
            found.append(Anomaly("phase_timeout", trial, phase, total, policy.max_phase_ms))
    return found


def _retry_anomalies(trial: str, spans: Sequence[SentinelSpan], policy: SentinelPolicy) -> list[Anomaly]:
    attempts: dict[str, list[int]] = {}
    for span in spans:
        attempts.setdefault(span.check_name, []).append(span.attempt)
    found: list[Anomaly] = []
    for check_name, values in attempts.items():
        retries = _retries(values)
        if _exceeds(retries, policy.max_retries_per_check):
            found.append(Anomaly("retry_storm", trial, check_name, retries, policy.max_retries_per_check))
    return found


def _gap_anomalies(trial: str, spans: Sequence[SentinelSpan], policy: SentinelPolicy) -> list[Anomaly]:
    found: list[Anomaly] = []
    for span_id, gap in _wall_gaps(spans):
        if _exceeds(gap, policy.max_wall_gap_ms):
            found.append(Anomaly("unaccounted_wall_gap", trial, span_id, gap, policy.max_wall_gap_ms))
    return found


def _skew_anomalies(trial: str, spans: Sequence[SentinelSpan], policy: SentinelPolicy) -> list[Anomaly]:
    counts = _seat_counts(spans)
    if len(counts) < 2:
        return []
    spread = max(counts.values()) - min(counts.values())
    if not _exceeds(spread, policy.max_seat_turn_skew):
        return []
    busiest = min(counts, key=lambda seat: (-counts[seat], seat))
    return [Anomaly("pace_turn_skew", trial, busiest, spread, policy.max_seat_turn_skew)]


def _spend_anomalies(
    campaign_id: str, known: Fraction, unpriced: int, policy: SentinelPolicy
) -> list[Anomaly]:
    found: list[Anomaly] = []
    limit = float(policy.max_campaign_usd) + 0.0
    if _exceeds(known, _price(limit)):
        found.append(Anomaly("budget_overrun", None, campaign_id, float(known), limit))
    if _unpriced_blocked(unpriced, policy.allow_unpriced_spend):
        found.append(Anomaly("unpriced_spend_blocked", None, campaign_id, unpriced, 0))
    return found


def _anomaly_key(anomaly: Anomaly) -> tuple[int, str, str]:
    return (ANOMALY_KINDS.index(anomaly.kind), anomaly.trial_id or "", anomaly.subject)


def _trial_anomalies(ordered: Sequence[SentinelSpan], policy: SentinelPolicy) -> list[Anomaly]:
    found: list[Anomaly] = []
    for trial, spans in _group_by_trial(ordered).items():
        found.extend(_timeout_anomalies(trial, spans, policy))
        found.extend(_retry_anomalies(trial, spans, policy))
        found.extend(_gap_anomalies(trial, spans, policy))
        found.extend(_skew_anomalies(trial, spans, policy))
    return found


def _report_body(report: SentinelReport) -> dict[str, Any]:
    return {
        "span_count": report.span_count,
        "phases": [
            {
                "phase": stats.phase,
                "count": stats.count,
                "total_ms": stats.total_ms,
                "p50_ms": stats.p50_ms,
                "p95_ms": stats.p95_ms,
                "max_ms": stats.max_ms,
            }
            for stats in report.phases
        ],
        "seat_turns": [[seat, turns] for seat, turns in report.seat_turns],
        "known_cost_usd": report.known_cost_usd,
        "unpriced_span_count": report.unpriced_span_count,
        "anomalies": [
            {
                "kind": item.kind,
                "trial_id": item.trial_id,
                "subject": item.subject,
                "observed": item.observed,
                "limit": item.limit,
            }
            for item in report.anomalies
        ],
        "verdict": report.verdict,
    }


def _policy_body(policy: SentinelPolicy) -> dict[str, Any]:
    return {
        "max_check_ms": policy.max_check_ms,
        "max_phase_ms": policy.max_phase_ms,
        "max_wall_gap_ms": policy.max_wall_gap_ms,
        "max_retries_per_check": policy.max_retries_per_check,
        "max_seat_turn_skew": policy.max_seat_turn_skew,
        "max_campaign_usd": float(policy.max_campaign_usd) + 0.0,
        "allow_unpriced_spend": policy.allow_unpriced_spend,
    }


def _digest(data: SentinelInput, report: SentinelReport) -> str:
    body = {
        "campaign_id": data.campaign_id,
        "policy": _policy_body(data.policy),
        "spans": _canonical_spans(data.spans),
        "report": _report_body(report),
    }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _assert_report(report: SentinelReport) -> None:
    assert report.verdict in VERDICTS
    keys = [_anomaly_key(item) for item in report.anomalies]
    assert all(item.kind in ANOMALY_KINDS for item in report.anomalies)
    assert keys == sorted(keys)
    assert len(report.digest) == 64
    assert sum(stats.count for stats in report.phases) == report.span_count
    assert report.unpriced_span_count <= report.span_count
    assert report.known_cost_usd >= 0.0


def audit_sentinel(data: SentinelInput) -> SentinelReport:
    if type(data) is not SentinelInput:
        raise SentinelError("data must be a SentinelInput")
    _validate_input(data)
    policy = data.policy
    ordered = _ordered(data.spans)
    known, unpriced = _cost_split(ordered)
    anomalies = _trial_anomalies(ordered, policy)
    anomalies.extend(_spend_anomalies(data.campaign_id, known, unpriced, policy))
    anomalies.sort(key=_anomaly_key)
    verdict = _verdict(frozenset(item.kind for item in anomalies))
    draft = SentinelReport(
        data.campaign_id,
        len(data.spans),
        _phase_stats(ordered),
        _seat_turns(ordered),
        float(known),
        unpriced,
        tuple(anomalies),
        verdict,
        "",
    )
    report = replace(draft, digest=_digest(data, draft))
    _assert_report(report)
    return report

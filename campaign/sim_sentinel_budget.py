from __future__ import annotations

import copy
import hashlib
import json
import math
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from decimal import Decimal
from fractions import Fraction
from functools import cache, partial
from itertools import pairwise
from operator import attrgetter
from random import Random
from typing import Any
from unittest.mock import patch

from campaign import sentinel_budget as sb
from campaign.sentinel_budget import Anomaly, SentinelInput, SentinelPolicy, SentinelSpan
from campaign.sim_spend import Checks

MUTATIONS = {
    "inclusive-threshold": "sentinel-threshold-strict", "accept-bool": "sentinel-rejects-malformed",
    "unpriced-as-zero": "sentinel-unpriced-not-zero", "zero-cost-as-unpriced": "sentinel-zero-cost-priced",
    "float-sum-budget": "sentinel-budget-exact-decimal", "merge-trials": "sentinel-trials-isolated",
    "retries-count-first-attempt": "sentinel-retries-exclude-first", "sort-caller-list": "sentinel-input-immutable",
    "gap-from-previous-end": "sentinel-gap-running-reach", "skew-ignores-idle-seat": "sentinel-skew-enrolls-idle-seat",
    "unpriced-never-blocks": "sentinel-unpriced-blocks", "verdict-precedence-flipped": "sentinel-verdict-precedence",
    "digest-keeps-input-order": "sentinel-permutation-invariant",
    "percentile-floor-rank": "sentinel-percentile-nearest-rank",
}
_PART_MUTATIONS = {
    "kinds": ("verdict-precedence-flipped", "inclusive-threshold"),
    "accounting": ("unpriced-as-zero", "zero-cost-as-unpriced", "float-sum-budget", "unpriced-never-blocks",
                   "retries-count-first-attempt", "percentile-floor-rank"),
    "timeline": ("gap-from-previous-end", "skew-ignores-idle-seat", "merge-trials"),
    "order": ("digest-keeps-input-order", "sort-caller-list"),
    "rejections": ("accept-bool",),
}
SUITE_SEEDS = tuple(range(32))
SUITE_SHA256 = "4c241fc2b2a9075bdefba849ccc09b2649943db0ba2a3b96814c2a6c1d81cf00"
_DIGEST_SEED = 0
_MICRO = 1_000_000
_CAMPAIGN = "camp-1"
_ABORT = frozenset(sb.ANOMALY_KINDS[:4])
_HALT = frozenset(sb.ANOMALY_KINDS[5:])
_TIERS = {**dict.fromkeys(sb.ANOMALY_KINDS[:4], 2), "pace_turn_skew": 1, "budget_overrun": 3}
_ORDER_KEY = attrgetter("trial_id", "start_ms", "end_ms", "span_id")
_REACH_KEY = attrgetter("start_ms", "end_ms", "span_id")
_DRAW_PHASES = (*sb.PHASES, "agent_turn", "agent_turn", "agent_turn", "coord_rpc")
_EDGE_ID = ("A1._:-" * 11)[:sb.MAX_ID_CHARS]
_BAD_IDS: tuple[Any, ...] = ("", " a", "a ", "a\n", "a b", "-a", "\u0663", "\u00e9", "a" * (sb.MAX_ID_CHARS + 1), 7,
                             None)
_BAD_COSTS: tuple[Any, ...] = (True, math.nan, math.inf, -math.inf, -0.5, sb.MAX_USD * 2, "0.1", Decimal("0.1"))
_BAD_BUDGETS: tuple[Any, ...] = (None, math.nan, math.inf, -math.inf, -1.0, True, sb.MAX_USD * 2, "1", 10**400)
_SPAN_BOUNDS = {"start_ms": sb.MAX_MS + 1, "end_ms": sb.MAX_MS + 1, "attempt": sb.MAX_ATTEMPT + 1,
                "tokens": sb.MAX_TOKENS + 1}
_POLICY_BOUNDS = {"max_check_ms": sb.MAX_MS + 1, "max_phase_ms": sb.MAX_MS + 1, "max_wall_gap_ms": sb.MAX_MS + 1,
                  "max_retries_per_check": sb.MAX_ATTEMPT + 1, "max_seat_turn_skew": sb.MAX_SPANS + 1}
_PLANTS: tuple[tuple[str, str, Any], ...] = (
    ("span", "end_ms", -5), ("span", "cost_usd", math.nan), ("span", "seat_id", "bad seat"), ("span", "phase", "idle"),
    ("span", "attempt", True), ("span", "tokens", 1.0), ("policy", "max_check_ms", True),
    ("policy", "allow_unpriced_spend", 1), ("policy", "max_campaign_usd", None), ("input", "campaign_id", ""),
    ("input", "spans", {"a": 1}), ("input", "policy", None), ("list", "append", "duplicate"),
    ("list", "append", "text"), ("list", "append", None))
_COMBOS = (sb.ANOMALY_KINDS, ("pace_turn_skew",), ("unaccounted_wall_gap", "pace_turn_skew"),
           ("check_timeout", "budget_overrun"), ("retry_storm", "unpriced_spend_blocked", "pace_turn_skew"),
           ("phase_timeout", "pace_turn_skew"))
_ORACLE_FIELDS = {"campaign_id": "header", "span_count": "header", "phases": "phases", "seat_turns": "seat-turns",
                  "known_cost_usd": "cost", "unpriced_span_count": "cost", "anomalies": "anomalies",
                  "verdict": "verdict", "digest": "digest"}
_LOOSE = SentinelPolicy(sb.MAX_MS, sb.MAX_MS, sb.MAX_MS, sb.MAX_ATTEMPT, sb.MAX_SPANS, sb.MAX_USD, True)
Measure = tuple[str, str, str, int]
Report = sb.SentinelReport
Stats = sb.PhaseStats


class _Collector:
    def __init__(self) -> None:
        self.step = "sentinel"
        self.fired: set[str] = set()

    def check(self, ok: bool, invariant: str, detail: str) -> None:
        assert invariant.startswith("sentinel-") and isinstance(detail, str)
        if not ok:
            self.fired.add(invariant)


def _sp(span_id: str, start: int, end: int, *, trial: str = "t1", seat: str = "harness", phase: str = "setup",
        check: str = "", attempt: int = 1, cost: float | None = 0.0) -> SentinelSpan:
    return SentinelSpan(span_id, trial, seat, phase, check or span_id, start, end, attempt, cost, 0)


def _guarded(run: Checks, invariant: str, call: Callable[[], Report]) -> Report | None:
    try:
        return call()
    except Exception as error:
        run.check(False, invariant, f"audit raised {type(error).__name__}")
        return None


def _audit(run: Checks, invariant: str, spans: Any, policy: SentinelPolicy, campaign: str = _CAMPAIGN) -> Report | None:
    return _guarded(run, invariant, lambda: sb.audit_sentinel(SentinelInput(campaign, spans, policy)))


def _outcome(report: Report | None) -> tuple[tuple[Anomaly, ...], str] | None:
    return None if report is None else (report.anomalies, report.verdict)


def _same(run: Checks, invariant: str, label: str, got: object, want: object) -> None:
    run.check(got == want, invariant, f"{label}: got {got!r}, want {want!r}")


def _verdict_of(kinds: Iterable[str]) -> str:
    present = frozenset(kinds)
    tiers = (bool(present & _HALT), bool(present & _ABORT), "pace_turn_skew" in present, True)
    return ("halt_campaign", "abort_trial", "throttle_seat", "continue")[tiers.index(True)]


def _tight(rng: Random) -> SentinelPolicy:
    check_ms = rng.randrange(20, 200)
    return SentinelPolicy(check_ms, 2 * check_ms - 10, rng.randrange(5, 50), rng.randrange(1, 5),
                          rng.randrange(1, 4), rng.randrange(100_000, 5_000_000) / _MICRO, False)


def _case(kind: str, policy: SentinelPolicy, excess: int) -> tuple[list[SentinelSpan], Anomaly]:
    trial, check_ms = f"t-{kind}", policy.max_check_ms
    if kind == "check_timeout":
        spans = [_sp("check-0", 0, check_ms + excess, trial=trial, phase="verifier")]
        return spans, Anomaly(kind, trial, "check-0", check_ms + excess, check_ms)
    if kind == "phase_timeout":
        total = policy.max_phase_ms + excess
        spans = [_sp(f"phase-{n}", start, end, trial=trial, phase="regrade")
                 for n, (start, end) in enumerate(((0, check_ms), (check_ms, total)))]
        return spans, Anomaly(kind, trial, "regrade", total, policy.max_phase_ms)
    if kind == "retry_storm":
        retries = policy.max_retries_per_check + excess
        spans = [_sp(f"retry-{n}", n, n + 1, trial=trial, check="c-retry", attempt=n + 1) for n in range(retries + 1)]
        return spans, Anomaly(kind, trial, "c-retry", retries, policy.max_retries_per_check)
    if kind == "unaccounted_wall_gap":
        gap = policy.max_wall_gap_ms + excess
        spans = [_sp(f"gap-{n}", start, start + 5, trial=trial, phase="export") for n, start in enumerate((0, 5 + gap))]
        return spans, Anomaly(kind, trial, "gap-1", gap, policy.max_wall_gap_ms)
    if kind == "pace_turn_skew":
        spread = policy.max_seat_turn_skew + excess
        spans = [_sp(f"skew-{n}", n, n + 1, trial=trial, seat="sa" if n else "sb", phase="agent_turn")
                 for n in range(spread + 2)]
        return spans, Anomaly(kind, trial, "sa", spread, policy.max_seat_turn_skew)
    if kind == "budget_overrun":
        usd = (round(policy.max_campaign_usd * _MICRO) + excess) / _MICRO
        spans = [_sp("budget-0", 0, 1, trial=trial, cost=usd)]
        return spans, Anomaly(kind, None, _CAMPAIGN, usd, policy.max_campaign_usd)
    assert kind == "unpriced_spend_blocked"
    return [_sp("unpriced", 0, 1, trial=trial, cost=None if excess > 0 else 0.0)], Anomaly(kind, None, _CAMPAIGN, 1, 0)


def _part_kinds(run: Checks, rng: Random, facts: list[str]) -> None:
    policy = _tight(rng)
    fired = {kind: _case(kind, policy, rng.randrange(1, 10)) for kind in sb.ANOMALY_KINDS}
    for kind, (spans, anomaly) in fired.items():
        report = _audit(run, "sentinel-directed-kind", spans, policy)
        _same(run, "sentinel-directed-kind", kind, _outcome(report), ((anomaly,), _verdict_of((kind,))))
        repaired = _audit(run, "sentinel-repaired-continue", _case(kind, policy, -rng.randrange(0, 2))[0], policy)
        _same(run, "sentinel-repaired-continue", kind, _outcome(repaired), ((), "continue"))
        if kind in _TIERS:
            at_limit = _audit(run, "sentinel-threshold-strict", _case(kind, policy, 0)[0], policy)
            _same(run, "sentinel-threshold-strict", f"{kind} at the limit", _outcome(at_limit), ((), "continue"))
            over_spans, over_anomaly = _case(kind, policy, 1)
            over = _audit(run, "sentinel-threshold-boundary", over_spans, policy)
            _same(run, "sentinel-threshold-boundary", f"{kind} one unit over", _outcome(over),
                  ((over_anomaly,), _verdict_of((kind,))))
    for combo in _COMBOS:
        spans = [span for kind in combo for span in fired[kind][0]]
        report = _audit(run, "sentinel-verdict-precedence", spans, policy)
        want = (tuple(fired[kind][1] for kind in sb.ANOMALY_KINDS if kind in combo), _verdict_of(combo))
        _same(run, "sentinel-verdict-precedence", "+".join(combo), _outcome(report), want)
        facts.append(f"combo {want[1]} {len(spans)} {getattr(report, 'digest', '')[:16]}")


def _part_accounting(run: Checks, rng: Random, facts: list[str]) -> None:
    priced, blocking = rng.randrange(1, 50 * _MICRO) / _MICRO, replace(_LOOSE, allow_unpriced_spend=False)
    mixed = [_sp("u-0", 0, 5, cost=None), _sp("u-1", 5, 9, cost=priced)]
    blocked = _audit(run, "sentinel-unpriced-blocks", mixed, blocking)
    reports = [blocked, *(_audit(run, "sentinel-unpriced-not-zero", spans, _LOOSE) for spans in (mixed, mixed[:1]))]
    counts = [None if report is None else (report.known_cost_usd, report.unpriced_span_count) for report in reports]
    _same(run, "sentinel-unpriced-not-zero", "None stays unpriced", counts, [(priced, 1), (priced, 1), (0.0, 1)])
    _same(run, "sentinel-unpriced-blocks", "blocked then allowed", [_outcome(blocked), _outcome(reports[1])],
          [((Anomaly("unpriced_spend_blocked", None, _CAMPAIGN, 1, 0),), "halt_campaign"), ((), "continue")])
    zeros = [_sp(f"z-{n}", n, n + 1, cost=cost) for n, cost in enumerate((0.0, -0.0, 0))]
    for limit in (0.0, -0.0, 0):
        report = _audit(run, "sentinel-zero-cost-priced", zeros, replace(blocking, max_campaign_usd=limit))
        got = None if report is None else (repr(report.known_cost_usd), report.unpriced_span_count, _outcome(report))
        _same(run, "sentinel-zero-cost-priced", f"limit {limit!r}", got, ("0.0", 0, ((), "continue")))
    for left, right, extra in ((100_000, 200_000, 0), (100_000, 200_000, 1), (rng.randrange(1, 10 * _MICRO),
                                                                             rng.randrange(1, 10 * _MICRO), 1)):
        total, known = (left + right) / _MICRO, (left + right + extra) / _MICRO
        spans = [_sp("d-0", 0, 1, cost=left / _MICRO), _sp("d-1", 1, 2, cost=(right + extra) / _MICRO)]
        report = _audit(run, "sentinel-budget-exact-decimal", spans, replace(_LOOSE, max_campaign_usd=total))
        overrun = (Anomaly("budget_overrun", None, _CAMPAIGN, known, total),)
        want = (overrun, "halt_campaign") if extra else ((), "continue")
        got = None if report is None else (report.known_cost_usd, _outcome(report))
        _same(run, "sentinel-budget-exact-decimal", f"{left} + {right} + {extra} micro-USD", got, (known, want))
    top = rng.randrange(2, 9)
    spans = [_sp("r-0", 0, 1, check="c-r", attempt=top), _sp("r-1", 1, 2, check="c-r", attempt=rng.randrange(1, top))]
    storms = [_outcome(_audit(run, "sentinel-retries-exclude-first", spans, replace(_LOOSE, max_retries_per_check=cap)))
              for cap in (top - 1, top - 2)]
    _same(run, "sentinel-retries-exclude-first", f"attempts up to {top}", storms,
          [((), "continue"), ((Anomaly("retry_storm", "t1", "c-r", top - 1, top - 2),), "abort_trial")])
    count, cursor, ranked = 2 * rng.randrange(2, 16), 0, []
    lengths = rng.sample(range(1, 500), count)
    for n, length in enumerate(lengths):
        ranked.append(_sp(f"p-{n:02d}", cursor, cursor + length, phase="verifier"))
        cursor += length
    ascending = sorted(lengths)
    ranks = (Stats("verifier", count, sum(lengths), ascending[count // 2 - 1],
                   ascending[(95 * count + 99) // 100 - 1], ascending[-1]),)
    report = _audit(run, "sentinel-percentile-nearest-rank", ranked, _LOOSE)
    _same(run, "sentinel-percentile-nearest-rank", f"{count} spans", getattr(report, "phases", None), ranks)
    facts.append(f"accounting {priced!r} {top} {ranks[0].p50_ms} {ranks[0].p95_ms}")


def _part_timeline(run: Checks, rng: Random, facts: list[str]) -> None:
    gap, cover = rng.randrange(5, 50), rng.randrange(500, 2000)
    tail = cover + gap + 5
    hidden = [_sp("g-a", 0, cover), _sp("g-b", 10, 20), _sp("g-c", cover // 2, cover // 2 + 10),
              _sp("g-d", cover + gap, tail), _sp("g-e", tail + gap + 1, tail + gap + 6)]
    rng.shuffle(hidden)
    report = _audit(run, "sentinel-gap-running-reach", hidden, replace(_LOOSE, max_wall_gap_ms=gap))
    _same(run, "sentinel-gap-running-reach", f"cover {cover} gap {gap}", _outcome(report),
          ((Anomaly("unaccounted_wall_gap", "t1", "g-e", gap + 1, gap),), "abort_trial"))
    skew = rng.randrange(1, 4)
    seats = [_sp(f"k-{n}", n, n + 1, seat="sa", phase="agent_turn") for n in range(skew + 1)]
    seats += [_sp("k-idle", 0, 2, seat="sb", phase="coord_rpc"), _sp("k-harness", 0, 3, seat="sh", phase="verifier")]
    report = _audit(run, "sentinel-skew-enrolls-idle-seat", seats, replace(_LOOSE, max_seat_turn_skew=skew))
    got = None if report is None else (report.seat_turns, report.anomalies, report.verdict)
    want = ((("sa", skew + 1), ("sb", 0)), (Anomaly("pace_turn_skew", "t1", "sa", skew + 1, skew),), "throttle_seat")
    _same(run, "sentinel-skew-enrolls-idle-seat", f"skew limit {skew}", got, want)
    step = rng.randrange(5, 40)
    layout = (("sa", "agent_turn", "c", 1), ("sa", "agent_turn", "c", 2), ("sb", "agent_turn", "c-b", 1),
              ("sb", "coord_rpc", "c-rpc", 1))
    trials = [[_sp(f"{trial}-{n}", offset + n * step, offset + (n + 1) * step, trial=trial, seat=seat, phase=phase,
                   check=check, attempt=attempt) for n, (seat, phase, check, attempt) in enumerate(layout)]
              for trial, offset in (("t1", 0), ("t2", 4 * step + rng.randrange(1, 1000)))]
    policy = replace(_LOOSE, max_phase_ms=3 * step, max_wall_gap_ms=0, max_retries_per_check=1, max_seat_turn_skew=1)
    reports = [_audit(run, "sentinel-trials-isolated", spans, policy) for spans in (trials[0], trials[0] + trials[1])]
    got = [None if report is None else (report.seat_turns, report.phases, _outcome(report)) for report in reports]
    want = [((("sa", 2 * k), ("sb", k)), (Stats("agent_turn", 3 * k, 3 * k * step, step, step, step),
                                          Stats("coord_rpc", k, k * step, step, step, step)), ((), "continue"))
            for k in (1, 2)]
    _same(run, "sentinel-trials-isolated", f"one trial then two at step {step}", got, want)
    facts.append(f"timeline {gap} {cover} {skew} {getattr(reports[1], 'digest', '')[:16]}")


def _timeline(rng: Random) -> list[SentinelSpan]:
    seats, trials = [f"s{n}" for n in range(rng.randrange(2, 5))], [f"t{n}" for n in range(rng.randrange(1, 4))]
    spans: list[SentinelSpan] = []
    for label in rng.sample(range(1000), rng.randrange(20, 61)):
        start = rng.randrange(0, 1500 * len(trials))
        cost = None if rng.random() < 0.1 else rng.choice((0, rng.randrange(1, 3 * _MICRO))) / _MICRO
        spans.append(SentinelSpan(
            f"x{label:03d}", rng.choice(trials), rng.choice(seats), rng.choice(_DRAW_PHASES), f"c{rng.randrange(6)}",
            start, start + rng.choice((0, rng.randrange(1, 300))), rng.choice((1, 1, 1, 2, 3, 5)), cost,
            rng.randrange(10_000)))
    return spans


def _micro(cost: float | None) -> int:
    if cost is None:
        return 0
    scaled = Decimal(repr(float(cost) + 0.0)).scaleb(6)
    assert scaled == scaled.to_integral_value(), "oracle cost off the micro-USD grid"
    return int(scaled)


def _measures(spans: Sequence[SentinelSpan]) -> list[Measure]:
    found: list[Measure] = []
    for trial in sorted({span.trial_id for span in spans}):
        mine = [span for span in spans if span.trial_id == trial]
        found += [("check_timeout", trial, span.span_id, span.end_ms - span.start_ms) for span in mine]
        found += [("phase_timeout", trial, phase, sum(s.end_ms - s.start_ms for s in mine if s.phase == phase))
                  for phase in sorted({span.phase for span in mine})]
        found += [("retry_storm", trial, check, max(s.attempt for s in mine if s.check_name == check) - 1)
                  for check in sorted({span.check_name for span in mine})]
        keys = [_REACH_KEY(span) for span in mine]
        for span, key in zip(mine, keys, strict=True):
            reach = max((other.end_ms for other, before in zip(mine, keys, strict=True) if before < key), default=None)
            if reach is not None:
                found.append(("unaccounted_wall_gap", trial, span.span_id, span.start_ms - reach))
        seats = sorted({span.seat_id for span in mine if span.phase in sb.SEAT_PHASES})
        turns = {seat: sum(1 for s in mine if s.seat_id == seat and s.phase == "agent_turn") for seat in seats}
        if len(seats) > 1:
            most, top = min((-turns[seat], seat) for seat in seats)
            found.append(("pace_turn_skew", trial, top, -most - min(turns.values())))
    return found


def _expect(data: SentinelInput, measures: list[Measure]) -> Report:
    policy, spans = data.policy, data.spans
    limits = dict(zip(sb.ANOMALY_KINDS[:5], (policy.max_check_ms, policy.max_phase_ms, policy.max_retries_per_check,
                                            policy.max_wall_gap_ms, policy.max_seat_turn_skew), strict=True))
    found = [Anomaly(kind, trial, subject, value, limits[kind])
             for kind, trial, subject, value in measures if value > limits[kind]]
    micro, unpriced = sum(_micro(span.cost_usd) for span in spans), sum(1 for span in spans if span.cost_usd is None)
    budget = float(policy.max_campaign_usd) + 0.0
    if Decimal(micro) > Decimal(repr(budget)).scaleb(6):
        found.append(Anomaly("budget_overrun", None, data.campaign_id, micro / _MICRO, budget))
    if unpriced and not policy.allow_unpriced_spend:
        found.append(Anomaly("unpriced_spend_blocked", None, data.campaign_id, unpriced, 0))
    found.sort(key=lambda item: (sb.ANOMALY_KINDS.index(item.kind), item.trial_id or "", item.subject))
    phases: list[sb.PhaseStats] = []
    for phase in sb.PHASES:
        lengths = sorted(span.end_ms - span.start_ms for span in spans if span.phase == phase)
        if lengths:
            p50, p95 = (next(value for value in lengths if bisect_right(lengths, value) * 100 >= rank * len(lengths))
                        for rank in (50, 95))
            phases.append(Stats(phase, len(lengths), sum(lengths), p50, p95, lengths[-1]))
    enrolled = sorted({span.seat_id for span in spans if span.phase in sb.SEAT_PHASES})
    turns = Counter(span.seat_id for span in spans if span.phase == "agent_turn")
    draft = Report(data.campaign_id, len(spans), tuple(phases), tuple((seat, turns[seat]) for seat in enrolled),
                   micro / _MICRO, unpriced, tuple(found), _verdict_of(item.kind for item in found), "")
    rows = [{**asdict(span), "cost_usd": None if span.cost_usd is None else float(span.cost_usd) + 0.0}
            for span in spans]
    outcome = {"span_count": draft.span_count, "phases": [asdict(stats) for stats in draft.phases],
               "seat_turns": [list(pair) for pair in draft.seat_turns], "known_cost_usd": draft.known_cost_usd,
               "unpriced_span_count": unpriced, "anomalies": [asdict(item) for item in found], "verdict": draft.verdict}
    body = {"campaign_id": data.campaign_id, "spans": sorted(rows, key=lambda row: row["span_id"]), "report": outcome,
            "policy": {**asdict(policy), "max_campaign_usd": budget}}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return replace(draft, digest=hashlib.sha256(text.encode("utf-8")).hexdigest())


def _derive(rng: Random, spans: Sequence[SentinelSpan], measures: list[Measure], tier: int) -> SentinelPolicy:
    peaks = dict.fromkeys(_TIERS, 0)
    for kind, _, _, value in measures:
        peaks[kind] = max(peaks[kind], value)
    peaks["budget_overrun"] = sum(_micro(span.cost_usd) for span in spans)
    fire = {kind: (peak - 1, peak // 2) if _TIERS[kind] <= tier else () for kind, peak in peaks.items()}
    limits = {kind: max(0, rng.choice((peak, peak + 1, 2 * peak + 100, *fire[kind]))) for kind, peak in peaks.items()}
    return SentinelPolicy(limits["check_timeout"], limits["phase_timeout"], limits["unaccounted_wall_gap"],
                          limits["retry_storm"], limits["pace_turn_skew"], limits["budget_overrun"] / _MICRO,
                          tier < 3 or rng.random() < 0.5)


def _part_oracle(run: Checks, rng: Random, facts: list[str]) -> None:
    spans = _timeline(rng)
    measures = _measures(spans)
    for tier in range(4):
        data = SentinelInput(_CAMPAIGN, tuple(spans) if tier % 2 else spans, _derive(rng, spans, measures, tier))
        report = _guarded(run, "sentinel-oracle-report", partial(sb.audit_sentinel, data))
        expected = _expect(data, measures)
        for field, suffix in _ORACLE_FIELDS.items():
            got, want = None if report is None else getattr(report, field), getattr(expected, field)
            run.check(got == want, f"sentinel-oracle-{suffix}", f"tier {tier} {field}: got {got!r}, want {want!r}")
        facts.append(f"oracle {expected.verdict} {' '.join(i.kind for i in expected.anomalies)} {expected.digest[:16]}")


def _part_order(run: Checks, rng: Random, facts: list[str]) -> None:
    spans = _timeline(rng)
    policy = _derive(rng, spans, _measures(spans), rng.randrange(4))
    canonical_orders = (sorted(spans, key=_ORDER_KEY), sorted(spans, key=attrgetter("span_id")))
    for _ in range(16):
        if spans not in canonical_orders:
            break
        rng.shuffle(spans)
    assert spans not in canonical_orders
    snapshot, members = copy.deepcopy(spans), tuple(spans)
    data = SentinelInput(_CAMPAIGN, spans, policy)
    frozen = copy.deepcopy(data)
    base = _guarded(run, "sentinel-input-immutable", partial(sb.audit_sentinel, data))
    intact = (data.spans is spans and spans == snapshot and len(spans) == len(members)
              and all(now is then for now, then in zip(spans, members, strict=True)) and data == frozen)
    run.check(intact, "sentinel-input-immutable", f"{len(members)} scrambled spans changed by the audit")
    digest, spans = getattr(base, "digest", ""), list(members)
    orders: list[Sequence[SentinelSpan]] = [rng.sample(spans, len(spans)) for _ in range(3)]
    for n, order in enumerate([*orders, tuple(reversed(spans)), tuple(canonical_orders[1])]):
        other = _audit(run, "sentinel-permutation-invariant", order, policy)
        run.check(other == base, "sentinel-permutation-invariant",
                  f"order {n} gave {getattr(other, 'digest', '')}, base {digest}")
    again = _guarded(run, "sentinel-double-run-deterministic", partial(sb.audit_sentinel, data))
    run.check(again == base, "sentinel-double-run-deterministic", f"{getattr(again, 'digest', '')} then {digest}")
    pick = rng.randrange(len(spans))
    bumped, whole, signed = list(spans), list(spans), list(spans)
    bumped[pick] = replace(spans[pick], cost_usd=0.25 if spans[pick].cost_usd == 0.5 else 0.5)
    variants = (("cost", bumped, policy, _CAMPAIGN), ("campaign", spans, policy, "camp-2"),
                ("limit", spans, replace(policy, max_check_ms=policy.max_check_ms + 1), _CAMPAIGN))
    for label, changed, changed_policy, campaign in variants:
        report = _audit(run, "sentinel-digest-sensitive", changed, changed_policy, campaign)
        run.check(getattr(report, "digest", "") not in ("", digest), "sentinel-digest-sensitive", label)
    whole[pick], signed[pick] = replace(spans[pick], cost_usd=1.0), replace(spans[pick], cost_usd=1)
    twin = (pick + 1) % len(spans)
    whole[twin], signed[twin] = replace(spans[twin], cost_usd=0.0), replace(spans[twin], cost_usd=-0.0)
    budget = rng.randrange(1, 200)
    first = _audit(run, "sentinel-digest-normalizes-numbers", whole, replace(policy, max_campaign_usd=float(budget)))
    second = _audit(run, "sentinel-digest-normalizes-numbers", signed, replace(policy, max_campaign_usd=budget))
    run.check(first is not None and first == second, "sentinel-digest-normalizes-numbers",
              f"{getattr(first, 'digest', '')} against {getattr(second, 'digest', '')}")
    facts.append(f"order {len(members)} {digest[:16]}")


@cache
def _crowd() -> tuple[SentinelSpan, ...]:
    return tuple(_sp(f"m{n}", 0, 1) for n in range(sb.MAX_SPANS + 1))


def _hostile_fields(span_kw: dict[str, Any], policy_kw: dict[str, Any]) -> Iterator[tuple[str, Callable[[], object]]]:
    span_bad = [(field, bad) for field in ("span_id", "trial_id", "seat_id", "check_name") for bad in _BAD_IDS]
    span_bad += [(field, bad) for field, bound in _SPAN_BOUNDS.items() for bad in (True, 1.0, "1", None, -1, bound)]
    span_bad += [("phase", bad) for bad in ("Agent_turn", "idle", "", None)] + [("cost_usd", b) for b in _BAD_COSTS]
    span_bad += [("attempt", 0), ("end_ms", span_kw["start_ms"] - 1)]
    for field, bad in span_bad:
        yield f"span {field}={bad!r}", partial(SentinelSpan, **{**span_kw, field: bad})
    policy_bad: list[tuple[str, Any]] = [
        (field, bad) for field, bound in _POLICY_BOUNDS.items() for bad in (True, 1.5, -1, None, bound)]
    policy_bad += [("max_campaign_usd", bad) for bad in _BAD_BUDGETS]
    policy_bad += [("allow_unpriced_spend", bad) for bad in (1, 0, "yes", None)]
    for field, bad in policy_bad:
        yield f"policy {field}={bad!r}", partial(SentinelPolicy, **{**policy_kw, field: bad})


def _planted(target: str, field: str, value: Any, span_kw: dict[str, Any], policy_kw: dict[str, Any]) -> object:
    span = SentinelSpan(**span_kw)
    spans: list[Any] = [span]
    data = SentinelInput(_CAMPAIGN, spans, SentinelPolicy(**policy_kw))
    if target == "list":
        spans.append(span if value == "duplicate" else value)
    else:
        object.__setattr__({"span": span, "policy": data.policy, "input": data}[target], field, value)
    return sb.audit_sentinel(data)


def _hostile_shapes(span_kw: dict[str, Any], policy_kw: dict[str, Any]) -> Iterator[tuple[str, Callable[[], object]]]:
    span, policy = SentinelSpan(**span_kw), SentinelPolicy(**policy_kw)
    junk: tuple[Any, ...] = (None, {"campaign_id": _CAMPAIGN, "spans": [span], "policy": policy},
                             type("_InputCopy", (SentinelInput,), {})(_CAMPAIGN, [span], policy))
    containers: tuple[tuple[str, Any], ...] = (
        ("dict", {"a": span}), ("set", {span}), ("str", "spans"), ("None", None), ("iterator", iter([span])),
        ("None element", [span, None]), ("dict element", (span_kw,)), ("duplicate span_id", [span, replace(span)]),
        ("subclass element", [type("_SpanCopy", (SentinelSpan,), {})(**span_kw)]), ("too many spans", _crowd()))
    for label, spans in containers:
        yield f"spans {label}", partial(SentinelInput, _CAMPAIGN, spans, policy)
    for bad in _BAD_IDS:
        yield f"campaign_id={bad!r}", partial(SentinelInput, bad, [span], policy)
    yield "policy None", partial(SentinelInput, _CAMPAIGN, [span], None)
    yield "policy dict", partial(SentinelInput, _CAMPAIGN, [span], policy_kw)
    yield "policy subclass", partial(type("_PolicyCopy", (SentinelPolicy,), {}), **policy_kw)
    for label, data in zip(("None", "dict", "subclass"), junk, strict=True):
        yield f"data {label}", partial(sb.audit_sentinel, data)
    for target, field, value in _PLANTS:
        yield f"planted {target}.{field}={value!r}", partial(_planted, target, field, value, span_kw, policy_kw)


def _rejects(run: Checks, label: str, call: Callable[[], object]) -> None:
    try:
        call()
    except sb.SentinelError:
        run.check(True, "sentinel-rejects-malformed", label)
    except Exception as error:
        run.check(False, "sentinel-rejects-malformed", f"{label}: {type(error).__name__}")
    else:
        run.check(False, "sentinel-rejects-malformed", f"{label}: accepted")


def _part_rejections(run: Checks, rng: Random, facts: list[str]) -> None:
    start, policy = rng.randrange(1, 1000), _tight(rng)
    base = _sp("s-1", start, start + rng.randrange(0, 50), trial="t-1", seat="seat-1", phase=rng.choice(sb.PHASES),
               attempt=rng.randrange(1, 9), cost=rng.randrange(0, _MICRO) / _MICRO)
    edge = SentinelSpan(_EDGE_ID, _EDGE_ID, _EDGE_ID, "export", _EDGE_ID, sb.MAX_MS, sb.MAX_MS, sb.MAX_ATTEMPT,
                        sb.MAX_USD, sb.MAX_TOKENS)
    spans = (edge, base, *(replace(base, span_id=f"s-{n}", cost_usd=cost) for n, cost in ((2, None), (3, -0.0),
                                                                                         (4, 0))))
    full = _audit(run, "sentinel-accepts-valid", spans, policy, _EDGE_ID)
    empty = _audit(run, "sentinel-accepts-valid", [], policy)
    got = [None if full is None else (full.span_count, full.unpriced_span_count),
           None if empty is None else (empty.span_count, empty.phases, empty.known_cost_usd, _outcome(empty))]
    _same(run, "sentinel-accepts-valid", "edge and empty inputs", got, [(5, 1), (0, (), 0.0, ((), "continue"))])
    span_kw, policy_kw = asdict(base), asdict(policy)
    cases = [*_hostile_fields(span_kw, policy_kw), *_hostile_shapes(span_kw, policy_kw)]
    assert len({label for label, _ in cases}) == len(cases) >= 40
    for label, call in cases:
        _rejects(run, label, call)
    facts.append(f"hostile {len(cases)}")


@contextmanager
def _inject(mutation: str) -> Iterator[None]:
    verdict, split, canonical = sb._verdict, sb._cost_split, sb._canonical_spans
    patches: dict[str, dict[str, Any]] = {
        "inclusive-threshold": {"_exceeds": lambda observed, limit: observed >= limit},
        "accept-bool": {"_INT_TYPES": (int, bool), "_REAL_TYPES": (int, float, bool)},
        "unpriced-as-zero": {"_cost_split": lambda spans: (split(spans)[0], 0)},
        "zero-cost-as-unpriced": {"_cost_split": lambda spans: (
            sum((Fraction(repr(float(s.cost_usd))) for s in spans if s.cost_usd), Fraction(0)),
            sum(1 for s in spans if not s.cost_usd))},
        "float-sum-budget": {"_cost_split": lambda spans: (
            Fraction(sum((s.cost_usd for s in spans if s.cost_usd is not None), 0.0)), split(spans)[1])},
        "retries-count-first-attempt": {"_retries": max},
        "gap-from-previous-end": {"_wall_gaps": lambda spans: [
            (b.span_id, b.start_ms - a.end_ms) for a, b in pairwise(spans) if b.start_ms > a.end_ms]},
        "skew-ignores-idle-seat": {"_enrolled": lambda span: span.phase == "agent_turn"},
        "merge-trials": {"_trial_of": lambda span: "merged"},
        "unpriced-never-blocks": {"_unpriced_blocked": lambda unpriced, allow: False},
        "verdict-precedence-flipped": {"_verdict": lambda kinds: "abort_trial" if kinds & _ABORT else verdict(kinds)},
        "digest-keeps-input-order": {"_canonical_spans": lambda spans: [row for s in spans for row in canonical([s])]},
        "sort-caller-list": {"_ordered": lambda spans: sorted(
            (isinstance(spans, list) and spans.sort(key=_ORDER_KEY)) or spans, key=_ORDER_KEY)},
        "percentile-floor-rank": {"_percentile": lambda ascending, percent: ascending[
            min(len(ascending) - 1, percent * len(ascending) // 100)]},
    }
    with patch.multiple(sb, **patches[mutation]):
        yield


_PARTS: dict[str, Callable[[Checks, Random, list[str]], None]] = {
    "kinds": _part_kinds, "accounting": _part_accounting, "timeline": _part_timeline, "order": _part_order,
    "rejections": _part_rejections, "oracle": _part_oracle}


def _scenario(run: Checks, seed: int, parts: Sequence[str]) -> list[str]:
    facts: list[str] = []
    for name in parts:
        run.step = f"sentinel/{name}"
        _PARTS[name](run, Random(f"sentinel:{seed}:{name}"), facts)
    return facts


def caught(seed: int, mutation: str) -> bool:
    parts = tuple(part for part, names in _PART_MUTATIONS.items() if mutation in names)
    assert mutation in MUTATIONS and len(parts) == 1
    collector = _Collector()
    with _inject(mutation):
        _scenario(collector, seed, parts)
    return MUTATIONS[mutation] in collector.fired


def suite_digest() -> str:
    collector = _Collector()
    per_seed = [_scenario(collector, seed, tuple(_PARTS)) for seed in SUITE_SEEDS]
    lines = [json.dumps([seed, facts]) for seed, facts in zip(SUITE_SEEDS, per_seed, strict=True)]
    lines.append(json.dumps(sorted(Counter(word for facts in per_seed for fact in facts if fact.startswith("oracle ")
                                           for word in fact.split()[1:-1]).items())))
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def replay(run: Checks, seed: int) -> None:
    assert seed >= 0 and sorted(sum(_PART_MUTATIONS.values(), ())) == sorted(MUTATIONS)
    before = run.step
    _scenario(run, seed, tuple(_PARTS))
    run.step = "sentinel/seeded-bugs"
    for mutation in sorted(MUTATIONS):
        run.check(caught(seed, mutation), "sentinel-seeded-bug-caught", f"{mutation} escaped {MUTATIONS[mutation]}")
    if seed == _DIGEST_SEED:
        run.step = "sentinel/digest"
        digest = suite_digest()
        run.check(digest == SUITE_SHA256, "sentinel-suite-digest", f"{digest}, pinned {SUITE_SHA256}")
    run.step = before

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from evallab.evidence._seat_rl_gate_checks import (
    DUPLICATE_GROUP_ROLLOUT,
    HELDOUT_KEYS,
    HETEROGENEOUS_GROUP_BASELINE,
    MAX_CALL_TURNS,
    MAX_CANARIES,
    MAX_GATE_ROWS,
    MAX_HELDOUT_VALUES,
    MAX_ID_CHARS,
    MAX_ROW_TURNS,
    QUARANTINE_REASONS,
    REASON_CODES,
    REJECT_REASONS,
    SEAT_DOMINANCE_SKEW,
    ZERO_VARIANCE_GROUP_COLLAPSE,
    GateRow,
    RlGateInputError,
    RowFacts,
    canonical_bytes,
    canonical_prompt_sha256,
    fail,
    normalize,
    parse_row,
    sha256_hex,
    stage_one,
    turn_prefix_sha256,
)
from evallab.evidence.seat_credit_rl import (
    _MASK_FIELD,
    _ZERO_VARIANCE_SPREAD,
    MAX_GROUP_ROWS,
    MAX_GROUPS,
    MAX_SEATS,
    SUPPORTED_TRAINERS,
    FrozenRow,
)
from seatcore.safety import MAX_SECRET_CHARS, secret_variant_kinds

__all__ = [
    "DEFAULT_MAX_IMPORTANCE_RATIO",
    "DEFAULT_MAX_SEAT_SHARE",
    "MAX_GATE_ROWS",
    "MAX_ID_CHARS",
    "MAX_ROW_TURNS",
    "QUARANTINE_REASONS",
    "REASON_CODES",
    "REJECT_REASONS",
    "SCHEMA_VERSION",
    "RlGateInputError",
    "RlShardCertificate",
    "RowVerdict",
    "canonical_prompt_sha256",
    "certify_rl_shard",
    "turn_prefix_sha256",
]

SCHEMA_VERSION = "evallab.seat-rl-gate-certificate/v1"
DEFAULT_MAX_SEAT_SHARE = 0.85
DEFAULT_MAX_IMPORTANCE_RATIO = 10.0
DISPOSITIONS = ("admitted", "quarantined", "rejected")
MAX_FLOAT_INT_BITS = 1_023


def _disposition(reasons: Collection[str]) -> str:
    if any(code in REJECT_REASONS for code in reasons):
        return "rejected"
    return "quarantined" if reasons else "admitted"


@dataclass(frozen=True, slots=True)
class RowVerdict:
    traj_uid: str
    row_sha256: str
    disposition: str
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        assert self.reasons == tuple(sorted(set(self.reasons)))
        assert set(self.reasons) <= REASON_CODES
        assert self.disposition == _disposition(self.reasons)
        assert len(self.row_sha256) == 64

    def as_dict(self) -> dict[str, Any]:
        return {"traj_uid": self.traj_uid, "row_sha256": self.row_sha256, "disposition": self.disposition,
                "reasons": list(self.reasons)}


@dataclass(frozen=True, slots=True)
class RlShardCertificate:
    schema_version: str
    trainer: str
    config: FrozenRow
    input_sha256: str
    admitted: tuple[str, ...]
    quarantined: tuple[str, ...]
    rejected: tuple[str, ...]
    verdicts: tuple[RowVerdict, ...]
    summary: FrozenRow
    certificate_sha256: str

    def as_dict(self) -> dict[str, Any]:
        summary = {key: dict(value) if isinstance(value, dict) else value for key, value in self.summary.items()}
        return {
            "schema_version": self.schema_version,
            "trainer": self.trainer,
            "config": dict(self.config),
            "input_sha256": self.input_sha256,
            "admitted": list(self.admitted),
            "quarantined": list(self.quarantined),
            "rejected": list(self.rejected),
            "verdicts": [verdict.as_dict() for verdict in self.verdicts],
            "summary": summary,
            "certificate_sha256": self.certificate_sha256,
        }


@dataclass(frozen=True, slots=True)
class _Options:
    trainer: str
    canaries: tuple[str, ...]
    heldout: dict[str, frozenset[str]]
    max_seat_share: float
    max_importance_ratio: float

    def config(self) -> FrozenRow:
        sets = {key: sorted(self.heldout[key]) for key in HELDOUT_KEYS}
        return FrozenRow({
            "canary_count": len(self.canaries),
            "heldout_sha256": sha256_hex(canonical_bytes(sets, allow_nan=False)),
            "max_importance_ratio": self.max_importance_ratio,
            "max_seat_share": self.max_seat_share,
        })


def _finite_number(value: object, code: str) -> float:
    if type(value) is not int and type(value) is not float:
        fail(code)
    assert isinstance(value, (int, float))
    if isinstance(value, int) and value.bit_length() > MAX_FLOAT_INT_BITS:
        fail(code)
    number = float(value)
    if not math.isfinite(number):
        fail(code)
    return number


def _canaries(canaries: object) -> tuple[str, ...]:
    if canaries is None:
        return ()
    if not isinstance(canaries, Mapping):
        fail("canaries_not_mapping")
    if len(canaries) > MAX_CANARIES:
        fail("canaries_too_many")
    values: list[str] = []
    for name, value in canaries.items():
        if type(name) is not str or not isinstance(value, str) or type(value) is not str:
            fail("canary_not_str")
        if len(value) > MAX_SECRET_CHARS:
            fail("canary_too_long")
        try:
            kinds = secret_variant_kinds(value)
        except ValueError:
            raise RlGateInputError("canary_invalid") from None
        if not kinds:
            fail("canary_trivial")
        values.append(value)
    return tuple(values)


def _heldout(heldout: object) -> dict[str, frozenset[str]]:
    normalized: dict[str, frozenset[str]] = {key: frozenset() for key in HELDOUT_KEYS}
    if heldout is None:
        return normalized
    if not isinstance(heldout, Mapping):
        fail("heldout_not_mapping")
    if len(heldout) > len(HELDOUT_KEYS):
        fail("heldout_key_unknown")
    for key, values in heldout.items():
        if type(key) is not str or key not in normalized:
            fail("heldout_key_unknown")
        if not isinstance(values, (list, tuple, set, frozenset)):
            fail("heldout_values_not_collection")
        if len(values) > MAX_HELDOUT_VALUES:
            fail("heldout_values_too_many")
        if any(not isinstance(value, str) or type(value) is not str for value in values):
            fail("heldout_value_not_str")
        normalized[key] = frozenset(normalize(value) for value in values)
    return normalized


def _options(rows: object, trainer: object, canaries: object, heldout: object, max_seat_share: object,
             max_importance_ratio: object, max_rows: object) -> _Options:
    if not isinstance(rows, (list, tuple)):
        fail("rows_not_sequence")
    if not isinstance(max_rows, int) or type(max_rows) is not int or not 1 <= max_rows <= MAX_GATE_ROWS:
        fail("max_rows_invalid")
    if len(rows) > max_rows:
        fail("rows_too_many")
    if type(trainer) is not str or trainer not in SUPPORTED_TRAINERS:
        fail("trainer_unsupported")
    assert isinstance(trainer, str)
    values = _canaries(canaries)
    sets = _heldout(heldout)
    share = _finite_number(max_seat_share, "max_seat_share_invalid")
    if not 0 < share <= 1:
        fail("max_seat_share_invalid")
    ratio = _finite_number(max_importance_ratio, "max_importance_ratio_invalid")
    if ratio < 1:
        fail("max_importance_ratio_invalid")
    return _Options(trainer, values, sets, share, ratio)


def _parse_rows(rows: Sequence[object]) -> tuple[list[GateRow], dict[str, list[int]]]:
    parsed: list[GateRow] = []
    strings: dict[str, list[int]] = {}
    uids: set[str] = set()
    group_rows: Counter[str] = Counter()
    seats: set[str] = set()
    total_turns = 0
    for index, row in enumerate(rows):
        record, scanned = parse_row(row)
        if record.uid in uids:
            fail("traj_uid_duplicate")
        uids.add(record.uid)
        total_turns += len(record.turns)
        if total_turns > MAX_CALL_TURNS:
            fail("call_too_many_turns")
        group_rows[record.group] += 1
        seats.add(record.seat)
        if len(group_rows) > MAX_GROUPS or group_rows[record.group] > MAX_GROUP_ROWS or len(seats) > MAX_SEATS:
            fail("cohort_bounds_exceeded")
        for text in scanned:
            holders = strings.setdefault(text, [])
            if not holders or holders[-1] != index:
                holders.append(index)
        parsed.append(record)
    assert len(parsed) == len(rows)
    return parsed, strings


def _rollout_fingerprint(row: GateRow, facts: RowFacts, mask_field: str) -> str:
    assert facts.reward is not None
    value = [row.seat, row.turns, row.source[mask_field], float(facts.reward)]
    return sha256_hex(canonical_bytes(value, allow_nan=True))


def _mark_duplicates(rows: Sequence[GateRow], facts: Sequence[RowFacts], codes: list[set[str]],
                     mask_field: str) -> None:
    members: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(rows):
        if not facts[index].codes:
            key = (row.group, _rollout_fingerprint(row, facts[index], mask_field))
            members.setdefault(key, []).append(index)
    for indices in members.values():
        keeper = min(indices, key=lambda index: rows[index].uid)
        for index in indices:
            if index != keeper:
                codes[index].add(DUPLICATE_GROUP_ROLLOUT)


def _heterogeneous(rows: Sequence[GateRow], indices: Sequence[int]) -> bool:
    baselines = {(rows[i].source["task_id"], rows[i].source["task_version"], rows[i].source["prompt_digest"])
                 for i in indices}
    policies = {str(rows[i].source["policy_version"]) for i in indices
                if rows[i].source.get("off_policy") is not True}
    return len(baselines) > 1 or len(policies) > 1


def _dominated(rows: Sequence[GateRow], facts: Sequence[RowFacts], indices: Sequence[int],
               max_share: float) -> bool:
    turns: Counter[str] = Counter()
    for index in indices:
        assert facts[index].active > 0
        turns[rows[index].seat] += facts[index].active
    return len(turns) >= 2 and max(turns.values()) > max_share * sum(turns.values())


def _collapsed(facts: Sequence[RowFacts], indices: Sequence[int]) -> bool:
    rewards = [facts[index].reward for index in indices]
    assert rewards and all(reward is not None for reward in rewards)
    finite = [float(reward) for reward in rewards if reward is not None]
    return max(finite) - min(finite) <= _ZERO_VARIANCE_SPREAD


def _mark_cohorts(rows: Sequence[GateRow], facts: Sequence[RowFacts], codes: list[set[str]],
                  max_share: float) -> None:
    by_group: dict[str, list[int]] = {}
    by_seat: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(rows):
        if not codes[index]:
            by_group.setdefault(row.group, []).append(index)
            by_seat.setdefault((row.group, row.seat), []).append(index)
    hits: list[tuple[int, str]] = []
    for indices in by_group.values():
        if _heterogeneous(rows, indices):
            hits.extend((index, HETEROGENEOUS_GROUP_BASELINE) for index in indices)
        if _dominated(rows, facts, indices, max_share):
            hits.extend((index, SEAT_DOMINANCE_SKEW) for index in indices)
    for indices in by_seat.values():
        if _collapsed(facts, indices):
            hits.extend((index, ZERO_VARIANCE_GROUP_COLLAPSE) for index in indices)
    for index, code in hits:
        codes[index].add(code)


def _summary(rows: Sequence[GateRow], facts: Sequence[RowFacts], verdicts: Sequence[RowVerdict]) -> FrozenRow:
    reason_counts: Counter[str] = Counter(code for verdict in verdicts for code in verdict.reasons)
    seat_turns: Counter[str] = Counter()
    for row, row_facts, verdict in zip(rows, facts, verdicts, strict=True):
        assert row.uid == verdict.traj_uid
        if verdict.disposition == "admitted":
            seat_turns[row.seat] += row_facts.active
    counts = Counter(verdict.disposition for verdict in verdicts)
    return FrozenRow({
        "rows": len(rows),
        "admitted": counts["admitted"],
        "quarantined": counts["quarantined"],
        "rejected": counts["rejected"],
        "groups": len({row.group for row in rows}),
        "seats": len({row.seat for row in rows}),
        "admitted_active_turns": sum(seat_turns.values()),
        "reason_counts": FrozenRow({code: reason_counts[code] for code in sorted(reason_counts)}),
        "seat_active_turns": FrozenRow({seat: seat_turns[seat] for seat in sorted(seat_turns)}),
    })


def _certificate(options: _Options, rows: Sequence[GateRow], facts: Sequence[RowFacts],
                 codes: Sequence[set[str]]) -> RlShardCertificate:
    order = sorted(range(len(rows)), key=lambda index: rows[index].uid)
    verdicts = tuple(
        RowVerdict(rows[i].uid, rows[i].row_sha256, _disposition(codes[i]), tuple(sorted(codes[i])))
        for i in order)
    by_kind = {kind: tuple(v.traj_uid for v in verdicts if v.disposition == kind) for kind in DISPOSITIONS}
    digests = "\n".join(sorted(row.row_sha256 for row in rows)).encode("ascii")
    draft = RlShardCertificate(
        schema_version=SCHEMA_VERSION, trainer=options.trainer, config=options.config(),
        input_sha256=sha256_hex(digests), admitted=by_kind["admitted"], quarantined=by_kind["quarantined"],
        rejected=by_kind["rejected"], verdicts=verdicts,
        summary=_summary([rows[i] for i in order], [facts[i] for i in order], verdicts),
        certificate_sha256="")
    return replace(draft, certificate_sha256=_certificate_sha256(draft))


def _certificate_sha256(certificate: RlShardCertificate) -> str:
    body = certificate.as_dict()
    del body["certificate_sha256"]
    return sha256_hex(canonical_bytes(body, allow_nan=False))


def _assert_postconditions(rows: Sequence[object], certificate: RlShardCertificate) -> None:
    verdicts = certificate.verdicts
    assert len(verdicts) == len(rows)
    uids = [verdict.traj_uid for verdict in verdicts]
    assert uids == sorted(set(uids))
    partition = certificate.admitted + certificate.quarantined + certificate.rejected
    assert sorted(partition) == uids
    for verdict in verdicts:
        assert verdict.reasons == tuple(sorted(set(verdict.reasons)))
        assert set(verdict.reasons) <= REASON_CODES
        assert verdict.disposition == _disposition(verdict.reasons)
        assert (verdict.disposition == "quarantined") == (bool(verdict.reasons)
                                                           and set(verdict.reasons) <= QUARANTINE_REASONS)
    assert certificate.summary["rows"] == len(rows)
    assert certificate.certificate_sha256 == _certificate_sha256(certificate)


def certify_rl_shard(
    rows: Sequence[Mapping[str, Any]], *, trainer: str,
    canaries: Mapping[str, str] | None = None,
    heldout: Mapping[str, Collection[str]] | None = None,
    max_seat_share: float = DEFAULT_MAX_SEAT_SHARE,
    max_importance_ratio: float = DEFAULT_MAX_IMPORTANCE_RATIO,
    max_rows: int = MAX_GATE_ROWS,
) -> RlShardCertificate:
    options = _options(rows, trainer, canaries, heldout, max_seat_share, max_importance_ratio, max_rows)
    parsed, strings = _parse_rows(rows)
    facts = stage_one(parsed, strings, trainer=options.trainer, canaries=options.canaries,
                      max_ratio=options.max_importance_ratio, heldout=options.heldout)
    codes = [set(row_facts.codes) for row_facts in facts]
    _mark_duplicates(parsed, facts, codes, _MASK_FIELD[options.trainer])
    _mark_cohorts(parsed, facts, codes, options.max_seat_share)
    certificate = _certificate(options, parsed, facts, codes)
    _assert_postconditions(rows, certificate)
    return certificate

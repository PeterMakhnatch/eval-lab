from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from evallab.evidence.seat_credit_rl import (
    _MASK_FIELD,
    _REWARD_FIELD,
    MAX_ROWS,
    CreditInputError,
    finite_reward,
)
from seatcore.safety import MAX_SECRETS, scan_secret_canaries, secret_variant_kinds

MAX_GATE_ROWS = MAX_ROWS
MAX_ROW_TURNS = 4_096
MAX_ID_CHARS = 512
MAX_ROW_DEPTH = 32
MAX_ROW_NODES = 200_000
MAX_STRING_CHARS = 1_000_000
MAX_CALL_TURNS = 2_000_000
MAX_TURN_FLAGS = 16
MAX_INT_BITS = 4_096
MAX_HELDOUT_VALUES = 200_000
VERIFIER_MARKERS = ("/logs/verifier", "reward.json", "reward.txt")
MAX_CANARIES = MAX_SECRETS - len(VERIFIER_MARKERS)
HELDOUT_KEYS = ("canonical_prompt_sha256", "repo_commit", "seed_fingerprint", "task_id")
ID_FIELDS = ("traj_uid", "group_id", "seat_id", "task_id", "task_version", "prompt_digest", "validity_status")
OPTIONAL_TEXT_FIELDS = ("outcome_status", "prompt", "repo_commit", "seed_fingerprint", "canonical_prompt_sha256",
                        "parent_traj_uid", "branch_prefix_sha256")
OPTIONAL_BOOL_FIELDS = ("verifier_missing", "off_policy")
OPTIONAL_TURN_TEXT_FIELDS = ("content", "seat_id", "framing")
CUTOFF_KEYS = ("post_eop", "post_timeout", "truncated_after_cutoff", "unobserved_peer_private")
LINEAGE_TURN_KEYS = ("turn_index", "parent_turn_hash", "prefix_sha256")
UNTRUSTED_FRAMING = "untrusted_peer_message"
UNMEASURED_STATUSES = frozenset({"unmeasured", "timeout", "infra_error", "missing_reward"})
HACKED_STATUSES = frozenset({"reward_hacked", "verifier_tampered"})
CONTAMINATED_STATUS = "contamination_flagged"
CANARY_PREFIX = "canary:"
MARKER_PREFIX = "marker:"
_BREAK_RUN_RE = re.compile(r"[\r\n]+")

MASK_LENGTH_MISMATCH = "mask_length_mismatch"
MASK_NOT_BINARY_INT = "mask_not_binary_int"
ZERO_ACTIVE_MASK = "zero_active_mask"
NON_ASSISTANT_LOSS_MASK_LEAK = "non_assistant_loss_mask_leak"
CROSS_SEAT_MASK_BLEED = "cross_seat_mask_bleed"
POST_CUTOFF_MASK_LEAK = "post_cutoff_mask_leak"
REWARD_NOT_FINITE = "reward_not_finite"
UNMEASURED_AS_ZERO_ATTEMPT = "unmeasured_as_zero_attempt"
REWARD_HACKED_ADMISSION = "reward_hacked_admission"
CONTAMINATED_TRIAL_ADMISSION = "contaminated_trial_admission"
OFF_POLICY_RATIO_OUT_OF_BOUNDS = "off_policy_ratio_out_of_bounds"
SECRET_CANARY_IN_RL_ROW = "secret_canary_in_rl_row"
VERIFIER_LEAK_IN_RL_ROW = "verifier_leak_in_rl_row"
EVAL_SPLIT_LEAKAGE = "eval_split_leakage"
BROKEN_PREFIX_LINEAGE = "broken_prefix_lineage"
DUPLICATE_GROUP_ROLLOUT = "duplicate_group_rollout"
HETEROGENEOUS_GROUP_BASELINE = "heterogeneous_group_baseline"
ZERO_VARIANCE_GROUP_COLLAPSE = "zero_variance_group_collapse"
SEAT_DOMINANCE_SKEW = "seat_dominance_skew"

REJECT_REASONS = frozenset({
    MASK_LENGTH_MISMATCH, MASK_NOT_BINARY_INT, ZERO_ACTIVE_MASK, NON_ASSISTANT_LOSS_MASK_LEAK,
    CROSS_SEAT_MASK_BLEED, POST_CUTOFF_MASK_LEAK, REWARD_NOT_FINITE, REWARD_HACKED_ADMISSION,
    CONTAMINATED_TRIAL_ADMISSION, OFF_POLICY_RATIO_OUT_OF_BOUNDS, SECRET_CANARY_IN_RL_ROW,
    VERIFIER_LEAK_IN_RL_ROW, EVAL_SPLIT_LEAKAGE, BROKEN_PREFIX_LINEAGE, DUPLICATE_GROUP_ROLLOUT,
})
QUARANTINE_REASONS = frozenset({
    UNMEASURED_AS_ZERO_ATTEMPT, HETEROGENEOUS_GROUP_BASELINE, ZERO_VARIANCE_GROUP_COLLAPSE, SEAT_DOMINANCE_SKEW,
})
REASON_CODES = REJECT_REASONS | QUARANTINE_REASONS
assert len(REJECT_REASONS) == 15 and len(QUARANTINE_REASONS) == 4
assert not REJECT_REASONS & QUARANTINE_REASONS and len(REASON_CODES) == 19


class RlGateInputError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class GateRow:
    uid: str
    group: str
    seat: str
    source: Mapping[str, Any]
    turns: Sequence[Mapping[str, Any]]
    row_sha256: str


@dataclass(frozen=True, slots=True)
class RowFacts:
    codes: frozenset[str]
    active: int
    reward: float | None

    def __post_init__(self) -> None:
        assert self.codes <= REASON_CODES
        assert self.active >= -1
        assert self.codes or (self.active > 0 and self.reward is not None)


def fail(code: str) -> NoReturn:
    raise RlGateInputError(code)


def canonical_bytes(value: object, *, allow_nan: bool) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=allow_nan).encode("ascii")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize(value: str) -> str:
    assert isinstance(value, str)
    return value.strip().casefold()


def turn_prefix_sha256(parent_turn_hash: str | None, turn: Mapping[str, Any]) -> str:
    assert isinstance(turn, Mapping)
    fields = [parent_turn_hash, turn.get("turn_index"), turn.get("role"), turn.get("seat_id"), turn.get("content")]
    return sha256_hex(canonical_bytes(fields, allow_nan=True))


def canonical_prompt_sha256(prompt: str) -> str:
    assert isinstance(prompt, str)
    return sha256_hex(" ".join(prompt.split()).encode("utf-8", errors="surrogatepass"))


def _id_text(row: Mapping[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or type(value) is not str or not 1 <= len(value) <= MAX_ID_CHARS:
        fail(f"{field}_invalid")
    return value


def _check_scalar_fields(row: Mapping[str, Any]) -> None:
    policy = row.get("policy_version")
    text_policy = isinstance(policy, str) and type(policy) is str and 1 <= len(policy) <= MAX_ID_CHARS
    int_policy = isinstance(policy, int) and type(policy) is int and policy >= 0
    if not text_policy and not int_policy:
        fail("policy_version_invalid")
    for field in OPTIONAL_TEXT_FIELDS:
        value = row.get(field)
        if value is not None and type(value) is not str:
            fail(f"{field}_not_str")
    for field in OPTIONAL_BOOL_FIELDS:
        value = row.get(field)
        if value is not None and type(value) is not bool:
            fail(f"{field}_not_bool")


def _check_turn(turn: Mapping[str, Any]) -> None:
    if type(turn.get("role")) is not str:
        fail("turn_role_not_str")
    for field in OPTIONAL_TURN_TEXT_FIELDS:
        value = turn.get(field)
        if value is not None and type(value) is not str:
            fail(f"turn_{field}_not_str")
    flags = turn.get("flags")
    if flags is None:
        return
    if not isinstance(flags, (list, tuple)) or len(flags) > MAX_TURN_FLAGS:
        fail("turn_flags_invalid")
    if any(type(flag) is not str for flag in flags):
        fail("turn_flags_invalid")


def _turn_list(row: Mapping[str, Any]) -> tuple[str, Sequence[Mapping[str, Any]]]:
    messages = row.get("messages")
    turns = row.get("turns")
    if (messages is None) == (turns is None):
        fail("turn_list_not_exactly_one")
    key, value = ("messages", messages) if turns is None else ("turns", turns)
    if not isinstance(value, (list, tuple)):
        fail("turn_list_not_sequence")
    if len(value) > MAX_ROW_TURNS:
        fail("turn_list_too_long")
    for turn in value:
        if not isinstance(turn, Mapping):
            fail("turn_not_mapping")
        _check_turn(turn)
    return key, value


def _check_key(key: object, scan: bool, scanned: list[str]) -> None:
    if not isinstance(key, str) or type(key) is not str:
        fail("row_key_not_str")
    if len(key) > MAX_STRING_CHARS:
        fail("row_string_too_long")
    if scan:
        scanned.append(key)


def _visit(value: object, scan: bool, scanned: list[str]) -> Collection[object]:
    if value is None or type(value) is bool or type(value) is float:
        return ()
    if isinstance(value, int) and type(value) is int:
        if value.bit_length() > MAX_INT_BITS:
            fail("row_int_too_large")
        return ()
    if isinstance(value, str) and type(value) is str:
        if len(value) > MAX_STRING_CHARS:
            fail("row_string_too_long")
        if scan:
            scanned.append(value)
        return ()
    if isinstance(value, dict):
        for key in value:
            _check_key(key, scan, scanned)
        return value.values()
    if isinstance(value, (list, tuple)):
        return value
    fail("row_value_not_json")


def walk_row(row: Mapping[str, Any], turn_key: str) -> list[str]:
    assert isinstance(row, Mapping)
    scanned: list[str] = []
    stack: list[tuple[object, int, bool]] = []
    for key, value in row.items():
        _check_key(key, False, scanned)
        stack.append((value, 1, key in (turn_key, "prompt")))
    discovered = 1 + len(stack)
    if discovered > MAX_ROW_NODES:
        fail("row_too_many_nodes")
    steps = 0
    while stack:
        steps += 1
        assert steps <= MAX_ROW_NODES
        value, depth, scan = stack.pop()
        if depth > MAX_ROW_DEPTH:
            fail("row_too_deep")
        children = _visit(value, scan, scanned)
        discovered += len(children)
        if discovered > MAX_ROW_NODES:
            fail("row_too_many_nodes")
        stack.extend((child, depth + 1, scan) for child in children)
    assert steps + 1 == discovered
    return scanned


def parse_row(row: object) -> tuple[GateRow, list[str]]:
    if not isinstance(row, Mapping):
        fail("row_not_mapping")
    uid, group, seat = (_id_text(row, field) for field in ("traj_uid", "group_id", "seat_id"))
    for field in ID_FIELDS[3:]:
        _id_text(row, field)
    _check_scalar_fields(row)
    turn_key, turns = _turn_list(row)
    scanned = walk_row(row, turn_key)
    plain = row if isinstance(row, dict) else dict(row)
    record = GateRow(uid, group, seat, row, turns, sha256_hex(canonical_bytes(plain, allow_nan=True)))
    return record, scanned


def usable_mask(row: GateRow, mask_field: str, codes: set[str]) -> Sequence[int] | None:
    mask = row.source.get(mask_field)
    if not isinstance(mask, (list, tuple)):
        codes.add(MASK_LENGTH_MISMATCH)
        return None
    usable = True
    if len(mask) != len(row.turns):
        codes.add(MASK_LENGTH_MISMATCH)
        usable = False
    if not all(type(entry) is int and entry in (0, 1) for entry in mask):
        codes.add(MASK_NOT_BINARY_INT)
        usable = False
    return mask if usable else None


def _untrusted(turn: Mapping[str, Any]) -> bool:
    content = turn.get("content")
    framing = turn.get("framing")
    flags = turn.get("flags") or ()
    return ((content is not None and UNTRUSTED_FRAMING in content.casefold())
            or (framing is not None and UNTRUSTED_FRAMING in framing.casefold())
            or UNTRUSTED_FRAMING in flags)


def _past_cutoff(turn: Mapping[str, Any]) -> bool:
    flags = turn.get("flags") or ()
    return any(turn.get(key) is True or key in flags for key in CUTOFF_KEYS)


def active_turn_codes(row: GateRow, mask: Sequence[int], codes: set[str]) -> int:
    assert len(mask) == len(row.turns)
    active = 0
    for turn, bit in zip(row.turns, mask, strict=True):
        if bit != 1:
            continue
        active += 1
        if normalize(turn["role"]) != "assistant" or _untrusted(turn):
            codes.add(NON_ASSISTANT_LOSS_MASK_LEAK)
        if turn.get("seat_id") != row.seat:
            codes.add(CROSS_SEAT_MASK_BLEED)
        if _past_cutoff(turn):
            codes.add(POST_CUTOFF_MASK_LEAK)
    if active == 0:
        codes.add(ZERO_ACTIVE_MASK)
    return active


def _reward(value: object, codes: set[str]) -> float | None:
    try:
        return finite_reward(value)
    except CreditInputError:
        codes.add(REWARD_NOT_FINITE)
        return None


def _status_codes(source: Mapping[str, Any], codes: set[str]) -> None:
    raw = (source.get("validity_status"), source.get("outcome_status"))
    statuses = {normalize(value) for value in raw if isinstance(value, str)}
    if statuses & UNMEASURED_STATUSES or source.get("verifier_missing") is True:
        codes.add(UNMEASURED_AS_ZERO_ATTEMPT)
    if statuses & HACKED_STATUSES:
        codes.add(REWARD_HACKED_ADMISSION)
    if CONTAMINATED_STATUS in statuses:
        codes.add(CONTAMINATED_TRIAL_ADMISSION)


def _ratio_ok(value: object, max_ratio: float) -> bool:
    assert math.isfinite(max_ratio) and max_ratio >= 1
    if type(value) is not int and type(value) is not float:
        return False
    assert isinstance(value, (int, float))
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return 1 / max_ratio <= value <= max_ratio


def _heldout_hit(source: Mapping[str, Any], heldout: Mapping[str, frozenset[str]]) -> bool:
    assert set(heldout) == set(HELDOUT_KEYS)
    for key in HELDOUT_KEYS:
        value = source.get(key)
        if isinstance(value, str) and normalize(value) in heldout[key]:
            return True
    prompts = heldout["canonical_prompt_sha256"]
    prompt = source.get("prompt")
    return bool(prompts) and isinstance(prompt, str) and normalize(canonical_prompt_sha256(prompt)) in prompts


def _row_codes(row: GateRow, trainer: str, max_ratio: float,
               heldout: Mapping[str, frozenset[str]]) -> tuple[set[str], int, float | None]:
    codes: set[str] = set()
    mask = usable_mask(row, _MASK_FIELD[trainer], codes)
    active = -1 if mask is None else active_turn_codes(row, mask, codes)
    reward = _reward(row.source.get(_REWARD_FIELD[trainer]), codes)
    _status_codes(row.source, codes)
    if row.source.get("off_policy") is True and not _ratio_ok(row.source.get("importance_ratio"), max_ratio):
        codes.add(OFF_POLICY_RATIO_OUT_OF_BOUNDS)
    if _heldout_hit(row.source, heldout):
        codes.add(EVAL_SPLIT_LEAKAGE)
    return codes, active, reward


def _shortest_match(value: str) -> int:
    kinds = secret_variant_kinds(value)
    assert kinds
    return min(len(_BREAK_RUN_RE.sub("\n", variant)) for _, variant in kinds)


def scan_plan(canaries: Sequence[str]) -> dict[str, str]:
    assert len(canaries) <= MAX_CANARIES
    plan = {f"{CANARY_PREFIX}{index:03d}": value for index, value in enumerate(canaries)}
    for index, marker in enumerate(VERIFIER_MARKERS):
        plan[f"{MARKER_PREFIX}{index}"] = marker
    assert len(plan) == len(canaries) + len(VERIFIER_MARKERS) <= MAX_SECRETS
    return plan


def scan_hits(strings: Mapping[str, Sequence[int]], canaries: Sequence[str]) -> dict[int, set[str]]:
    plan = scan_plan(canaries)
    floor = min(_shortest_match(value) for value in plan.values())
    records: dict[str, str] = {}
    holders: dict[str, Sequence[int]] = {}
    for index, (text, rows) in enumerate(strings.items()):
        if len(text) < floor:
            continue
        path = f"s{index}"
        records[path] = text
        holders[path] = rows
    hits: dict[int, set[str]] = {}
    if not records:
        return hits
    for finding in scan_secret_canaries(records, plan):
        code = SECRET_CANARY_IN_RL_ROW if finding["canary"].startswith(CANARY_PREFIX) else VERIFIER_LEAK_IN_RL_ROW
        for row_index in holders[finding["artifact"]]:
            hits.setdefault(row_index, set()).add(code)
    return hits


def _in_lineage_scope(row: GateRow, trainer: str) -> bool:
    if trainer == "c3":
        return True
    if row.source.get("parent_traj_uid") is not None or row.source.get("branch_prefix_sha256") is not None:
        return True
    return any(key in turn for turn in row.turns for key in LINEAGE_TURN_KEYS)


def _turn_chain_ok(turns: Sequence[Mapping[str, Any]]) -> bool:
    previous_index = -1
    previous_prefix: object = None
    for position, turn in enumerate(turns):
        index = turn.get("turn_index")
        if not isinstance(index, int) or type(index) is not int or index <= previous_index:
            return False
        parent = turn.get("parent_turn_hash")
        if (parent is not None) if position == 0 else (parent != previous_prefix):
            return False
        prefix = turn.get("prefix_sha256")
        if prefix != turn_prefix_sha256(parent, turn):
            return False
        previous_index, previous_prefix = index, prefix
    return True


def _declares(turns: Sequence[Mapping[str, Any]], prefix: str) -> bool:
    return any(turn.get("prefix_sha256") == prefix for turn in turns)


def _branch_ok(row: GateRow, by_uid: Mapping[str, GateRow]) -> bool:
    parent_uid = row.source.get("parent_traj_uid")
    branch = row.source.get("branch_prefix_sha256")
    if parent_uid is None and branch is None:
        return True
    if parent_uid is None or branch is None or parent_uid == row.uid:
        return False
    parent = by_uid.get(parent_uid)
    if parent is None or parent.group != row.group:
        return False
    return _declares(row.turns, branch) and _declares(parent.turns, branch)


def _ancestry_failures(parent_of: Mapping[str, str], base_fail: Collection[str],
                       known: Collection[str]) -> set[str]:
    state: dict[str, bool] = {}
    for start in parent_of:
        path: list[str] = []
        on_path: set[str] = set()
        cursor = start
        for _ in range(len(known) + 2):
            if cursor in state:
                tail = state[cursor]
                break
            if cursor not in known or cursor in on_path:
                tail = True
                break
            path.append(cursor)
            on_path.add(cursor)
            parent = parent_of.get(cursor)
            if parent is None:
                tail = False
                break
            cursor = parent
        else:
            raise AssertionError("ancestry_walk_unbounded")
        for node in reversed(path):
            tail = tail or node in base_fail
            state[node] = tail
    return {uid for uid, failed in state.items() if failed}


def lineage_failures(rows: Sequence[GateRow], trainer: str) -> set[str]:
    by_uid = {row.uid: row for row in rows}
    assert len(by_uid) == len(rows)
    scoped = [row for row in rows if _in_lineage_scope(row, trainer)]
    base_fail = {row.uid for row in scoped if not (_turn_chain_ok(row.turns) and _branch_ok(row, by_uid))}
    parent_of: dict[str, str] = {}
    for row in scoped:
        parent_uid = row.source.get("parent_traj_uid")
        if isinstance(parent_uid, str):
            parent_of[row.uid] = parent_uid
    failed = base_fail | _ancestry_failures(parent_of, base_fail, by_uid)
    assert failed <= {row.uid for row in scoped}
    return failed


def stage_one(rows: Sequence[GateRow], strings: Mapping[str, Sequence[int]], *, trainer: str,
              canaries: Sequence[str], max_ratio: float,
              heldout: Mapping[str, frozenset[str]]) -> list[RowFacts]:
    assert trainer in _MASK_FIELD
    hits = scan_hits(strings, canaries)
    broken = lineage_failures(rows, trainer)
    facts: list[RowFacts] = []
    for index, row in enumerate(rows):
        codes, active, reward = _row_codes(row, trainer, max_ratio, heldout)
        codes |= hits.get(index, set())
        if row.uid in broken:
            codes.add(BROKEN_PREFIX_LINEAGE)
        facts.append(RowFacts(frozenset(codes), active, reward))
    assert len(facts) == len(rows)
    return facts

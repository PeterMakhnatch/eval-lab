from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

from seatcore.chain import canonical_json, parse_strict_json, validate_json_tree

EXECUTION_MODES = ("code_first", "function_calling")
STEP_DISCIPLINES = ("free", "one_tool_per_step")
SHORTLISTER_STRATEGIES = ("lexical", "selector", "hybrid")
SCHEMA_KINDS = ("scalar", "json_object", "string_list")
MAX_TOP_K = 256
MAX_TOOLS = 4096
MAX_PARAMS = 32
MAX_POLICY_TAGS = 16
MAX_ID_CHARS = 96
MAX_NAME_CHARS = 256
MAX_TEXT_CHARS = 4096
MAX_RETRIES = 8
MAX_PRIORITY = 1_000_000
MAX_STEPS = 256
MAX_CALLS_PER_STEP = 32
MAX_CALLS = 1024
MAX_ATTEMPTS = 64
MAX_ANSWER_CHARS = 65_536
MAX_SCALAR_CHARS = 1024
MAX_LIST_ITEMS = 256
MAX_OBSERVATIONS = 512
MAX_OBSERVED_NODES = 100_000
MAX_DIGEST_NODES = 1_000_000
MAX_FENCE_PASSES = 2
MAX_DETAIL_CHARS = 240
NAME_WEIGHT = 3
TEXT_WEIGHT = 5
SCHEMA_WEIGHT = 2
NEAR_DUPLICATE_NAME_PERMILLE = 600
NEAR_DUPLICATE_SCHEMA_PERMILLE = 500
ANSWER_WRAPPER_KEYS = ("answer", "final_answer")
SPECULATIVE_BATCH = "speculative_batch"
UNKNOWN_TOOL = "unknown_tool"
UNAUTHORIZED_POLICY_TAG = "unauthorized_policy_tag"
UNKNOWN_PARAM = "unknown_param"
INTRA_STEP_FORWARD = "intra_step_forward"
UNOBSERVED_FORWARD = "unobserved_forward"
ANSWERED = "answered"
FALLBACK = "fallback"
REASON_OK = "ok"
RUN_FAILED = "run_failed"
RETRY_BUDGET_EXHAUSTED = "retry_budget_exhausted"
MISSING_OUTPUT = "missing_output"
EMPTY_ANSWER = "empty_answer"
SCHEMA_MISMATCH = "schema_mismatch"
UNGROUNDED = "ungrounded"
FALLBACK_REASONS = (RUN_FAILED, RETRY_BUDGET_EXHAUSTED)

_ID_RE = re.compile(r"[a-z0-9][a-z0-9_.:-]*")
_PARAM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_FENCE = "```"
_FENCE_INFO_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_+-")
_STEP_KEYS = frozenset({"step_id", "calls"})
_CALL_KEYS = frozenset({"call_id", "tool_id", "args", "observed"})
_OBSERVATION_KEYS = frozenset({"call_id", "tool_id", "output"})
_KNOB_CHOICES = (("execution_mode", EXECUTION_MODES), ("step_discipline", STEP_DISCIPLINES), ("shortlister_strategy", SHORTLISTER_STRATEGIES), ("schema_kind", SCHEMA_KINDS))
_SCHEMA_TYPES: dict[str, tuple[type, ...]] = {"scalar": (str, int, float), "json_object": (dict,), "string_list": (list,)}

class HarnessConfigError(ValueError):
    pass

def _check(holds: bool, message: str) -> None:
    if not holds:
        raise HarnessConfigError(message)

def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)

def _identifier(value: Any, label: str) -> str:
    valid = isinstance(value, str) and len(value) <= MAX_ID_CHARS and _ID_RE.fullmatch(value) is not None
    _check(valid, f"{label} is not a lowercase identifier of at most {MAX_ID_CHARS} chars")
    return value

def _text(value: Any, label: str, limit: int, *, blank_ok: bool) -> None:
    _check(isinstance(value, str) and len(value) <= limit, f"{label} must be a str of at most {limit} chars")
    _check(blank_ok or bool(value.strip()), f"{label} must not be blank")

def _unique_names(values: Any, label: str, limit: int, pattern: re.Pattern[str]) -> None:
    _check(isinstance(values, tuple) and len(values) <= limit, f"{label} must be a tuple of at most {limit} names")
    for value in values:
        _check(isinstance(value, str) and len(value) <= MAX_ID_CHARS and pattern.fullmatch(value) is not None, f"{label} has an invalid entry")
    _check(len(set(values)) == len(values), f"{label} has duplicate entries")

@dataclass(frozen=True)
class ToolSpec:
    tool_id: str
    name: str
    description: str
    param_names: tuple[str, ...]
    policy_tags: tuple[str, ...]

    def __post_init__(self) -> None:
        _identifier(self.tool_id, "tool_id")
        _text(self.name, "tool name", MAX_NAME_CHARS, blank_ok=False)
        _text(self.description, "tool description", MAX_TEXT_CHARS, blank_ok=True)
        _unique_names(self.param_names, "param_names", MAX_PARAMS, _PARAM_RE)
        _unique_names(self.policy_tags, "policy_tags", MAX_POLICY_TAGS, _ID_RE)

    def as_dict(self) -> dict[str, Any]:
        params, tags = sorted(self.param_names), sorted(self.policy_tags)
        return {"tool_id": self.tool_id, "name": self.name, "description": self.description, "param_names": params, "policy_tags": tags}

@dataclass(frozen=True)
class HarnessProfile:
    execution_mode: str
    step_discipline: str
    shortlister_strategy: str
    top_k: int
    schema_kind: str
    require_observed_provenance: bool
    max_retries: int
    allowed_policy_tags: tuple[str, ...]

    def __post_init__(self) -> None:
        for label, choices in _KNOB_CHOICES:
            value = getattr(self, label)
            _check(isinstance(value, str) and value in choices, f"{label} must be one of {choices}")
        _check(_is_int(self.top_k) and 1 <= self.top_k <= MAX_TOP_K, f"top_k must be an int in 1..{MAX_TOP_K}")
        _check(_is_int(self.max_retries) and 0 <= self.max_retries <= MAX_RETRIES, f"max_retries must be an int in 0..{MAX_RETRIES}")
        _check(isinstance(self.require_observed_provenance, bool), "require_observed_provenance must be a bool")
        _unique_names(self.allowed_policy_tags, "allowed_policy_tags", MAX_POLICY_TAGS, _ID_RE)

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "allowed_policy_tags": sorted(self.allowed_policy_tags)}

@dataclass(frozen=True)
class Shortlist:
    strategy: str
    tool_ids: tuple[str, ...]
    scores: tuple[int, ...]
    near_duplicate_pairs: tuple[tuple[str, str], ...]
    catalog_size: int
    digest: str

@dataclass(frozen=True)
class Finding:
    code: str
    step_id: str
    call_id: str
    detail: str

@dataclass(frozen=True)
class HarnessAudit:
    ok: bool
    violations: tuple[Finding, ...]
    warnings: tuple[Finding, ...]
    step_count: int
    call_count: int
    digest: str

@dataclass(frozen=True)
class FinalAnswer:
    status: str
    reason: str
    answer_json: str | None
    attempts_used: int
    rejections: tuple[tuple[int, str, str], ...]
    digest: str

    def as_record(self) -> dict[str, Any]:
        verdict = {"status": self.status, "reason": self.reason, "answer_json": self.answer_json}
        return {**verdict, "attempts_used": self.attempts_used, "rejections": self.rejections}

def _require_profile(profile: Any) -> None:
    _check(type(profile) is HarnessProfile, "profile must be a HarnessProfile")
    profile.__post_init__()

def _catalog_index(catalog: Any) -> dict[str, ToolSpec]:
    _check(isinstance(catalog, (list, tuple)) and 1 <= len(catalog) <= MAX_TOOLS, f"catalog must be a list or tuple of 1..{MAX_TOOLS} tools")
    index: dict[str, ToolSpec] = {}
    for tool in catalog:
        _check(type(tool) is ToolSpec, "catalog entry is not a ToolSpec")
        tool.__post_init__()
        _check(tool.tool_id not in index, f"duplicate tool_id {tool.tool_id!r}")
        index[tool.tool_id] = tool
    return {tool_id: index[tool_id] for tool_id in sorted(index)}

def _digest(payload: Mapping[str, Any]) -> str:
    try:
        encoded = canonical_json(payload, ensure_ascii=True, max_nodes=MAX_DIGEST_NODES)
    except (TypeError, ValueError) as exc:
        raise HarnessConfigError(f"input is not canonical JSON: {exc}") from None
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()

def _catalog_sha256(tools: Mapping[str, ToolSpec]) -> str:
    hasher = hashlib.sha256()
    for tool in tools.values():
        hasher.update(canonical_json(tool.as_dict(), ensure_ascii=True).encode("ascii") + b"\n")
    return hasher.hexdigest()

def _tokens(text: str) -> frozenset[str]:
    return frozenset(_TOKEN_RE.findall(text.lower()))

def _trigrams(text: str) -> frozenset[str]:
    padded = f" {' '.join(_TOKEN_RE.findall(text.lower()))} "
    return frozenset(padded[index : index + 3] for index in range(len(padded) - 2))

def _permille(left: frozenset[str], right: frozenset[str]) -> int:
    union = len(left | right)
    return 1000 * len(left & right) // union if union else 0

def _coverage(part: frozenset[str], whole: frozenset[str]) -> int:
    return 1000 * len(part & whole) // len(part) if part else 0

def _lexical_score(query_tokens: frozenset[str], query_trigrams: frozenset[str], tool: ToolSpec) -> int:
    text_tokens = _tokens(f"{tool.name} {tool.description}")
    param_tokens = _tokens(" ".join(tool.param_names))
    name_score, text_score = _permille(query_trigrams, _trigrams(tool.name)), _coverage(query_tokens, text_tokens)
    score = NAME_WEIGHT * name_score + TEXT_WEIGHT * text_score + SCHEMA_WEIGHT * _coverage(param_tokens, query_tokens)
    assert 0 <= score <= 1000 * (NAME_WEIGHT + TEXT_WEIGHT + SCHEMA_WEIGHT)
    return score

def _rank(scored: list[tuple[int, str]], top_k: int) -> list[tuple[int, str]]:
    return sorted(scored, key=lambda pair: (-pair[0], pair[1]))[:top_k]

def _rerank(ranked: list[tuple[int, str]], priorities: Mapping[str, int]) -> list[tuple[int, str]]:
    return sorted(ranked, key=lambda pair: (-priorities.get(pair[1], 0), -pair[0], pair[1]))

def _selector_priorities(raw: Any, tools: Mapping[str, ToolSpec]) -> dict[str, int] | None:
    if raw is None:
        return None
    _check(isinstance(raw, Mapping) and len(raw) <= len(tools), "selector_priority must map catalog tool ids to ints")
    for tool_id, priority in raw.items():
        _check(isinstance(tool_id, str) and tool_id in tools, "selector_priority names a tool outside the catalog")
        _check(_is_int(priority) and 0 <= priority <= MAX_PRIORITY, f"selector priority must be an int in 0..{MAX_PRIORITY}")
    return {tool_id: raw[tool_id] for tool_id in sorted(raw)}

def _near_duplicates(selected: Sequence[ToolSpec]) -> tuple[tuple[str, str], ...]:
    assert len(selected) <= MAX_TOP_K
    features = sorted(((tool.tool_id, _trigrams(tool.name), frozenset(tool.param_names)) for tool in selected), key=lambda feature: feature[0])
    pairs: list[tuple[str, str]] = []
    for left in range(len(features)):
        left_id, left_name, left_params = features[left]
        for right in range(left + 1, len(features)):
            right_id, right_name, right_params = features[right]
            if _permille(left_name, right_name) < NEAR_DUPLICATE_NAME_PERMILLE:
                continue
            schema = _permille(left_params, right_params) if left_params or right_params else 1000
            if schema >= NEAR_DUPLICATE_SCHEMA_PERMILLE:
                pairs.append((left_id, right_id))
    return tuple(pairs)

def shortlist_tools(query: str, catalog: Sequence[ToolSpec], profile: HarnessProfile, selector_priority: Mapping[str, int] | None = None) -> Shortlist:
    _require_profile(profile)
    _text(query, "query", MAX_TEXT_CHARS, blank_ok=False)
    tools = _catalog_index(catalog)
    priorities = _selector_priorities(selector_priority, tools)
    strategy = profile.shortlister_strategy
    _check(strategy == "lexical" or priorities is not None, f"{strategy} shortlister needs selector_priority")
    ranks = {} if strategy == "lexical" or priorities is None else priorities
    if strategy == "selector":
        scored = [(ranks.get(tool_id, 0), tool_id) for tool_id in tools]
    else:
        query_tokens, query_trigrams = _tokens(query), _trigrams(query)
        scored = [(_lexical_score(query_tokens, query_trigrams, tool), tool_id) for tool_id, tool in tools.items()]
    ranked = _rank(scored, profile.top_k)
    if strategy == "hybrid":
        ranked = _rerank(ranked, ranks)
    tool_ids = tuple(tool_id for _, tool_id in ranked)
    scores = tuple(score for score, _ in ranked)
    assert len(tool_ids) == min(profile.top_k, len(tools)) == len(set(tool_ids))
    pairs = _near_duplicates([tools[tool_id] for tool_id in tool_ids])
    inputs = {"profile": profile.as_dict(), "query": query, "catalog_sha256": _catalog_sha256(tools), "selector_priority": ranks}
    digest = _digest({"kind": "shortlist", **inputs, "tool_ids": tool_ids, "scores": scores, "near_duplicate_pairs": pairs})
    return Shortlist(strategy, tool_ids, scores, pairs, len(tools), digest)

def _normalize_arg(value: Any) -> Any:
    if isinstance(value, Mapping):
        _check(set(value) == {"ref"}, "argument reference must be exactly {'ref': call_id}")
        return {"ref": _identifier(value["ref"], "argument reference")}
    scalar = value is None or isinstance(value, (bool, int, float, str))
    finite = not isinstance(value, float) or math.isfinite(value)
    bounded = not isinstance(value, str) or len(value) <= MAX_TEXT_CHARS
    _check(scalar and finite and bounded, "argument value must be a bounded JSON scalar or a reference")
    return value

def _normalize_call(raw: Any, seen: set[str]) -> dict[str, Any]:
    _check(isinstance(raw, Mapping) and set(raw) == _CALL_KEYS, "call must have exactly call_id, tool_id, args, observed")
    call_id = _identifier(raw["call_id"], "call_id")
    _check(call_id not in seen, f"duplicate call_id {call_id!r}")
    seen.add(call_id)
    tool_id = _identifier(raw["tool_id"], "call tool_id")
    _check(isinstance(raw["observed"], bool), "call observed flag must be a bool")
    args = raw["args"]
    _check(isinstance(args, Mapping) and len(args) <= MAX_PARAMS, f"call args must map at most {MAX_PARAMS} names")
    for name in args:
        _check(isinstance(name, str) and len(name) <= MAX_ID_CHARS and _PARAM_RE.fullmatch(name) is not None, "argument name is not a valid parameter name")
    clean = {name: _normalize_arg(args[name]) for name in sorted(args)}
    return {"call_id": call_id, "tool_id": tool_id, "args": clean, "observed": raw["observed"]}

def _normalize_steps(steps: Any) -> list[dict[str, Any]]:
    _check(isinstance(steps, (list, tuple)) and len(steps) <= MAX_STEPS, f"steps must be a list of at most {MAX_STEPS} steps")
    step_ids: set[str] = set()
    call_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for raw in steps:
        _check(isinstance(raw, Mapping) and set(raw) == _STEP_KEYS, "step must have exactly step_id and calls")
        step_id = _identifier(raw["step_id"], "step_id")
        _check(step_id not in step_ids, f"duplicate step_id {step_id!r}")
        step_ids.add(step_id)
        calls = raw["calls"]
        _check(isinstance(calls, (list, tuple)) and len(calls) <= MAX_CALLS_PER_STEP, f"step calls must be a list of at most {MAX_CALLS_PER_STEP} calls")
        normalized.append({"step_id": step_id, "calls": [_normalize_call(call, call_ids) for call in calls]})
        _check(len(call_ids) <= MAX_CALLS, f"run has more than {MAX_CALLS} calls")
    return normalized

def _batch_is_speculative(profile: HarnessProfile, call_count: int) -> bool:
    strict = profile.execution_mode == "function_calling" and profile.step_discipline == "one_tool_per_step"
    return strict and call_count > 1

def _unauthorized_tags(tool: ToolSpec, allowed: frozenset[str]) -> list[str]:
    return sorted(set(tool.policy_tags) - allowed)

def _forward_code(source_step: int, source_observed: bool, step_index: int) -> str | None:
    assert 0 <= source_step <= step_index
    if source_step == step_index:
        return INTRA_STEP_FORWARD
    return None if source_observed else UNOBSERVED_FORWARD

def _call_findings(step_id: str, call: Mapping[str, Any], tools: Mapping[str, ToolSpec], allowed: frozenset[str]) -> list[Finding]:
    call_id = call["call_id"]
    tool = tools.get(call["tool_id"])
    if tool is None:
        return [Finding(UNKNOWN_TOOL, step_id, call_id, call["tool_id"])]
    findings: list[Finding] = []
    denied = _unauthorized_tags(tool, allowed)
    if denied:
        findings.append(Finding(UNAUTHORIZED_POLICY_TAG, step_id, call_id, ",".join(denied)))
    for name in call["args"]:
        if name not in tool.param_names:
            findings.append(Finding(UNKNOWN_PARAM, step_id, call_id, name))
    return findings

def _forward_findings(step_id: str, step_index: int, call: Mapping[str, Any], produced: Mapping[str, tuple[int, bool]]) -> list[Finding]:
    findings: list[Finding] = []
    for name, value in call["args"].items():
        if not isinstance(value, dict):
            continue
        source = produced.get(value["ref"])
        if source is None:
            raise HarnessConfigError(f"call {call['call_id']!r} references unknown or later call {value['ref']!r}")
        code = _forward_code(source[0], source[1], step_index)
        if code is not None:
            findings.append(Finding(code, step_id, call["call_id"], f"{name}<-{value['ref']}"))
    return findings

def _finding_rows(findings: Sequence[Finding]) -> list[list[str]]:
    return [[finding.code, finding.step_id, finding.call_id, finding.detail] for finding in findings]

def audit_harness_run(steps: Sequence[Mapping[str, Any]], catalog: Sequence[ToolSpec], profile: HarnessProfile) -> HarnessAudit:
    _require_profile(profile)
    tools = _catalog_index(catalog)
    normalized = _normalize_steps(steps)
    allowed = frozenset(profile.allowed_policy_tags)
    observation_required = profile.step_discipline == "one_tool_per_step"
    violations: list[Finding] = []
    warnings: list[Finding] = []
    produced: dict[str, tuple[int, bool]] = {}
    for step_index, step in enumerate(normalized):
        step_id, calls = step["step_id"], step["calls"]
        if _batch_is_speculative(profile, len(calls)):
            violations.append(Finding(SPECULATIVE_BATCH, step_id, "", f"{len(calls)} calls in one step"))
        for call in calls:
            violations.extend(_call_findings(step_id, call, tools, allowed))
            forwards = _forward_findings(step_id, step_index, call, produced)
            (violations if observation_required else warnings).extend(forwards)
            produced[call["call_id"]] = (step_index, call["observed"])
    assert len(produced) <= MAX_CALLS and not (observation_required and warnings)
    inputs = {"profile": profile.as_dict(), "catalog_sha256": _catalog_sha256(tools), "steps": normalized}
    digest = _digest({"kind": "audit", **inputs, "violations": _finding_rows(violations), "warnings": _finding_rows(warnings)})
    return HarnessAudit(not violations, tuple(violations), tuple(warnings), len(normalized), len(produced), digest)

def clean_answer_text(raw: str) -> str:
    text = raw.strip()
    for _ in range(MAX_FENCE_PASSES):
        fenced = len(text) >= 2 * len(_FENCE) and text.startswith(_FENCE) and text.endswith(_FENCE)
        if not fenced:
            break
        body = text[len(_FENCE) : -len(_FENCE)]
        head, newline, rest = body.partition("\n")
        info = head.removesuffix("\r").rstrip(" \t")
        if newline and all(char in _FENCE_INFO_CHARS for char in info):
            body = rest
        text = body.strip()
    return text

def _parse_candidate(text: str, schema_kind: str) -> Any:
    try:
        value = parse_strict_json(text)
    except ValueError:
        return text
    if isinstance(value, dict) and len(value) == 1:
        key, inner = next(iter(value.items()))
        if key in ANSWER_WRAPPER_KEYS and isinstance(inner, _SCHEMA_TYPES[schema_kind]):
            return inner
    return value

def _validate_schema(value: Any, schema_kind: str) -> tuple[str, Any]:
    if schema_kind == "scalar":
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return EMPTY_ANSWER, None
            single_line = "\n" not in text and "\r" not in text and len(text) <= MAX_SCALAR_CHARS
            return (REASON_OK, text) if single_line else (SCHEMA_MISMATCH, None)
        return (REASON_OK, value) if isinstance(value, (int, float)) else (SCHEMA_MISMATCH, None)
    if schema_kind == "json_object":
        if not isinstance(value, dict):
            return SCHEMA_MISMATCH, None
        return (REASON_OK, value) if value else (EMPTY_ANSWER, None)
    assert schema_kind == "string_list"
    shaped = isinstance(value, list) and len(value) <= MAX_LIST_ITEMS and all(isinstance(item, str) and item.strip() for item in value)
    if not shaped:
        return SCHEMA_MISMATCH, None
    return (REASON_OK, [item.strip() for item in value]) if value else (EMPTY_ANSWER, None)

def _atom_key(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    _check(isinstance(value, str), "JSON leaf has an unsupported type")
    return " ".join(value.casefold().split()) or None

def _leaf_keys(root: Any) -> set[str]:
    keys: set[str] = set()
    stack: list[Any] = [root]
    visited = 0
    while stack:
        visited += 1
        assert visited <= MAX_DIGEST_NODES
        node = stack.pop()
        if isinstance(node, dict):
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
        else:
            key = _atom_key(node)
            if key is not None:
                keys.add(key)
    return keys

def _observed_pool(observations: Any, tools: Mapping[str, ToolSpec]) -> tuple[list[dict[str, Any]], frozenset[str]]:
    _check(isinstance(observations, (list, tuple)) and len(observations) <= MAX_OBSERVATIONS, f"observations must be a list of at most {MAX_OBSERVATIONS} records")
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in observations:
        _check(isinstance(raw, Mapping) and set(raw) == _OBSERVATION_KEYS, "observation must have exactly call_id, tool_id, output")
        call_id = _identifier(raw["call_id"], "observation call_id")
        _check(call_id not in seen, f"duplicate observation call_id {call_id!r}")
        seen.add(call_id)
        tool_id = _identifier(raw["tool_id"], "observation tool_id")
        _check(tool_id in tools, f"observation {call_id!r} names a tool outside the catalog")
        records.append({"call_id": call_id, "tool_id": tool_id, "output": raw["output"]})
    try:
        validate_json_tree([record["output"] for record in records], max_nodes=MAX_OBSERVED_NODES)
    except ValueError as exc:
        raise HarnessConfigError(f"observation outputs are not bounded JSON: {exc}") from None
    pool: set[str] = set()
    for record in records:
        pool |= _leaf_keys(record["output"])
    return records, frozenset(pool)

def _judge_attempt(raw: str | None, schema_kind: str, pool: frozenset[str] | None) -> tuple[str, Any, str]:
    if raw is None:
        return MISSING_OUTPUT, None, ""
    text = clean_answer_text(raw)
    if not text:
        return EMPTY_ANSWER, None, ""
    reason, value = _validate_schema(_parse_candidate(text, schema_kind), schema_kind)
    if reason != REASON_OK or pool is None:
        return reason, value, ""
    missing = sorted(_leaf_keys(value) - pool)
    if missing:
        return UNGROUNDED, None, "; ".join(missing)[:MAX_DETAIL_CHARS]
    return REASON_OK, value, ""

def _attempt_budget(profile: HarnessProfile) -> int:
    return profile.max_retries + 1

def _fallback_reason(consulted: Sequence[str | None], budget: int) -> str:
    exhausted = len(consulted) == budget and consulted[-1] is not None
    return RETRY_BUDGET_EXHAUSTED if exhausted else RUN_FAILED

def finalize_answer(attempts: Sequence[str | None], observations: Sequence[Mapping[str, Any]], profile: HarnessProfile, catalog: Sequence[ToolSpec]) -> FinalAnswer:
    _require_profile(profile)
    tools = _catalog_index(catalog)
    _check(isinstance(attempts, (list, tuple)) and len(attempts) <= MAX_ATTEMPTS, f"attempts must be a list of at most {MAX_ATTEMPTS} entries")
    for raw in attempts:
        _check(raw is None or (isinstance(raw, str) and len(raw) <= MAX_ANSWER_CHARS), f"attempt must be None or a str of at most {MAX_ANSWER_CHARS} chars")
    records, observed = _observed_pool(observations, tools)
    pool = observed if profile.require_observed_provenance else None
    budget = _attempt_budget(profile)
    consulted: list[str | None] = []
    rejections: list[tuple[int, str, str]] = []
    answer_json: str | None = None
    for index, raw in enumerate(attempts[:budget]):
        consulted.append(raw)
        reason, value, detail = _judge_attempt(raw, profile.schema_kind, pool)
        if reason == REASON_OK:
            answer_json = canonical_json(value, ensure_ascii=True)
            break
        rejections.append((index, reason, detail))
    answered = answer_json is not None
    status = ANSWERED if answered else FALLBACK
    reason = REASON_OK if answered else _fallback_reason(consulted, budget)
    assert len(consulted) <= profile.max_retries + 1 and len(rejections) == len(consulted) - int(answered)
    assert answered or reason in FALLBACK_REASONS
    final = FinalAnswer(status, reason, answer_json, len(consulted), tuple(rejections), "")
    inputs = {"profile": profile.as_dict(), "catalog_sha256": _catalog_sha256(tools), "observations": records, "attempts": consulted}
    return replace(final, digest=_digest({"kind": "final_answer", **inputs, "verdict": final.as_record()}))

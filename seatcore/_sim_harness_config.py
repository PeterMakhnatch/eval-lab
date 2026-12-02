from __future__ import annotations

import copy
import hashlib
import itertools
import json
import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, dataclass, field
from typing import Any

from seatcore import harness_config as hc

HARNESS_CONFIG_SEEDS = (17, 29, 43, 7919, 104729)
MIN_HOSTILE_INPUTS = 40
MIN_MUTANTS = 10

_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
_VERBS = ("get", "list", "find", "update", "delete", "create", "search", "count")
_NOUNS = ("invoice", "student", "country", "order", "ticket", "account", "shipment", "policy", "university", "payment")
_QUALS = ("status", "total", "history", "owner", "region", "summary")
_PARAMS = ("country_name", "year", "student_id", "order_id", "limit", "region", "account_id", "city", "status", "page")
_TAGS = ("read", "write", "pii", "finance", "admin")
_PHRASES = ("United States of America", "Canada", "open", "closed", "Ada Lovelace", "north region", "pending review")
_NUMBERS = (2016, 56.4, 7, 0, 1250, 3.25, 42.0)
_EMPTY = ("", "  \n", "```\n```", "```json\n\n```")
_MISMATCH = {
    "scalar": ("[1, 2]", '{"a": 1, "b": 2}', "null", "first line\nsecond line", '{"answer": null}'),
    "json_object": ("Canada", "[1]", "56.4", '"text"', '[{"a": 1}]'),
    "string_list": ('["a", 3]', '{"a": 1}', "plain text", '[""]', '{"final_answer": "x"}'),
}
_DESC = "percentage of female university students for a country and year"
_QUERY = "percentage of female university students for country and year"
_HARVARD = "Harvard University"

@dataclass
class HarnessSim:
    seed: int
    checks: int = 0
    hostile: int = 0
    failed: list[tuple[str, str, str]] = field(default_factory=list)
    notes: list[Any] = field(default_factory=list)

    def require(self, step: str, invariant: str, holds: bool, detail: object = "") -> bool:
        self.checks += 1
        if not holds:
            self.failed.append((step, invariant, str(detail)[:300]))
        return holds

    def probe(self, step: str, invariant: str, thunk: Callable[[], object]) -> None:
        try:
            holds, detail = bool(thunk()), ""
        except Exception as exc:
            holds, detail = False, f"{type(exc).__name__}: {exc}"
        self.require(step, invariant, holds, detail)

    def rejects(self, label: str, call: Callable[..., object], *args: Any, **kwargs: Any) -> None:
        self.hostile += 1
        outcome = "accepted"
        try:
            call(*args, **kwargs)
        except ValueError:
            outcome = ""
        except Exception as exc:
            outcome = type(exc).__name__
        self.require("hostile", "hostile-input-raises-value-error", not outcome, f"{label}: {outcome}")

def _tool(tool_id: str, name: str, description: str = "", params: tuple[str, ...] = (), tags: tuple[str, ...] = ()) -> hc.ToolSpec:
    return hc.ToolSpec(tool_id, name, description, params, tags)

def _profile(**overrides: Any) -> hc.HarnessProfile:
    knobs: dict[str, Any] = {"execution_mode": "function_calling", "step_discipline": "one_tool_per_step", "shortlister_strategy": "lexical", "top_k": 3, "schema_kind": "scalar", "require_observed_provenance": True, "max_retries": 2, "allowed_policy_tags": ("read",)}
    return hc.HarnessProfile(**{**knobs, **overrides})

def _call(call_id: str, tool_id: str, observed: bool = True, **args: Any) -> dict[str, Any]:
    return {"call_id": call_id, "tool_id": tool_id, "args": args, "observed": observed}

def _step(step_id: str, *calls: dict[str, Any]) -> dict[str, Any]:
    return {"step_id": step_id, "calls": list(calls)}

_CATALOG = (
    _tool("uni.country", "get_university_country", "find the country where a university is located", ("university_name",), ("read",)),
    _tool("stats.female-share", "get_female_student_percentage", _DESC, ("country_name", "year"), ("read",)),
    _tool("stats.female-share-v2", "get_female_student_percentage_v2", _DESC, ("country_name", "year"), ("read",)),
    _tool("hr.delete-record", "delete_student_record", "remove a student record", ("student_id",), ("write", "pii")),
    _tool("misc.weather", "get_weather", "weather forecast for a city", ("city",)),
)
_OBSERVED = (
    {"call_id": "c1", "tool_id": "uni.country", "output": {"country_name": "United States of America"}},
    {"call_id": "c2", "tool_id": "stats.female-share", "output": {"percentage": 56.4, "year": 2016, "rows": [{"share": 42.0}]}},
)

def _good_steps() -> list[dict[str, Any]]:
    lookup = _call("c1", "uni.country", university_name=_HARVARD)
    return [_step("s1", lookup), _step("s2", _call("c2", "stats.female-share", country_name={"ref": "c1"}, year=2016))]

def _rows(findings: tuple[hc.Finding, ...]) -> list[tuple[str, str, str, str]]:
    return [(finding.code, finding.step_id, finding.call_id, finding.detail) for finding in findings]

def _shuffled(mapping: dict[Any, Any], rng: random.Random) -> dict[Any, Any]:
    keys = list(mapping)
    rng.shuffle(keys)
    return {key: mapping[key] for key in keys}

def _scramble_steps(steps: list[dict[str, Any]], rng: random.Random) -> list[dict[str, Any]]:
    return [_shuffled({**step, "calls": [_shuffled({**call, "args": _shuffled(call["args"], rng)}, rng) for call in step["calls"]]}, rng) for step in steps]

def _o_words(text: str) -> list[str]:
    return "".join(char if char in _ALNUM else " " for char in text.lower()).split()

def _o_grams(text: str) -> set[str]:
    padded = " " + " ".join(_o_words(text)) + " "
    return {padded[start : start + 3] for start in range(len(padded) - 2)}

def _o_ratio(shared: int, total: int) -> int:
    return 1000 * shared // total if total else 0

def _o_score(query: str, tool: hc.ToolSpec) -> int:
    words, grams, name_grams = set(_o_words(query)), _o_grams(query), _o_grams(tool.name)
    text_words = set(_o_words(tool.name)) | set(_o_words(tool.description))
    param_words = {word for param in tool.param_names for word in _o_words(param)}
    name = _o_ratio(len(grams & name_grams), len(grams | name_grams))
    return 3 * name + 5 * _o_ratio(len(words & text_words), len(words)) + 2 * _o_ratio(len(param_words & words), len(param_words))

def _o_shortlist(query: str, catalog: list[hc.ToolSpec], profile: hc.HarnessProfile, priorities: dict[str, int]) -> tuple[Any, ...]:
    by_id = {tool.tool_id: tool for tool in catalog}
    selector = profile.shortlister_strategy == "selector"
    score = {tool_id: priorities.get(tool_id, 0) if selector else _o_score(query, tool) for tool_id, tool in by_id.items()}
    order = sorted(sorted(by_id), key=lambda tool_id: score[tool_id], reverse=True)[: profile.top_k]
    if profile.shortlister_strategy == "hybrid":
        order = sorted(order, key=lambda tool_id: priorities.get(tool_id, 0), reverse=True)
    grams = {tool_id: _o_grams(by_id[tool_id].name) for tool_id in order}
    pairs = []
    for left, right in itertools.combinations(sorted(order), 2):
        params, shared = set(by_id[left].param_names) | set(by_id[right].param_names), set(by_id[left].param_names) & set(by_id[right].param_names)
        names_close = 1000 * len(grams[left] & grams[right]) >= 600 * len(grams[left] | grams[right]) > 0
        if names_close and (not params or 1000 * len(shared) >= 500 * len(params)):
            pairs.append((left, right))
    return tuple(order), tuple(score[tool_id] for tool_id in order), tuple(pairs)

def _o_audit(steps: list[dict[str, Any]], catalog: list[hc.ToolSpec], profile: hc.HarnessProfile) -> tuple[list[Any], list[Any]]:
    by_id = {tool.tool_id: tool for tool in catalog}
    strict = profile.step_discipline == "one_tool_per_step"
    seen_at: dict[str, tuple[int, bool]] = {}
    bad: list[Any] = []
    warn: list[Any] = []
    for index, step in enumerate(steps):
        step_id, calls = step["step_id"], step["calls"]
        if strict and profile.execution_mode == "function_calling" and len(calls) >= 2:
            bad.append(("speculative_batch", step_id, "", f"{len(calls)} calls in one step"))
        for call in calls:
            call_id, tool = call["call_id"], by_id.get(call["tool_id"])
            if tool is None:
                bad.append(("unknown_tool", step_id, call_id, call["tool_id"]))
            else:
                denied = [tag for tag in sorted(tool.policy_tags) if tag not in profile.allowed_policy_tags]
                bad.extend([("unauthorized_policy_tag", step_id, call_id, ",".join(denied))] if denied else [])
                bad.extend(("unknown_param", step_id, call_id, name) for name in sorted(call["args"]) if name not in tool.param_names)
            for name in sorted(call["args"]):
                value = call["args"][name]
                if not isinstance(value, dict):
                    continue
                source_index, was_observed = seen_at[value["ref"]]
                if source_index == index or not was_observed:
                    code = "intra_step_forward" if source_index == index else "unobserved_forward"
                    (bad if strict else warn).append((code, step_id, call_id, f"{name}<-{value['ref']}"))
            seen_at[call_id] = (index, call["observed"])
    return bad, warn

def _directed_shortlist(sim: HarnessSim) -> None:
    step, catalog = "directed/shortlist", list(_CATALOG)
    twins = ("stats.female-share", "stats.female-share-v2")
    priorities = {"misc.weather": 9, "uni.country": 4, "stats.female-share-v2": 2}
    clones = [_tool(tool_id, "get_weather", "weather forecast for a city", ("city",)) for tool_id in ("z.clone", "m.clone", "a.clone")]
    lookups = [_tool("a.lookup", "lookup_value", "lookup a value", ("city",)), _tool("z.lookup", "lookup_value", "lookup a value", ("country_name",))]

    def ids(tools: list[hc.ToolSpec] = catalog, query: str = _QUERY, ranks: dict[str, int] | None = None, **knobs: Any) -> tuple[str, ...]:
        return hc.shortlist_tools(query, tools, _profile(**knobs), ranks).tool_ids

    sim.probe(step, "lexical-ranks-target-first", lambda: ids(top_k=2) == twins and ids(query="where is the university located", top_k=1) == ("uni.country",))
    sim.probe(step, "shortlist-capped-at-top-k", lambda: [len(ids(top_k=top_k)) for top_k in (1, 2, 5, 6, hc.MAX_TOP_K)] == [1, 2, 5, 5, 5])
    sim.probe(step, "ties-break-by-tool-id", lambda: ids(clones, "weather", top_k=2) == ("a.clone", "m.clone"))
    sim.probe(step, "schema-overlap-breaks-name-tie", lambda: ids(lookups, "lookup value by country name") == ("z.lookup", "a.lookup"))
    sim.probe(step, "selector-ranks-by-priority", lambda: ids(ranks={"misc.weather": 9, "hr.delete-record": 5}, shortlister_strategy="selector") == ("misc.weather", "hr.delete-record", "stats.female-share"))
    sim.probe(step, "hybrid-reranks-by-selector", lambda: ids(ranks=priorities, shortlister_strategy="hybrid") == ("uni.country", "stats.female-share-v2", "stats.female-share"))
    sim.probe(step, "hybrid-keeps-lexical-shortlist", lambda: set(ids(ranks=priorities, shortlister_strategy="hybrid")) == set(ids()) and ids(ranks=priorities, shortlister_strategy="selector")[0] == "misc.weather")
    sim.probe(step, "near-duplicate-twins-reported", lambda: hc.shortlist_tools(_QUERY, catalog, _profile(top_k=5)).near_duplicate_pairs == (twins,))
    sim.probe(step, "near-duplicate-repair-clears-collision", lambda: hc.shortlist_tools(_QUERY, [tool for tool in catalog if tool.tool_id != twins[1]], _profile(top_k=5)).near_duplicate_pairs == ())

def _directed_audit(sim: HarnessSim) -> None:
    step, catalog, good = "directed/audit", list(_CATALOG), _good_steps()
    rushed = [_step("s1", good[0]["calls"][0], good[1]["calls"][0])]
    blind = [_step("s1", _call("c1", "uni.country", False, university_name=_HARVARD)), good[1]]
    batch = [_step("s1", good[0]["calls"][0], _call("c2", "misc.weather", city="Boston"))]
    purge = [_step("s1", _call("c1", "hr.delete-record", student_id="s-17"))]
    ghost = [_step("s1", _call("c1", "ghost.tool", city="Boston"))]
    made_up = [_step("s1", _call("c1", "uni.country", country="France"))]
    code, relaxed, clean = {"execution_mode": "code_first"}, {"step_discipline": "free"}, (True, [], [])

    def codes(steps: list[dict[str, Any]], **knobs: Any) -> tuple[bool, list[str], list[str]]:
        audit = hc.audit_harness_run(steps, catalog, _profile(**knobs))
        return audit.ok, [finding.code for finding in audit.violations], [finding.code for finding in audit.warnings]

    sim.probe(step, "function-calling-observes-each-hop", lambda: codes(good) == clean and codes(good, **code) == clean)
    sim.probe(step, "function-calling-rejects-speculative-batch", lambda: codes(rushed) == (False, ["speculative_batch", "intra_step_forward"], []) and codes(batch) == (False, ["speculative_batch"], []))
    sim.probe(step, "free-discipline-allows-batch", lambda: codes(batch, **relaxed) == clean and codes(rushed, **relaxed) == (True, [], ["intra_step_forward"]))
    sim.probe(step, "code-first-allows-independent-batch", lambda: codes(batch, **code) == clean and codes(batch, **code, **relaxed) == clean)
    sim.probe(step, "code-first-flags-dependent-batch", lambda: codes(rushed, **code) == (False, ["intra_step_forward"], []) and codes(rushed, **code, **relaxed) == (True, [], ["intra_step_forward"]))
    sim.probe(step, "unobserved-forward-rejected", lambda: codes(blind) == codes(blind, **code) == (False, ["unobserved_forward"], []))
    sim.probe(step, "unobserved-forward-only-warns-when-free", lambda: codes(blind, **code, **relaxed) == codes(blind, **relaxed) == (True, [], ["unobserved_forward"]))
    sim.probe(step, "policy-fails-closed", lambda: all(_rows(hc.audit_harness_run(purge, catalog, _profile(execution_mode=mode, step_discipline=discipline)).violations) == [("unauthorized_policy_tag", "s1", "c1", "pii,write")] for mode in hc.EXECUTION_MODES for discipline in hc.STEP_DISCIPLINES))
    sim.probe(step, "policy-repair-authorizes-tags", lambda: codes(purge, allowed_policy_tags=("read", "write", "pii")) == clean and codes(batch, **relaxed, allowed_policy_tags=()) == (False, ["unauthorized_policy_tag"], []))
    sim.probe(step, "unknown-tool-fails-closed", lambda: codes(ghost, allowed_policy_tags=_TAGS) == (False, ["unknown_tool"], []))
    sim.probe(step, "made-up-argument-flagged", lambda: codes(made_up) == (False, ["unknown_param"], []))

def _directed_final(sim: HarnessSim) -> None:
    step, catalog, observed = "directed/final", list(_CATALOG), list(_OBSERVED)
    country = "united states of america"

    def final(attempts: list[str | None], **knobs: Any) -> tuple[Any, ...]:
        answer = hc.finalize_answer(attempts, observed, _profile(**knobs), catalog)
        return answer.status, answer.reason, answer.answer_json, answer.attempts_used, [reason for _, reason, _ in answer.rejections]

    def failed(used: int, *reasons: str, why: str = "run_failed") -> tuple[Any, ...]:
        return "fallback", why, None, used, list(reasons)

    sim.probe(step, "cleanup-unwraps-code-fence", lambda: final(["  ```json\n56.4\n```\n"]) == ("answered", "ok", "56.4", 1, []) and final([f"```\n{country}\n```"])[2] == f'"{country}"')
    sim.probe(step, "cleanup-unwraps-json-wrapper", lambda: final(['{"answer": 56.4}'])[2] == "56.4" and final(['```json\n{"final_answer": "2016"}\n```'])[2] == '"2016"' and final(['{"answer": {"percentage": 56.4}}'], schema_kind="json_object")[2] == '{"percentage":56.4}')
    sim.probe(step, "provenance-rejects-unobserved-claim", lambda: final(["57.1"]) == failed(1, "ungrounded") and final(['{"percentage": 56.4, "country": "Canada"}'], schema_kind="json_object") == failed(1, "ungrounded"))
    sim.probe(step, "provenance-accepts-observed-values", lambda: final(["42"])[2] == "42" and final(["57.1", "56.4"]) == ("answered", "ok", "56.4", 2, ["ungrounded"]) and final(['{"share": 42, "where": "UNITED  STATES of America"}'], schema_kind="json_object")[0] == "answered")
    sim.probe(step, "provenance-knob-off-accepts-unverified", lambda: final(["57.1"], require_observed_provenance=False) == ("answered", "ok", "57.1", 1, []))
    sim.probe(step, "schema-kind-strict", lambda: final([f'["{country}"]']) == failed(1, "schema_mismatch") and final(["56.4"], schema_kind="json_object") == failed(1, "schema_mismatch") and final([f'["{country}", 2016]'], schema_kind="string_list") == failed(1, "schema_mismatch") and final(["null"]) == failed(1, "schema_mismatch"))
    sim.probe(step, "schema-kind-accepts-matching-shape", lambda: final([f'[" {country} ", "2016"]'], schema_kind="string_list")[2] == f'["{country}","2016"]' and final(["   ", "{}"], schema_kind="json_object") == failed(2, "empty_answer", "empty_answer"))
    sim.probe(step, "retry-budget-never-exceeded", lambda: final(["57.1", "58.2", "56.4"], max_retries=1) == failed(2, "ungrounded", "ungrounded", why="retry_budget_exhausted") and final(["56.4", "57.1"], max_retries=0)[3] == 1)
    sim.probe(step, "retry-recovers-within-budget", lambda: final(["57.1", "58.2", "56.4"]) == ("answered", "ok", "56.4", 3, ["ungrounded", "ungrounded"]))
    sim.probe(step, "mid-run-failure-yields-structured-fallback", lambda: final([]) == failed(0) and final([None]) == failed(1, "missing_output") and final(["57.1", None], max_retries=1) == failed(2, "ungrounded", "missing_output"))

def _is_frozen(model: object, name: str = "digest") -> bool:
    try:
        setattr(model, name, "tampered")
    except FrozenInstanceError:
        return True
    return False

def _directed_invariance(sim: HarnessSim) -> None:
    step, catalog, flipped, good, profile = "directed/invariance", list(_CATALOG), list(reversed(_CATALOG)), _good_steps(), _profile()
    sim.probe(step, "digest-invariant-to-catalog-permutation", lambda: hc.shortlist_tools(_QUERY, catalog, profile) == hc.shortlist_tools(_QUERY, flipped, profile) and hc.audit_harness_run(good, catalog, profile) == hc.audit_harness_run(good, flipped, profile) and hc.finalize_answer(["56.4"], _OBSERVED, profile, catalog) == hc.finalize_answer(["56.4"], _OBSERVED, profile, flipped))
    sim.probe(step, "digest-binds-verdict-and-knobs", lambda: len({hc.finalize_answer(attempts, _OBSERVED, _profile(max_retries=retries), catalog).digest for attempts in (["56.4"], ["2016"], [None]) for retries in (0, 1)}) == 6)
    sim.probe(step, "digest-is-sha256-hex", lambda: all(len(digest) == 64 and set(digest) <= set("0123456789abcdef") for digest in (hc.shortlist_tools(_QUERY, catalog, profile).digest, hc.audit_harness_run(good, catalog, profile).digest, hc.finalize_answer([], [], profile, catalog).digest)))

    def tamper_is_refused() -> bool:
        models = (catalog[0], profile, hc.shortlist_tools(_QUERY, catalog, profile), hc.audit_harness_run(good, catalog, profile), hc.finalize_answer(["56.4"], _OBSERVED, profile, catalog))
        return all(_is_frozen(model) for model in models)

    sim.probe(step, "models-are-frozen", tamper_is_refused)

def _directed(sim: HarnessSim) -> None:
    for section in (_directed_shortlist, _directed_audit, _directed_final, _directed_invariance):
        section(sim)

def _random_catalog(rng: random.Random, size: int) -> list[hc.ToolSpec]:
    tools: list[hc.ToolSpec] = []
    for index in range(size):
        if tools and rng.random() < 0.3:
            twin = rng.choice(tools)
            name, description, params = twin.name + rng.choice(("", "_v2", "_2", "s")), twin.description, twin.param_names
        else:
            name = "_".join((rng.choice(_VERBS), rng.choice(_NOUNS), rng.choice(_QUALS)))
            description = " ".join(rng.choice(_NOUNS + _QUALS) for _ in range(rng.randrange(7)))
            params = tuple(rng.sample(_PARAMS, rng.randrange(5)))
        tools.append(_tool(f"t{rng.randrange(10**6):06d}.{index}", name, description, params, tuple(rng.sample(_TAGS, rng.randrange(3)))))
    return tools

def _check_shortlists(sim: HarnessSim, rng: random.Random) -> None:
    step = "random/shortlist"
    for size in (1, rng.randrange(2, 40), rng.randrange(150, 400), rng.randrange(400, 700)):
        catalog = _random_catalog(rng, size)
        priorities = {tool.tool_id: rng.randrange(4) for tool in rng.sample(catalog, rng.randrange(size + 1))}
        for strategy in hc.SHORTLISTER_STRATEGIES:
            profile = _profile(shortlister_strategy=strategy, top_k=rng.choice((1, 2, 7, 32, 96, hc.MAX_TOP_K)))
            query = " ".join([*_o_words(rng.choice(catalog).name), *rng.sample(_NOUNS + _QUALS + _PARAMS, 3)])
            before = (list(catalog), dict(priorities))
            got = hc.shortlist_tools(query, catalog, profile, priorities)
            ids, scores, pairs = _o_shortlist(query, catalog, profile, priorities)
            sim.require(step, "shortlist-matches-shadow-oracle", (got.tool_ids, got.scores) == (ids, scores), (strategy, size, got.tool_ids[:3], ids[:3]))
            sim.require(step, "near-duplicate-pairs-match-shadow-oracle", got.near_duplicate_pairs == pairs, (strategy, size, len(pairs)))
            sim.require(step, "shortlist-capped-at-top-k", len(got.tool_ids) == min(profile.top_k, size) == len(set(got.tool_ids)) and got.catalog_size == size)
            again = hc.shortlist_tools(query, rng.sample(catalog, size), profile, _shuffled(priorities, rng))
            sim.require(step, "shortlist-invariant-to-catalog-permutation", again == got, (strategy, size))
            sim.require(step, "shortlist-leaves-inputs-untouched", (catalog, priorities) == before and list(priorities) == list(before[1]))
            sim.notes.append([got.digest, len(pairs)])

def _random_steps(rng: random.Random, catalog: list[hc.ToolSpec]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    made: list[str] = []
    for index in range(rng.randrange(1, 8)):
        calls = []
        for _ in range(rng.choice((0, 1, 1, 1, 2, 3))):
            tool = rng.choice(catalog)
            names = [*tool.param_names, *(["made_up"] if rng.random() < 0.15 else [])]
            args = {name: {"ref": rng.choice(made)} if made and rng.random() < 0.45 else rng.choice(("x", 3, None, True, 1.5)) for name in names}
            calls.append(_call(f"c{len(made)}", tool.tool_id if rng.random() < 0.9 else "ghost.tool", rng.random() < 0.7, **args))
            made.append(f"c{len(made)}")
        steps.append(_step(f"s{index}", *calls))
    return steps

def _check_audits(sim: HarnessSim, rng: random.Random) -> None:
    step = "random/audit"
    for _ in range(60):
        catalog = _random_catalog(rng, rng.randrange(1, 30))
        steps = _random_steps(rng, catalog)
        profile = _profile(execution_mode=rng.choice(hc.EXECUTION_MODES), step_discipline=rng.choice(hc.STEP_DISCIPLINES), allowed_policy_tags=tuple(rng.sample(_TAGS, rng.randrange(len(_TAGS) + 1))))
        before = (list(catalog), copy.deepcopy(steps))
        got = hc.audit_harness_run(steps, catalog, profile)
        bad, warn = _o_audit(steps, catalog, profile)
        sim.require(step, "audit-matches-shadow-oracle", (_rows(got.violations), _rows(got.warnings)) == (bad, warn), (_rows(got.violations)[:2], bad[:2]))
        sim.require(step, "audit-ok-iff-no-violations", got.ok == (not bad) and (got.step_count, got.call_count) == (len(steps), sum(len(item["calls"]) for item in steps)))
        forwards = {"intra_step_forward", "unobserved_forward"}
        sim.require(step, "discipline-decides-forward-severity", not warn if profile.step_discipline == "one_tool_per_step" else not forwards & {row[0] for row in bad})
        again = hc.audit_harness_run(_scramble_steps(steps, rng), rng.sample(catalog, len(catalog)), profile)
        sim.require(step, "audit-invariant-to-catalog-and-key-permutation", again == got)
        sim.require(step, "audit-leaves-inputs-untouched", (catalog, steps) == before)
        sim.notes.append(got.digest)

def _style(rng: random.Random, atom: Any) -> Any:
    if isinstance(atom, str):
        return rng.choice((atom, atom.upper(), atom.lower(), f" {atom} "))
    if isinstance(atom, float) and atom.is_integer():
        return rng.choice((atom, int(atom)))
    return rng.choice((atom, str(atom))) if isinstance(atom, int) else atom

def _answer_value(rng: random.Random, schema: str, atoms: list[Any], grounded: bool) -> Any:
    picks = [_style(rng, atom) for atom in rng.sample(atoms, rng.randrange(1, len(atoms) + 1))]
    extra = [] if grounded else [rng.choice((f"unseen {rng.choice(_NOUNS)}", 900_000 + rng.randrange(1000)))]
    if schema == "scalar":
        value = (extra or picks)[0]
        return value.strip() if isinstance(value, str) else value
    if schema == "json_object":
        return {"primary": picks[0], "detail": {"rows": picks[1:], "extra": extra, "blank": None}}
    phrase = _style(rng, rng.choice([atom for atom in atoms if isinstance(atom, str)]))
    return [phrase, *(str(pick) if isinstance(pick, int) else pick for pick in picks if not isinstance(pick, float)), *(str(item) for item in extra)]

def _render(rng: random.Random, value: Any) -> str:
    forms = [json.dumps(value), json.dumps({"answer": value}), json.dumps({"final_answer": value}, indent=2)]
    if isinstance(value, str) and value.replace(" ", "").isalpha():
        forms.append(value)
    text = rng.choice(forms)
    if rng.random() < 0.4:
        text = f"```{rng.choice(('', 'json', 'text'))}\n{text}\n```"
    return rng.choice(("", " ", "\n\t")) + text + rng.choice(("", "  ", "\n"))

def _plan_attempt(rng: random.Random, profile: hc.HarnessProfile, atoms: list[Any]) -> tuple[str | None, str, str | None]:
    kind = rng.choice(("missing", "empty", "mismatch", "mismatch", "ungrounded", "ungrounded", "valid", "valid", "valid"))
    schema = profile.schema_kind
    if kind == "missing":
        return None, "missing_output", None
    if kind == "empty":
        return rng.choice(_EMPTY), "empty_answer", None
    if kind == "mismatch":
        return rng.choice(_MISMATCH[schema]), "schema_mismatch", None
    value = _answer_value(rng, schema, atoms, kind == "valid")
    if kind == "ungrounded" and profile.require_observed_provenance:
        return _render(rng, value), "ungrounded", None
    normal = [item.strip() for item in value] if schema == "string_list" else value
    return _render(rng, value), "ok", json.dumps(normal, sort_keys=True, separators=(",", ":"))

def _random_observations(rng: random.Random, catalog: list[hc.ToolSpec]) -> tuple[list[dict[str, Any]], list[Any]]:
    atoms = [*rng.sample(_PHRASES, rng.randrange(1, 4)), *rng.sample(_NUMBERS, rng.randrange(1, 4))]
    count = rng.randrange(1, 4)
    records = []
    for index in range(count):
        mine = atoms[index::count]
        output = {"top": mine[0] if mine else None, "rows": [{"value": atom, "note": None, "flag": ""} for atom in mine[1:]]}
        records.append({"call_id": f"c{index}", "tool_id": rng.choice(catalog).tool_id, "output": output})
    return records, atoms

def _check_finals(sim: HarnessSim, rng: random.Random) -> None:
    step = "random/final"
    for _ in range(80):
        catalog = _random_catalog(rng, rng.randrange(1, 12))
        profile = _profile(schema_kind=rng.choice(hc.SCHEMA_KINDS), require_observed_provenance=rng.random() < 0.7, max_retries=rng.randrange(4))
        records, atoms = _random_observations(rng, catalog)
        plan = [_plan_attempt(rng, profile, atoms) for _ in range(rng.randrange(6))]
        attempts, budget = [raw for raw, _, _ in plan], profile.max_retries + 1
        winner = next((index for index, row in enumerate(plan[:budget]) if row[1] == "ok"), None)
        used = min(len(plan), budget) if winner is None else winner + 1
        exhausted = used == budget and attempts[used - 1] is not None
        expected = (("fallback", "retry_budget_exhausted" if exhausted else "run_failed", None) if winner is None else ("answered", "ok", plan[winner][2]), used, [(index, row[1]) for index, row in enumerate(plan[: used - (winner is not None)])])
        before = (list(catalog), copy.deepcopy(records), list(attempts))
        got = hc.finalize_answer(attempts, records, profile, catalog)
        sim.require(step, "final-answer-matches-construction-oracle", ((got.status, got.reason, got.answer_json), got.attempts_used, [(index, reason) for index, reason, _ in got.rejections]) == expected, (attempts[:used], got.as_record(), expected))
        sim.require(step, "retry-budget-never-exceeded", got.attempts_used <= budget)
        sim.require(step, "fallback-is-structured-never-silent", (got.status == "answered" and got.answer_json is not None) or (got.status == "fallback" and got.answer_json is None and got.reason in ("run_failed", "retry_budget_exhausted")))
        sim.require(step, "attempts-beyond-verdict-never-consulted", hc.finalize_answer(attempts[:used], records, profile, catalog) == got)
        scrambled = [_shuffled({**record, "output": _shuffled(record["output"], rng)}, rng) for record in records]
        sim.require(step, "final-answer-invariant-to-catalog-and-key-permutation", hc.finalize_answer(attempts, scrambled, profile, rng.sample(catalog, len(catalog))) == got)
        sim.require(step, "final-answer-leaves-inputs-untouched", (catalog, records, attempts) == before)
        sim.notes.append(got.digest)

_BAD_PROFILE = (
    ("execution_mode", "react"), ("execution_mode", None), ("step_discipline", "strict"), ("shortlister_strategy", "embedding"), ("shortlister_strategy", ["lexical"]),
    ("schema_kind", "markdown"), ("top_k", 0), ("top_k", -3), ("top_k", hc.MAX_TOP_K + 1), ("top_k", True), ("top_k", 2.0), ("max_retries", -1),
    ("max_retries", hc.MAX_RETRIES + 1), ("max_retries", "1"), ("require_observed_provenance", 1), ("allowed_policy_tags", ["read"]),
    ("allowed_policy_tags", ("read", "read")), ("allowed_policy_tags", ("Bad Tag",)), ("allowed_policy_tags", tuple(f"t{index}" for index in range(hc.MAX_POLICY_TAGS + 1))),
)
_BAD_TOOL = (
    ("tool_id", ""), ("tool_id", "Has Space"), ("tool_id", "x" * (hc.MAX_ID_CHARS + 1)), ("tool_id", 7), ("tool_id", "trailing\n"), ("name", "  "),
    ("name", "n" * (hc.MAX_NAME_CHARS + 1)), ("description", None), ("description", "d" * (hc.MAX_TEXT_CHARS + 1)), ("param_names", ["city"]),
    ("param_names", ("city", "city")), ("param_names", ("9lives",)), ("param_names", tuple(f"p{index}" for index in range(hc.MAX_PARAMS + 1))),
    ("policy_tags", ("read", "read")), ("policy_tags", ("UPPER",)), ("policy_tags", "read"),
)

def _hostile_models_and_shortlist(sim: HarnessSim) -> None:
    profile, catalog, selector = _profile(), list(_CATALOG), _profile(shortlister_strategy="selector")
    base = {"tool_id": "ok.tool", "name": "ok", "description": "", "param_names": (), "policy_tags": ()}
    for name, value in _BAD_PROFILE:
        sim.rejects(f"profile {name}={value!r:.40}", _profile, **{name: value})
    for name, value in _BAD_TOOL:
        sim.rejects(f"tool {name}={value!r:.40}", hc.ToolSpec, **{**base, name: value})
    tampered_profile, tampered_tool = _profile(), _tool("ok.tool", "ok")
    object.__setattr__(tampered_profile, "top_k", 0)
    object.__setattr__(tampered_tool, "tool_id", "Not Ok")
    cases: list[tuple[str, tuple[Any, ...]]] = [
        ("empty catalog", (_QUERY, [], profile)), ("duplicate tool ids", (_QUERY, [*catalog, catalog[0]], profile)),
        ("catalog is a mapping", (_QUERY, {"a": catalog[0]}, profile)), ("catalog is a generator", (_QUERY, iter(catalog), profile)),
        ("catalog entry is a dict", (_QUERY, [{"tool_id": "x"}], profile)), ("oversized catalog", (_QUERY, [catalog[0]] * (hc.MAX_TOOLS + 1), profile)),
        ("tampered frozen tool", (_QUERY, [tampered_tool], profile)), ("blank query", ("  ", catalog, profile)), ("query is bytes", (b"bytes", catalog, profile)),
        ("oversized query", ("q" * (hc.MAX_TEXT_CHARS + 1), catalog, profile)), ("selector without priorities", (_QUERY, catalog, selector)),
        ("hybrid without priorities", (_QUERY, catalog, _profile(shortlister_strategy="hybrid"))), ("priority for unknown tool", (_QUERY, catalog, selector, {"ghost.tool": 1})),
        ("negative priority", (_QUERY, catalog, selector, {"misc.weather": -1})), ("bool priority", (_QUERY, catalog, selector, {"misc.weather": True})),
        ("oversized priority", (_QUERY, catalog, selector, {"misc.weather": hc.MAX_PRIORITY + 1})), ("priorities not a mapping", (_QUERY, catalog, selector, [("misc.weather", 1)])),
        ("profile is a dict", (_QUERY, catalog, {"top_k": 3})), ("tampered frozen profile", (_QUERY, catalog, tampered_profile)),
    ]
    for label, args in cases:
        sim.rejects(label, hc.shortlist_tools, *args)

def _hostile_audit(sim: HarnessSim) -> None:
    profile, catalog, good = _profile(), list(_CATALOG), _good_steps()
    lookup = good[0]["calls"][0]
    bad_args: tuple[tuple[str, Any], ...] = (
        ("args not a mapping", [("a", 1)]), ("bad arg name", {"bad name": 1}), ("non-str arg name", {7: 1}), ("list arg value", {"university_name": ["x"]}),
        ("nan arg value", {"university_name": float("nan")}), ("oversized arg text", {"university_name": "x" * (hc.MAX_TEXT_CHARS + 1)}),
        ("ref to unknown call", {"university_name": {"ref": "c9"}}), ("self reference", {"university_name": {"ref": "c1"}}),
        ("ref with extra key", {"university_name": {"ref": "c1", "field": "x"}}), ("ref is not an id", {"university_name": {"ref": 1}}),
        ("too many args", {f"p{index}": 1 for index in range(hc.MAX_PARAMS + 1)}),
    )
    traces: list[tuple[str, Any]] = [(label, [_step("s1", {**lookup, "args": args})]) for label, args in bad_args]
    traces += [
        ("steps is a mapping", {"s1": good[0]}), ("step missing calls", [{"step_id": "s1"}]), ("step extra key", [{**good[0], "note": "x"}]),
        ("duplicate step_id", [good[0], _step("s1")]), ("duplicate call_id", [good[0], _step("s2", lookup)]), ("calls is a str", [{"step_id": "s1", "calls": "c1"}]),
        ("call missing observed", [_step("s1", {key: value for key, value in lookup.items() if key != "observed"})]),
        ("observed is not a bool", [_step("s1", {**lookup, "observed": "yes"})]), ("bad call tool_id", [_step("s1", {**lookup, "tool_id": "Bad Tool"})]),
        ("ref to later call", [_step("s1", _call("c1", "uni.country", university_name={"ref": "c2"})), good[1]]),
        ("too many steps", [_step(f"s{index}") for index in range(hc.MAX_STEPS + 1)]),
        ("too many calls in a step", [_step("s1", *(_call(f"c{index}", "misc.weather") for index in range(hc.MAX_CALLS_PER_STEP + 1)))]),
    ]
    for label, steps in traces:
        sim.rejects(label, hc.audit_harness_run, steps, catalog, profile)
    sim.rejects("audit with empty catalog", hc.audit_harness_run, good, [], profile)

def _hostile_final(sim: HarnessSim) -> None:
    profile, catalog, observed = _profile(), list(_CATALOG), list(_OBSERVED)
    cycle: list[Any] = []
    cycle.append(cycle)
    for label, attempts in (("attempts is a str", "56.4"), ("attempt is a float", [56.4]), ("oversized attempt", ["x" * (hc.MAX_ANSWER_CHARS + 1)]), ("too many attempts", [None] * (hc.MAX_ATTEMPTS + 1))):
        sim.rejects(label, hc.finalize_answer, attempts, observed, profile, catalog)
    outputs: tuple[tuple[str, Any], ...] = (
        ("nan in observation", {"x": float("nan")}), ("bytes in observation", {"x": b"raw"}), ("set in observation", {"x": {1, 2}}),
        ("cyclic observation", cycle), ("non-str key in observation", {1: "x"}), ("oversized observation", [0] * (hc.MAX_OBSERVED_NODES + 1)),
    )
    records: list[tuple[str, Any]] = [(label, [{**observed[0], "output": output}]) for label, output in outputs]
    records += [
        ("observations is a mapping", {"c1": observed[0]}), ("observation missing output", [{"call_id": "c1", "tool_id": "uni.country"}]),
        ("observation from unknown tool", [{**observed[0], "tool_id": "ghost.tool"}]), ("duplicate observation call_id", [observed[0], observed[0]]),
        ("observation is a list", [["c1", "uni.country", {}]]), ("too many observations", [observed[0]] * (hc.MAX_OBSERVATIONS + 1)),
    ]
    for label, bad in records:
        sim.rejects(label, hc.finalize_answer, ["56.4"], bad, profile, catalog)

def _hostile(sim: HarnessSim) -> None:
    for section in (_hostile_models_and_shortlist, _hostile_audit, _hostile_final):
        section(sim)
    sim.require("hostile", "hostile-input-floor", sim.hostile >= MIN_HOSTILE_INPUTS, sim.hostile)

_MUTANTS: tuple[tuple[str, str, Any, str], ...] = (
    ("rank-reverses-tie-break", "_rank", lambda scored, top_k: sorted(scored, reverse=True)[:top_k], "ties-break-by-tool-id"),
    ("rank-ignores-cap", "_rank", lambda scored, top_k: sorted(scored, key=lambda pair: (-pair[0], pair[1])), "shortlist-capped-at-top-k"),
    ("hybrid-skips-rerank", "_rerank", lambda ranked, priorities: ranked, "hybrid-reranks-by-selector"),
    ("schema-weight-dropped", "SCHEMA_WEIGHT", 0, "schema-overlap-breaks-name-tie"),
    ("near-duplicates-blind", "NEAR_DUPLICATE_NAME_PERMILLE", 1001, "near-duplicate-twins-reported"),
    ("catalog-order-leaks", "_catalog_index", lambda catalog: {tool.tool_id: tool for tool in catalog}, "digest-invariant-to-catalog-permutation"),
    ("batch-never-speculative", "_batch_is_speculative", lambda profile, count: False, "function-calling-rejects-speculative-batch"),
    ("batch-always-speculative", "_batch_is_speculative", lambda profile, count: count > 1, "code-first-allows-independent-batch"),
    ("unobserved-counts-as-grounded", "_forward_code", lambda source, observed, index: hc.INTRA_STEP_FORWARD if source == index else None, "unobserved-forward-rejected"),
    ("policy-fails-open", "_unauthorized_tags", lambda tool, allowed: [], "policy-fails-closed"),
    ("fences-kept", "MAX_FENCE_PASSES", 0, "cleanup-unwraps-code-fence"),
    ("wrapper-kept", "ANSWER_WRAPPER_KEYS", (), "cleanup-unwraps-json-wrapper"),
    ("provenance-rubber-stamp", "_leaf_keys", lambda root: set(), "provenance-rejects-unobserved-claim"),
    ("schema-accepts-anything", "_validate_schema", lambda value, kind: (hc.REASON_OK, value), "schema-kind-strict"),
    ("budget-off-by-one", "_attempt_budget", lambda profile: profile.max_retries + 2, "retry-budget-never-exceeded"),
    ("fallback-silent-zero", "_judge_attempt", lambda raw, kind, pool: (hc.REASON_OK, 0, ""), "mid-run-failure-yields-structured-fallback"),
)

@contextmanager
def _seeded_bug(attribute: str, replacement: Any) -> Iterator[None]:
    original = getattr(hc, attribute)
    setattr(hc, attribute, replacement)
    try:
        yield
    finally:
        setattr(hc, attribute, original)

def _check_mutants(sim: HarnessSim) -> None:
    step = "mutants"
    originals = {attribute: getattr(hc, attribute) for _, attribute, _, _ in _MUTANTS}
    control = HarnessSim(sim.seed)
    _directed(control)
    sim.require(step, "directed-battery-control-is-clean", control.checks > 0 and not control.failed, control.failed[:3])
    caught = []
    for name, attribute, bug, invariant in _MUTANTS:
        probe = HarnessSim(sim.seed)
        with _seeded_bug(attribute, bug):
            _directed(probe)
        hits = sorted({failed_invariant for _, failed_invariant, _ in probe.failed})
        sim.require(step, f"mutant-{name}-caught-by-{invariant}", invariant in hits, hits)
        caught.append([name, hits])
    restored = all(getattr(hc, attribute) is original for attribute, original in originals.items())
    sim.require(step, "mutants-leave-module-restored", restored and len(_MUTANTS) >= MIN_MUTANTS)
    sim.notes.append(caught)

_SECTIONS: tuple[tuple[str, Callable[[HarnessSim, random.Random], None]], ...] = (
    ("directed", lambda sim, rng: _directed(sim)), ("random/shortlist", _check_shortlists), ("random/audit", _check_audits),
    ("random/final", _check_finals), ("hostile", lambda sim, rng: _hostile(sim)), ("mutants", lambda sim, rng: _check_mutants(sim)),
)

def exercise_harness_config(seed: int) -> dict[str, Any]:
    sim, state = HarnessSim(seed), random.getstate()
    for name, section in _SECTIONS:
        try:
            section(sim, random.Random(f"harness-config:{seed}:{name}"))
        except Exception as exc:
            sim.require(name, "section-completes", False, f"{type(exc).__name__}: {exc}")
    sim.require("runner", "global-rng-untouched", random.getstate() == state)
    digest = hashlib.sha256(json.dumps(sim.notes, sort_keys=True).encode("ascii")).hexdigest()
    return {"seed": seed, "checks": sim.checks, "hostile": sim.hostile, "failed": sim.failed, "digest": digest}

def check_harness_config() -> str:
    reports = [exercise_harness_config(seed) for seed in HARNESS_CONFIG_SEEDS]
    failures = [f"seed={report['seed']} step={step} invariant={invariant}: {detail}" for report in reports for step, invariant, detail in report["failed"]]
    assert not failures, "harness config simulation failed:\n" + "\n".join(failures[:20])
    replays = [exercise_harness_config(seed) for seed in HARNESS_CONFIG_SEEDS]
    assert replays == reports, "harness config simulation digests differ between two runs"
    combined = hashlib.sha256("".join(report["digest"] for report in reports).encode("ascii")).hexdigest()
    checks, hostile = sum(report["checks"] for report in reports), min(report["hostile"] for report in reports)
    return f"seatcore.sim check: harness config replayed twice on {len(reports)} seeds; {checks} checks, {hostile} hostile inputs rejected per seed, {len(_MUTANTS)} of {len(_MUTANTS)} seeded mutants caught; digest {combined}."

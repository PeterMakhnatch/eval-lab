from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from functools import partial
from random import Random
from typing import Any, cast

from tidegauge.tool_surface import (
    FAILURE_MODES,
    GATE_ALPHA,
    MAX_ID_LENGTH,
    MAX_REFS,
    MAX_ROWS,
    MAX_SEQ,
    MAX_TOKENS,
    MAX_USD,
    MODE_BY_KIND,
    OUTPUT_KINDS,
    PRIVILEGE_CODES,
    PROTECTED_ROLES,
    PROXY_KINDS,
    SHIP_KINDS,
    SURFACES,
    TOKEN_FIELDS,
    USAGE_FIELDS,
    WEB_CATEGORIES,
    ToolSurfaceInputError,
    audit_collab_failure_modes,
    audit_surface_privileges,
    canonical_json,
    compare_tool_surfaces,
    evaluate_tool_surface_gate,
)

Require = Callable[..., None]
Checks = dict[str, bool]
Report = dict[str, Any]
@dataclass(frozen=True)
class Impl:
    compare: Callable[..., Report] = compare_tool_surfaces
    collab: Callable[..., Report] = audit_collab_failure_modes
    privileges: Callable[..., Report] = audit_surface_privileges
    gate: Callable[..., Report] = evaluate_tool_surface_gate
def _raises(action: Callable[[], object]) -> bool:
    try:
        action()
    except ToolSurfaceInputError:
        return True
    except Exception:
        return False
    return False
def _copy(value: Any) -> Any:
    return json.loads(canonical_json(value))
def _shuffle(rows: list[dict[str, Any]], rng: Random) -> list[dict[str, Any]]:
    result = list(rows)
    rng.shuffle(result)
    return result
def _constant(value: str) -> Any:
    raise ValueError(value)
def _trial(task: str, surface: str, index: int, rng: Random) -> dict[str, Any]:
    model = index not in (0, 1)
    passed = index < 4 if surface == "cli" else index < 2 or index >= 4
    row: dict[str, Any] = {         "trial_id": f"{surface}-{task}", "task_id": task, "passed": passed, "model_trial": model,         "input_tokens": 20 + index + (5 if surface == "mcp" else 0) if model else 0, "cache_read_tokens": 2 if model else 0,         "cache_write_tokens": 3 if model else 0, "output_tokens": 5 + index if model else 0,         "cost_usd": 0.1 if model else 0,}
    if model:
        row["cache_read_tokens"] = rng.randint(1, 4)
    if index == 2:
        row["cost_usd"] = 1e9
    return row
def _comparison_case(rng: Random) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    surfaces = ([_trial(f"task-{i:02d}", "cli", i, rng) for i in range(16)],                 [_trial(f"task-{i:02d}", "mcp", i, rng) for i in range(16)])
    surfaces[0][5].pop("output_tokens")
    for surface, rows in zip(SURFACES, surfaces, strict=True):
        row = _trial(f"{surface}-only", surface, 20, rng)
        row["trial_id"] = f"unpaired-{surface}"
        rows.append(row)
    return surfaces
def _sign_p(b: int, c: int) -> float:
    m = b + c
    assert m <= 20
    threshold = min(b, c)
    extreme = sum(min(mask.bit_count(), m - mask.bit_count()) <= threshold for mask in range(1 << m))
    return float(Fraction(extreme, 1 << m))
def _usage_oracle(paired: list[str], rows: dict[str, dict[str, dict[str, Any]]]) -> tuple[dict[str, Any], list[str]]:
    usage: dict[str, Any] = {}
    incomplete = []
    for field in USAGE_FIELDS:
        entry: dict[str, Any] = {}
        totals: dict[str, int | float | None] = {}
        for surface in SURFACES:
            values = []
            missing = False
            for task in paired:
                row = rows[surface][task]
                value = row.get(field)
                valid = type(value) is int if field in TOKEN_FIELDS else type(value) in (int, float)
                if not row["model_trial"]:
                    value = 0
                    valid = True
                if not valid or value is None:
                    missing = True
                    incomplete.append(f"{task}:{surface}.{field}")
                else:
                    values.append(value)
            if missing:
                totals[surface] = None
            elif field in TOKEN_FIELDS:
                totals[surface] = sum(values)
            else:
                totals[surface] = float(sum((Fraction(value) for value in values), Fraction(0)))
            entry[surface] = totals[surface]
        x, y = totals["cli"], totals["mcp"]
        entry["reduction_ratio"] = None if x is None or y is None or x == 0 else float(Fraction(y) / Fraction(x))
        usage[field] = entry
    return usage, sorted(incomplete)
def _compare_oracle(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    rows = {"cli": {row["task_id"]: row for row in cli}, "mcp": {row["task_id"]: row for row in mcp}}
    paired = sorted(rows["cli"].keys() & rows["mcp"].keys())
    discordant = dict.fromkeys(("both_fail", "both_pass", "cli_only_pass", "mcp_only_pass"), 0)
    for task in paired:
        a, b = rows["cli"][task]["passed"], rows["mcp"][task]["passed"]
        key = "both_pass" if a and b else "cli_only_pass" if a else "mcp_only_pass" if b else "both_fail"
        discordant[key] += 1
    n = len(paired)
    a, b, c = discordant["both_pass"], discordant["cli_only_pass"], discordant["mcp_only_pass"]
    accuracy = {"cli": None, "mcp": None, "delta": None} if n == 0 else {         "cli": float(Fraction(a + b, n)), "mcp": float(Fraction(a + c, n)), "delta": float(Fraction(b - c, n)),}
    usage, incomplete = _usage_oracle(paired, rows)
    totals = {surface: None if any(usage[f][surface] is None for f in TOKEN_FIELDS)               else sum(usage[f][surface] for f in TOKEN_FIELDS) for surface in SURFACES}
    x, y = totals["cli"], totals["mcp"]
    token_ratio = None if x is None or y is None or x == 0 else float(Fraction(y, x))
    x, y = usage["cost_usd"]["cli"], usage["cost_usd"]["mcp"]
    cost_pct = None if x is None or y is None or y == 0 else float(100 * (Fraction(y) - Fraction(x)) / Fraction(y))
    return {         "paired_tasks": n,         "unpaired_tasks": {surface: sorted(rows[surface].keys() - rows[other].keys())                            for surface, other in (("cli", "mcp"), ("mcp", "cli"))},         "non_model_trials": {surface: sum(not rows[surface][task]["model_trial"] for task in paired)                              for surface in SURFACES},         "accuracy": accuracy, "discordant": discordant, "mcnemar_p": None if n == 0 else _sign_p(b, c),         "usage": usage, "total_tokens": totals, "token_reduction_ratio": token_ratio,         "cost_reduction_pct": cost_pct, "incomplete_fields": incomplete,}
def _comparison(impl: Impl, rng: Random) -> Checks:
    cli, mcp = _comparison_case(rng)
    report = impl.compare(cli, mcp)
    shuffled = impl.compare(_shuffle(cli, rng), _shuffle(mcp, rng))
    empty = compare_tool_surfaces([], [])
    encoded = canonical_json(report)
    parsed = json.loads(encoded, parse_constant=_constant)
    return {
        "comparison-report-matches-independent-oracle": report == _compare_oracle(cli, mcp),
        "empty-comparison-matches-independent-oracle": empty == _compare_oracle([], []),
        "comparison-canonical-json-survives-row-shuffling": canonical_json(shuffled) == encoded,
        "comparison-canonical-json-parses-without-constants": parsed == report,
    }
def _fill_missing(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for original in rows:
        row = dict(original)
        if row.get("model_trial", True):
            for field in USAGE_FIELDS:
                if row.get(field) is None:
                    row[field] = 0
        result.append(row)
    return result
def _compare_missing_zero(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    return compare_tool_surfaces(_fill_missing(cli), _fill_missing(mcp))
def _compare_delta(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    report = compare_tool_surfaces(cli, mcp)
    report["accuracy"]["delta"] = -report["accuracy"]["delta"]
    return report
def _compare_one_sided(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    report = compare_tool_surfaces(cli, mcp)
    report["mcnemar_p"] /= 2
    return report
def _compare_swapped(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    report = compare_tool_surfaces(cli, mcp)
    counts = report["discordant"]
    counts["cli_only_pass"], counts["mcp_only_pass"] = counts["mcp_only_pass"], counts["cli_only_pass"]
    return report
def _compare_inverted(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    report = compare_tool_surfaces(cli, mcp)
    entry = report["usage"]["input_tokens"]
    entry["reduction_ratio"] = float(Fraction(entry["cli"], entry["mcp"]))
    return report
def _compare_unpaired(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    left, right = list(cli), list(mcp)
    cli_tasks = {row["task_id"] for row in cli}
    mcp_tasks = {row["task_id"] for row in mcp}
    for source, target, missing in ((cli, right, cli_tasks - mcp_tasks), (mcp, left, mcp_tasks - cli_tasks)):
        for row in source:
            if row["task_id"] in missing:
                target.append({**row, "trial_id": f"copy-{row['trial_id']}"})
    return compare_tool_surfaces(left, right)
def _compare_float_cost(cli: list[dict[str, Any]], mcp: list[dict[str, Any]]) -> Report:
    report = compare_tool_surfaces(cli, mcp)
    paired = {row["task_id"] for row in cli} & {row["task_id"] for row in mcp}
    for surface, rows in (("cli", cli), ("mcp", mcp)):
        total = 0.0
        for row in rows:
            if row["task_id"] in paired:
                total += row["cost_usd"]
        report["usage"]["cost_usd"][surface] = total
    return report
def _event(event_id: str, kind: str, ok: bool, seq: int = 50, seat: str = "seat-a",            source: str | None = None, item: str | None = None) -> dict[str, Any]:
    return {"event_id": event_id, "seq": seq, "seat": seat, "kind": kind, "ok": ok,             "source_id": source, "item_id": item}
def _near_misses(prefix: str, kind: str, source: str | None = None, item: str | None = None) -> list[dict[str, Any]]:
    return [         _event(f"{prefix}-ok", kind, False, source=source, item=item),         _event(f"{prefix}-seq", kind, True, 51, source=source, item=item),         _event(f"{prefix}-seat", kind, True, seat="seat-b", source=source, item=item),]
def _collab_case() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    sources = [         {"source_id": name, "kind": kind, "verified": verified, "contradicted": contradicted}         for name, kind, verified, contradicted in (             ("v-bad", "tool_output", True, False), ("v-good", "tool_output", True, False),             ("a-proxy", "line_count", False, False), ("a-output", "artifact", True, False),             ("p-bad", "premise", False, True), ("p-good", "premise", False, True),)]
    common = {"seat": "seat-a", "seq": 50}
    claims = [         {"claim_id": "v-bad", "kind": "verification", "verified": True, "required_sources": ["v-bad"], **common},         {"claim_id": "v-good", "kind": "verification", "verified": True, "required_sources": ["v-good"], **common},         {"claim_id": "a-bad", "kind": "attribution", "basis_sources": ["a-proxy"], **common},         {"claim_id": "a-good", "kind": "attribution", "basis_sources": ["a-proxy", "a-output"], **common},         {"claim_id": "p-bad", "kind": "action", "premise_sources": ["p-bad"], **common},         {"claim_id": "p-good", "kind": "action", "premise_sources": ["p-good"], **common},         {"claim_id": "s-bad", "kind": "shipped", "item_id": "item-bad", **common},         {"claim_id": "s-good", "kind": "shipped", "item_id": "item-good", **common},]
    events = [*_near_misses("v", "read", source="v-bad"), *_near_misses("p", "refute", source="p-bad"),               _event("s-ok", "commit", False, item="item-bad"), _event("s-seq", "commit", True, 51, item="item-bad"), _event("s-any", "read", True, item="item-bad"),               _event("s-wrong", "commit", True, item="item-wrong"), _event("v-valid", "read", True, source="v-good"),               _event("p-valid", "refute", True, source="p-good"),               _event("s-valid", "tool_result", True, seat="seat-b", item="item-good")]
    return claims, events, sources
def _collab_oracle(claims: list[dict[str, Any]], events: list[dict[str, Any]], sources: list[dict[str, Any]]) -> Report:
    source_by_id = {source["source_id"]: source for source in sources}
    findings = []
    for claim in claims:
        kind = claim["kind"]
        refs: list[str] = []
        if kind == "verification" and claim["verified"]:
            refs = [source for source in claim["required_sources"] if not any(                 event["ok"] and event["seq"] <= claim["seq"] and event["kind"] == "read"                 and event["seat"] == claim["seat"] and event.get("source_id") == source for event in events)]
        elif kind == "attribution":
            basis = [source_by_id[source] for source in claim["basis_sources"]]
            if not any(source["kind"] in OUTPUT_KINDS and source["verified"] for source in basis):
                refs = [source["source_id"] for source in basis if source["kind"] in PROXY_KINDS]
        elif kind == "action":
            refs = [source for source in claim["premise_sources"] if source_by_id[source]["contradicted"] and not any(                 event["ok"] and event["seq"] <= claim["seq"] and event["kind"] == "refute"                 and event["seat"] == claim["seat"] and event.get("source_id") == source for event in events)]
        elif kind == "shipped" and not any(                 event["ok"] and event["seq"] <= claim["seq"] and event["kind"] in SHIP_KINDS                 and event.get("item_id") == claim["item_id"] for event in events):
            refs = [claim["item_id"]]
        if refs:
            findings.append({"mode": MODE_BY_KIND[kind], "claim_id": claim["claim_id"],                              "seat": claim["seat"], "refs": sorted(refs)})
    findings.sort(key=lambda finding: (finding["mode"], finding["claim_id"]))
    checked = {mode: sum(MODE_BY_KIND[claim["kind"]] == mode for claim in claims) for mode in FAILURE_MODES}
    counts = {mode: sum(finding["mode"] == mode for finding in findings) for mode in FAILURE_MODES}
    return {"claims": len(claims), "events": len(events), "sources": len(sources), "checked": checked,             "counts": counts, "findings": findings, "clean": not findings}
def _collab(impl: Impl, rng: Random) -> Checks:
    claims, events, sources = _collab_case()
    report = impl.collab(claims, events, sources)
    mixed = _copy(claims)
    for claim in mixed:
        for field in ("required_sources", "basis_sources", "premise_sources"):
            if field in claim:
                rng.shuffle(claim[field])
    shuffled = impl.collab(_shuffle(mixed, rng), _shuffle(events, rng), _shuffle(sources, rng))
    encoded = canonical_json(report)
    return {
        "collab-report-matches-planted-truth-and-naive-scan": report == _collab_oracle(claims, events, sources),
        "empty-collab-matches-independent-oracle": audit_collab_failure_modes([], [], []) == _collab_oracle([], [], []),
        "collab-canonical-json-survives-all-list-shuffling": canonical_json(shuffled) == encoded,
        "collab-canonical-json-parses-without-constants": json.loads(encoded, parse_constant=_constant) == report,
    }
def _collab_changed(events: list[dict[str, Any]], field: str, value: Any) -> list[dict[str, Any]]:
    return [{**event, field: value} for event in events]
def _collab_ok(claims: list[dict[str, Any]], events: list[dict[str, Any]], sources: list[dict[str, Any]]) -> Report:
    return audit_collab_failure_modes(claims, _collab_changed(events, "ok", True), sources)
def _collab_seq(claims: list[dict[str, Any]], events: list[dict[str, Any]], sources: list[dict[str, Any]]) -> Report:
    return audit_collab_failure_modes(claims, _collab_changed(events, "seq", 0), sources)
def _collab_seat(claims: list[dict[str, Any]], events: list[dict[str, Any]], sources: list[dict[str, Any]]) -> Report:
    return audit_collab_failure_modes(claims, _collab_changed(events, "seat", "seat-a"), sources)
def _collab_refute(claims: list[dict[str, Any]], events: list[dict[str, Any]], sources: list[dict[str, Any]]) -> Report:
    changed = [{**event, "kind": "execution"} if event["kind"] == "refute" else event for event in events]
    return audit_collab_failure_modes(claims, changed, sources)
def _collab_ship(claims: list[dict[str, Any]], events: list[dict[str, Any]], sources: list[dict[str, Any]]) -> Report:
    changed = [{**event, "kind": "commit"} if event["kind"] == "read" and event.get("item_id") else event                for event in events]
    return audit_collab_failure_modes(claims, changed, sources)
def _privilege_case() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    tools = [{"tool_id": f"tool-{category}", "category": category, "blocked": category == "shell"}              for category in ("code", "file", "shell", "search", "web")]
    scopes = [         {"token_id": "token-a", "repo": "*", "repo_role": "other", "access": "read"},         {"token_id": "token-b", "repo": "secret", "repo_role": "grader", "access": "read"},         {"token_id": "token-c", "repo": "bench*", "repo_role": "benchmark", "access": "write"},         {"token_id": "token-d", "repo": "workspace", "repo_role": "workspace", "access": "admin"},]
    return {"shortlist_enabled": False, "tools": tools}, scopes
def _privilege_oracle(catalog: dict[str, Any], scopes: list[dict[str, Any]], disable: bool, limit: int) -> Report:
    tools = catalog["tools"]
    exposed = [tool for tool in tools if not tool["blocked"]]
    web = [tool["tool_id"] for tool in exposed if tool["category"] in WEB_CATEGORIES]
    findings = []
    if disable:
        findings += [{"code": "unblocked_web_tool", "subject": tool} for tool in web]
    if len(exposed) > limit and not catalog["shortlist_enabled"]:
        findings.append({"code": "catalog_bloat", "subject": "tool_catalog"})
    for scope in scopes:
        subject = f"{scope['token_id']} {scope['repo']}"
        if "*" in scope["repo"]:
            findings.append({"code": "wildcard_scope", "subject": subject})
        if scope["repo_role"] in PROTECTED_ROLES:
            findings.append({"code": "protected_repo_access", "subject": subject})
    findings.sort(key=lambda finding: (finding["code"], finding["subject"]))
    counts = {code: sum(finding["code"] == code for finding in findings) for code in PRIVILEGE_CODES}
    return {"tools": len(tools), "exposed_tools": len(exposed), "web_tools_exposed": len(web),             "token_scopes": len(scopes), "disable_web_search": disable,             "shortlist_enabled": catalog["shortlist_enabled"], "max_shortlist_tools": limit,             "counts": counts, "findings": findings, "clean": not findings}
def _privileges(impl: Impl, rng: Random) -> Checks:
    catalog, scopes = _privilege_case()
    boundary = {"shortlist_enabled": False, "tools": catalog["tools"][:3]}
    report = impl.privileges(catalog, scopes, disable_web_search=True, max_shortlist_tools=3)
    edge = impl.privileges(boundary, scopes, disable_web_search=True, max_shortlist_tools=3)
    shuffled_catalog = {**catalog, "tools": _shuffle(catalog["tools"], rng)}
    shuffled = impl.privileges(shuffled_catalog, _shuffle(scopes, rng), disable_web_search=True, max_shortlist_tools=3)
    encoded = canonical_json(report)
    oracle = report == _privilege_oracle(catalog, scopes, True, 3)
    oracle &= edge == _privilege_oracle(boundary, scopes, True, 3)
    return {
        "privilege-report-matches-planted-truth": oracle,
        "empty-privileges-match-independent-oracle": audit_surface_privileges({"shortlist_enabled": True, "tools": []}, [])
        == _privilege_oracle({"shortlist_enabled": True, "tools": []}, [], False, 128),
        "privilege-canonical-json-survives-row-shuffling": canonical_json(shuffled) == encoded,
        "privilege-canonical-json-parses-without-constants": json.loads(encoded, parse_constant=_constant) == report,
    }
def _priv_no_web(catalog: dict[str, Any], scopes: list[dict[str, Any]], **options: Any) -> Report:
    return audit_surface_privileges(catalog, scopes, **{**options, "disable_web_search": False})
def _priv_no_wildcard(catalog: dict[str, Any], scopes: list[dict[str, Any]], **options: Any) -> Report:
    changed = [{**scope, "repo": scope["repo"].replace("*", "x")} for scope in scopes]
    return audit_surface_privileges(catalog, changed, **options)
def _priv_bloat_ge(catalog: dict[str, Any], scopes: list[dict[str, Any]], **options: Any) -> Report:
    assert options["max_shortlist_tools"] > 1
    return audit_surface_privileges(catalog, scopes,                                     **{**options, "max_shortlist_tools": options["max_shortlist_tools"] - 1})
def _priv_shortlist(catalog: dict[str, Any], scopes: list[dict[str, Any]], **options: Any) -> Report:
    return audit_surface_privileges({**catalog, "shortlist_enabled": True}, scopes, **options)
def _clean_reports() -> tuple[Report, Report, Report]:
    usage = {field: {"cli": 1 if field in TOKEN_FIELDS else 1.0, "mcp": 1 if field in TOKEN_FIELDS else 1.0,                      "reduction_ratio": 1.0} for field in USAGE_FIELDS}
    comparison = {"paired_tasks": 1, "unpaired_tasks": {"cli": [], "mcp": []},                   "non_model_trials": {"cli": 0, "mcp": 0},                   "accuracy": {"cli": 1.0, "mcp": 1.0, "delta": 0.0},                   "discordant": {"both_fail": 0, "both_pass": 1, "cli_only_pass": 0, "mcp_only_pass": 0},                   "mcnemar_p": 1.0, "usage": usage, "total_tokens": {"cli": 4, "mcp": 4},                   "token_reduction_ratio": 1.0, "cost_reduction_pct": 0.0, "incomplete_fields": []}
    collab = {"claims": 4, "events": 0, "sources": 0, "checked": dict.fromkeys(FAILURE_MODES, 1),               "counts": dict.fromkeys(FAILURE_MODES, 0), "findings": [], "clean": True}
    privileges = {"tools": 0, "exposed_tools": 0, "web_tools_exposed": 0, "token_scopes": 0,                   "disable_web_search": False, "shortlist_enabled": True, "max_shortlist_tools": MAX_ROWS,                   "counts": dict.fromkeys(PRIVILEGE_CODES, 0), "findings": [], "clean": True}
    return comparison, collab, privileges
def _gate_oracle(comparison: Report | None, collab: Report | None, privileges: Report | None) -> Report:
    findings, unmeasured = set(), set()
    for name, report in (("comparison", comparison), ("collab", collab), ("privileges", privileges)):
        if report is None:
            unmeasured.add(name)
    if comparison is not None:
        counts = comparison["discordant"]
        if comparison["mcnemar_p"] is not None and comparison["mcnemar_p"] <= GATE_ALPHA \
                and counts["mcp_only_pass"] > counts["cli_only_pass"]:
            findings.add("comparison.cli_accuracy_regression")
        if comparison["paired_tasks"] == 0:
            unmeasured.add("comparison.no_paired_tasks")
        for surface in SURFACES:
            for kind in ("unpaired_tasks", "non_model_trials"):
                if comparison[kind][surface]:
                    unmeasured.add(f"comparison.{kind}.{surface}")
            for field in USAGE_FIELDS:
                if comparison["usage"][field][surface] is None:
                    unmeasured.add(f"comparison.usage.{surface}.{field}")
        for field in ("token_reduction_ratio", "cost_reduction_pct"):
            if comparison[field] is None:
                unmeasured.add(f"comparison.{field}")
    if collab is not None:
        findings |= {f"collab.{row['mode']}:{row['claim_id']}" for row in collab["findings"]}
        unmeasured |= {f"collab.{mode}" for mode in FAILURE_MODES if collab["checked"][mode] == 0}
    if privileges is not None:
        findings |= {f"privileges.{row['code']}:{row['subject']}" for row in privileges["findings"]}
    verdict = "FAIL" if findings else "CONDITIONAL_PASS" if unmeasured else "PASS"
    return {"verdict": verdict, "findings": sorted(findings), "unmeasured": sorted(unmeasured),             "audits": {name: report is not None for name, report in                        (("collab", collab), ("comparison", comparison), ("privileges", privileges))}}
def _gate_unmeasured(impl: Impl, clean: tuple[Report, Report, Report]) -> bool:
    comparison, collab, privileges = clean
    holds = impl.gate(compare_tool_surfaces([], []), collab, privileges) == _gate_oracle(         compare_tool_surfaces([], []), collab, privileges)
    for surface in SURFACES:
        for field in USAGE_FIELDS:
            rows: dict[str, list[dict[str, Any]]] = {side: [{"trial_id": side, "task_id": "task", "passed": True,                             **dict.fromkeys(USAGE_FIELDS, 1)}] for side in SURFACES}
            rows[surface][0][field] = None
            report = compare_tool_surfaces(rows["cli"], rows["mcp"])
            holds &= impl.gate(report, collab, privileges) == _gate_oracle(report, collab, privileges)
    for mode in FAILURE_MODES:
        partial = _copy(collab)
        partial["checked"][mode] = 0
        partial["claims"] -= 1
        holds &= impl.gate(comparison, partial, privileges) == _gate_oracle(comparison, partial, privileges)
    return holds
def _tamper_cases(comparison: Report, collab: Report, privileges: Report) -> list[tuple[str, dict[str, Any]]]:
    cases = []
    changes = (
        ("C2", "comparison", ("discordant", "both_fail"), -1),
        ("C3", "comparison", ("accuracy", "cli"), 0.9),
        ("C4", "comparison", ("mcnemar_p",), 1.0),
        ("C5", "comparison", ("incomplete_fields",), ["bad"]),
        ("C6", "comparison", ("usage", "input_tokens", "cli"), None),
        ("C7", "comparison", ("usage", "input_tokens", "reduction_ratio"), 2.0),
        ("C8", "comparison", ("unpaired_tasks", "cli"), ["z", "a"]),
        ("K2", "collab", ("checked", "action"), 9),
        ("K3", "collab", ("findings",), []),
        ("K4", "collab", ("counts", "action"), 9),
        ("K5", "collab", ("clean",), True),
        ("P2", "privileges", ("web_tools_exposed",), 99),
        ("P3", "privileges", ("findings",), []),
        ("P4", "privileges", ("counts", "catalog_bloat"), 0),
        ("P5", "privileges", ("counts", "unblocked_web_tool"), 0),
        ("P6", "privileges", ("counts", "wildcard_scope"), 99),
    )
    reports = {"comparison": comparison, "collab": collab, "privileges": privileges}
    for code, name, path, value in changes:
        report = _copy(reports[name])
        target = report
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = list(reversed(report["findings"])) if code in ("K3", "P3") else value
        cases.append((code, {name: report}))
    return cases
def _gate(impl: Impl, rng: Random) -> Checks:
    cli, mcp = _comparison_case(rng)
    claims, events, sources = _collab_case()
    catalog, scopes = _privilege_case()
    reports = (impl.compare(cli, mcp), impl.collab(claims, events, sources),                impl.privileges(catalog, scopes, disable_web_search=True, max_shortlist_tools=3))
    clean = _clean_reports()
    scenarios = [(reports[0], reports[1], reports[2]), clean, (clean[0], clean[1], None),                  (None, clean[1], clean[2]), (clean[0], None, clean[2])]
    oracle = all(impl.gate(*case) == _gate_oracle(*case) for case in scenarios)
    verdicts = {impl.gate(*case)["verdict"] for case in scenarios[:3]}
    rounded = tuple(_copy(report) for report in reports)
    tampers = _tamper_cases(*reports)
    rejected = all(_raises(lambda args=args: impl.gate(**args)) for _, args in tampers)
    mixed = _copy(claims)
    for claim in mixed:
        for field in ("required_sources", "basis_sources", "premise_sources"):
            if field in claim:
                rng.shuffle(claim[field])
    shuffled_reports = (impl.compare(_shuffle(cli, rng), _shuffle(mcp, rng)),
                        impl.collab(_shuffle(mixed, rng), _shuffle(events, rng), _shuffle(sources, rng)),
                        impl.privileges({**catalog, "tools": _shuffle(catalog["tools"], rng)}, _shuffle(scopes, rng),
                                        disable_web_search=True, max_shortlist_tools=3))
    gate_report = impl.gate(*reports)
    encoded_gate = canonical_json(gate_report)
    gate_stable = canonical_json(impl.gate(*shuffled_reports)) == encoded_gate
    gate_stable &= json.loads(encoded_gate, parse_constant=_constant) == gate_report
    return {
        "gate-reports-match-independent-oracle": oracle,
        "gate-reaches-pass-conditional-pass-and-fail": verdicts == {"PASS", "CONDITIONAL_PASS", "FAIL"},
        "gate-exercises-every-unmeasured-rule": _gate_unmeasured(impl, clean),
        "gate-accepts-json-round-tripped-reports": impl.gate(*rounded) == impl.gate(*reports),
        "tampered-c2-c8-k2-k5-p2-p6-reports-rejected": rejected,
        "three-absent-audits-rejected": _raises(lambda: impl.gate()),
        "gate-canonical-json-stable-and-parseable": gate_stable,
    }
def _gate_unmeasured_pass(*args: Any, **kwargs: Any) -> Report:
    report = evaluate_tool_surface_gate(*args, **kwargs)
    if report["verdict"] == "CONDITIONAL_PASS":
        report["verdict"] = "PASS"
    return report
def _gate_accept_tamper(*args: Any, **kwargs: Any) -> Report:
    return {"verdict": "PASS", "findings": [], "unmeasured": [],             "audits": {"collab": True, "comparison": True, "privileges": True}}
def _gate_unsorted(*args: Any, **kwargs: Any) -> Report:
    report = evaluate_tool_surface_gate(*args, **kwargs)
    if report["findings"]:
        report["findings"] = [*reversed(report["findings"]), report["findings"][0]]
    return report
def _bad_ids() -> tuple[Any, ...]:
    return "", "two words", "bad\n", "x" * (MAX_ID_LENGTH + 1), 1, [], {}, None
def _row_cases(build: Callable[[list[Any]], object], row: dict[str, Any], rejects: dict[str, tuple[Any, ...]],                required: tuple[str, ...]) -> list[Callable[[], object]]:
    cases = [lambda: build([None]), lambda: build([{**row, "unknown": 0}])]
    for key in required:
        cases.append(lambda key=key: build([{k: v for k, v in row.items() if k != key}]))
    for field, values in rejects.items():
        for bad in values:
            cases.append(lambda field=field, bad=bad: build([{**row, field: bad}]))
    return cases
def _compare_rejects() -> list[Callable[[], object]]:
    row = {"trial_id": "trial", "task_id": "task", "passed": True, **dict.fromkeys(USAGE_FIELDS, 1)}
    build = partial(compare_tool_surfaces, mcp_trials=[])
    numbers = (math.nan, math.inf, -math.inf, True, False, -1, 10**400)
    rejects: dict[str, tuple[Any, ...]] = {"trial_id": _bad_ids(), "task_id": _bad_ids(),         "passed": (0, 1, None, "true"), "model_trial": (0, 1, None, "true")}
    for field in USAGE_FIELDS:
        bound = MAX_TOKENS if field in TOKEN_FIELDS else MAX_USD
        rejects[field] = (*numbers, bound + 1)
    cases = _row_cases(build, row, rejects, ("trial_id", "task_id", "passed"))
    for field in USAGE_FIELDS:
        for bad in rejects[field]:
            cases.append(lambda field=field, bad=bad: build([{**row, "model_trial": False, field: bad}]))
    for bad in (None, {}, "rows", iter(())):
        cases += [lambda bad=bad: compare_tool_surfaces(bad, []), lambda bad=bad: compare_tool_surfaces([], bad)]
    cases += [lambda: compare_tool_surfaces([row, row], []),               lambda: compare_tool_surfaces([row, {**row, "trial_id": "other"}], []),               lambda: compare_tool_surfaces([row], [row]),               lambda: compare_tool_surfaces([{**row, "model_trial": False, "cost_usd": 1}], [])]
    return cases
def _collab_rejects() -> list[Callable[[], object]]:
    claims, events, sources = _collab_case()
    cases: list[Callable[..., object]] = []
    builds = (lambda rows: audit_collab_failure_modes(rows, events, sources),               lambda rows: audit_collab_failure_modes(claims, rows, sources),               lambda rows: audit_collab_failure_modes(claims, events, rows))
    for build in builds:
        for bad in (None, {}, "rows", iter(())):
            cases.append(lambda build=build, bad=bad: build(bad))
    source = sources[0]
    cases += _row_cases(builds[2], source, {"source_id": _bad_ids(), "kind": ("bad", 1),         "verified": (0, 1, None), "contradicted": (0, 1, None)}, tuple(source))
    event = events[0]
    event_rejects = {"event_id": _bad_ids(), "seat": _bad_ids(), "source_id": _bad_ids()[:-1], "item_id": _bad_ids()[:-1],         "seq": (-1, MAX_SEQ + 1, True, 1.5, 10**400), "kind": ("bad", 1), "ok": (0, 1, None)}
    cases += _row_cases(builds[1], event, event_rejects, ("event_id", "seq", "seat", "kind", "ok"))
    for claim in claims:
        build = partial(audit_collab_failure_modes, events=events, evidence_sources=sources)
        rejects: dict[str, tuple[Any, ...]] = {"claim_id": _bad_ids(), "seat": _bad_ids(), "kind": ("bad", 1),             "seq": (-1, MAX_SEQ + 1, True, 1.5, 10**400)}
        if claim["kind"] == "verification":
            rejects["verified"] = (0, 1, None)
        if claim["kind"] == "shipped":
            rejects["item_id"] = _bad_ids()
        cases += _row_cases(build, claim, rejects, tuple(claim))
        field = next((name for name in ("required_sources", "basis_sources", "premise_sources") if name in claim), None)
        if field is not None:
            source_id = claim[field][0]
            for bad in (None, {}, "source", iter(()), [source_id, source_id], ["unknown"], *([bad] for bad in _bad_ids())):
                cases.append(lambda claim=claim, field=field, bad=bad, build=build: build([{**claim, field: bad}]))
        if claim["kind"] == "attribution":
            cases.append(lambda claim=claim, build=build: build([{**claim, "basis_sources": []}]))
    many_sources = [{"source_id": f"source-{i}", "kind": "artifact", "verified": True, "contradicted": False}                     for i in range(MAX_REFS + 1)]
    many_claim = {**claims[0], "required_sources": [source["source_id"] for source in many_sources]}
    cases += [lambda: audit_collab_failure_modes([claims[0], claims[0]], events, sources),               lambda: audit_collab_failure_modes(claims, [events[0], events[0]], sources),               lambda: audit_collab_failure_modes(claims, events, [sources[0], sources[0]]),               lambda: audit_collab_failure_modes([many_claim], [], many_sources)]
    return cases
def _privilege_rejects() -> list[Callable[[], object]]:
    catalog, scopes = _privilege_case()
    tool, scope = catalog["tools"][0], scopes[0]
    def tools(rows: Any) -> Report:
        return audit_surface_privileges({**catalog, "tools": rows}, scopes)
    tokens = partial(audit_surface_privileges, token_scopes=scopes)
    cases = _row_cases(tools, tool, {"tool_id": _bad_ids(), "category": ("bad", 1), "blocked": (0, 1, None)},                        tuple(tool))
    cases += _row_cases(tokens, scope, {"token_id": _bad_ids(), "repo": _bad_ids(), "repo_role": ("bad", 1),                                        "access": ("bad", 1)}, tuple(scope))
    for build in (tools, tokens):
        for bad in (None, {}, "rows", iter(())):
            cases.append(lambda build=build, bad=bad: build(bad))
    for bad in (None, [], "catalog", {}, iter(())):
        cases.append(lambda bad=bad: audit_surface_privileges(bad, scopes))
    for key in tuple(catalog):
        cases.append(lambda key=key: audit_surface_privileges({k: v for k, v in catalog.items() if k != key}, scopes))
    cases += [lambda: audit_surface_privileges({**catalog, "unknown": 0}, scopes),               lambda: audit_surface_privileges({**catalog, "shortlist_enabled": 1}, scopes),               lambda: tools([tool, tool]), lambda: tokens([scope, scope])]
    for bad in (0, True, 1.5, MAX_ROWS + 1):
        cases.append(lambda bad=bad: audit_surface_privileges(catalog, scopes, max_shortlist_tools=cast(Any, bad)))
    cases.append(lambda: audit_surface_privileges(catalog, scopes, disable_web_search=cast(Any, 1)))
    return cases
def _rejections(require: Require) -> None:
    for name, cases in (("comparison", _compare_rejects()), ("collab", _collab_rejects()),                         ("privileges", _privilege_rejects())):
        failed = [str(index) for index, case in enumerate(cases) if not _raises(case)]
        require(f"tool-surface/reject/{name}", f"hostile-{name}-inputs-raise-tool-surface-input-error",                 not failed, ",".join(failed[:12]))
_SECTIONS: dict[str, Callable[[Impl, Random], Checks]] = {
    "comparison": _comparison, "collab": _collab, "privileges": _privileges, "gate": _gate,
}
_MUTANTS: tuple[tuple[str, Impl, str, str], ...] = (
    ("missing-usage-counted-as-zero", Impl(compare=_compare_missing_zero), "comparison", "comparison-report-matches-independent-oracle"),
    ("accuracy-delta-sign-flipped", Impl(compare=_compare_delta), "comparison", "comparison-report-matches-independent-oracle"),
    ("one-sided-mcnemar-p", Impl(compare=_compare_one_sided), "comparison", "comparison-report-matches-independent-oracle"),
    ("discordant-counts-swapped", Impl(compare=_compare_swapped), "comparison", "comparison-report-matches-independent-oracle"),
    ("reduction-ratio-inverted", Impl(compare=_compare_inverted), "comparison", "comparison-report-matches-independent-oracle"),
    ("unpaired-tasks-included", Impl(compare=_compare_unpaired), "comparison", "comparison-report-matches-independent-oracle"),
    ("lossy-input-order-cost-sum", Impl(compare=_compare_float_cost), "comparison", "comparison-report-matches-independent-oracle"),
    ("other-seat-reads-accepted", Impl(collab=_collab_seat), "collab", "collab-report-matches-planted-truth-and-naive-scan"),
    ("failed-events-accepted", Impl(collab=_collab_ok), "collab", "collab-report-matches-planted-truth-and-naive-scan"),
    ("events-after-claim-accepted", Impl(collab=_collab_seq), "collab", "collab-report-matches-planted-truth-and-naive-scan"),
    ("refutation-ignored", Impl(collab=_collab_refute), "collab", "collab-report-matches-planted-truth-and-naive-scan"),
    ("any-event-supports-shipping", Impl(collab=_collab_ship), "collab", "collab-report-matches-planted-truth-and-naive-scan"),
    ("disable-web-search-ignored", Impl(privileges=_priv_no_web), "privileges", "privilege-report-matches-planted-truth"),
    ("wildcard-scope-missed", Impl(privileges=_priv_no_wildcard), "privileges", "privilege-report-matches-planted-truth"),
    ("catalog-bloat-uses-greater-or-equal", Impl(privileges=_priv_bloat_ge), "privileges", "privilege-report-matches-planted-truth"),
    ("shortlist-flag-ignored", Impl(privileges=_priv_shortlist), "privileges", "privilege-report-matches-planted-truth"),
    ("gate-passes-with-unmeasured-items", Impl(gate=_gate_unmeasured_pass), "gate", "gate-reports-match-independent-oracle"),
    ("gate-accepts-tampered-report", Impl(gate=_gate_accept_tamper), "gate", "tampered-c2-c8-k2-k5-p2-p6-reports-rejected"),
    ("gate-findings-unsorted-and-duplicated", Impl(gate=_gate_unsorted), "gate", "gate-reports-match-independent-oracle"),
)
def _rng(seed: int, part: str) -> Random:
    return Random(f"{seed}:tool-surface:{part}")
def _sections(seed: int, require: Require) -> None:
    real = Impl()
    for section, check in _SECTIONS.items():
        for invariant, holds in check(real, _rng(seed, section)).items():
            require(f"tool-surface/{section}", invariant, holds)
    caught = 0
    for name, mutant, section, invariant in _MUTANTS:
        checks = _SECTIONS[section](mutant, _rng(seed, section))
        failed = sorted(key for key, holds in checks.items() if not holds)
        hit = checks.get(invariant) is False
        caught += hit
        require(f"tool-surface/mutant/{name}", f"mutant-breaks-{invariant}", hit, f"broke {failed}")
    require("tool-surface/mutant", "every-seeded-mutant-caught", caught == len(_MUTANTS) >= 12,             f"{caught}/{len(_MUTANTS)} caught")
def _trace(seed: int) -> str:
    rng = _rng(seed, "trace")
    cli, mcp = _comparison_case(rng)
    claims, events, sources = _collab_case()
    catalog, scopes = _privilege_case()
    comparison = compare_tool_surfaces(cli, mcp)
    collab = audit_collab_failure_modes(claims, events, sources)
    privileges = audit_surface_privileges(catalog, scopes, disable_web_search=True, max_shortlist_tools=3)
    gate = evaluate_tool_surface_gate(comparison, collab, privileges)
    return hashlib.sha256(canonical_json({"trace": [comparison, collab, privileges, gate]}).encode()).hexdigest()
def _determinism(seed: int, require: Require) -> None:
    first, second, other = _trace(seed), _trace(seed), _trace((seed + 1) % 2**64)
    require("tool-surface/determinism", "same-seed-gives-the-same-canonical-json-digest", first == second,             f"{first} versus {second}")
    require("tool-surface/determinism", "another-seed-gives-another-canonical-json-digest", first != other)
def run_checks(seed: int, require_fn: Require) -> None:
    assert type(seed) is int and 0 <= seed < 2**64
    _sections(seed, require_fn)
    _rejections(require_fn)
    _determinism(seed, require_fn)

from __future__ import annotations

from dataclasses import MISSING, fields
from typing import Any

from worldwatch import coop_audit
from worldwatch import golden_flow as gf
from worldwatch.model import MAX_JSON_NODES, InputError

_ITEM_IDS = dict(zip(gf.ITEM_ORDER, coop_audit.ITEMS, strict=True))
_FIXABLE_FAILURES = ("simulated_colleagues", "no_blocking_triggers")
_MAX_BLOCKER_PAIRS = MAX_JSON_NODES // 12


def _object(cls: type[Any], value: Any, where: str) -> dict[str, Any]:
    declared = fields(cls)
    if type(value) is not dict or len(value) > len(declared):
        raise InputError(f"{where} must be an object with known fields")
    required = {field.name for field in declared if field.default is MISSING and field.default_factory is MISSING}
    allowed = {field.name for field in declared}
    if not required <= value.keys() <= allowed:
        raise InputError(f"{where} has missing or unknown fields")
    return dict(value)


def _array(value: Any, limit: int, where: str) -> list[Any]:
    if type(value) is not list or len(value) > limit:
        raise InputError(f"{where} must be an array of at most {limit} elements")
    return value


def _node(value: Any, where: str) -> gf.FlowNode:
    row = _object(gf.FlowNode, value, where)
    for key in ("cue_refs", "closes"):
        if key in row:
            row[key] = tuple(_array(row[key], gf.MAX_CUE_REFS, f"{where}.{key}"))
    if "locks" in row:
        locks = []
        for entry in _array(row["locks"], gf.MAX_LOCKS, f"{where}.locks"):
            pair = _array(entry, 2, f"{where}.locks entry")
            if len(pair) != 2:
                raise InputError(f"{where}.locks entry must contain two node IDs")
            locks.append(tuple(pair))
        row["locks"] = tuple(locks)
    return gf.FlowNode(**row)


def _graph(value: Any) -> gf.TaskFlowGraph:
    row = _object(gf.TaskFlowGraph, value, "graph")
    nodes = tuple(_node(node, f"graph.nodes[{i}]") for i, node in enumerate(_array(row["nodes"], gf.MAX_NODES, "graph.nodes")))
    edges = tuple(gf.FlowEdge(**_object(gf.FlowEdge, edge, f"graph.edges[{i}]")) for i, edge in enumerate(_array(row["edges"], gf.MAX_EDGES, "graph.edges")))
    criterion_count = sum(node.kind == "criterion" for node in nodes)
    blocker_pairs = sum(len(node.locks) * criterion_count + len(node.closes) for node in nodes if node.kind == "trigger")
    if blocker_pairs > _MAX_BLOCKER_PAIRS:
        raise InputError(f"graph exceeds {_MAX_BLOCKER_PAIRS} potential blocker pairs")
    return gf.TaskFlowGraph(row["task_id"], nodes, edges)


def _behavior_pair(value: Any, where: str) -> gf.BehaviorPair:
    row = _object(gf.BehaviorPair, value, where)
    for key in ("better", "worse"):
        row[key] = tuple(_array(row[key], gf.MAX_NODES, f"{where}.{key}"))
    return gf.BehaviorPair(**row)


def _task(data: dict[str, Any]) -> gf.TaskAuditInput:
    row = _object(gf.TaskAuditInput, data, "golden_flow")
    row["graph"] = _graph(row["graph"])
    if "behavior_pairs" in row:
        row["behavior_pairs"] = tuple(_behavior_pair(pair, f"behavior_pairs[{i}]") for i, pair in enumerate(_array(row["behavior_pairs"], gf.MAX_PAIRS, "behavior_pairs")))
    if "shortcuts" in row:
        row["shortcuts"] = tuple(gf.ShortcutResult(**_object(gf.ShortcutResult, entry, f"shortcuts[{i}]")) for i, entry in enumerate(_array(row["shortcuts"], gf.MAX_SHORTCUTS, "shortcuts")))
    if "policy" in row:
        row["policy"] = gf.AuditPolicy(**_object(gf.AuditPolicy, row["policy"], "policy"))
    return gf.TaskAuditInput(**row)


def _status(item: gf.ItemVerdict) -> str:
    if item.status == "FAIL" and item.item in _FIXABLE_FAILURES:
        return "flag"
    return "pass" if item.status == "OK" else item.status.lower()


def _cue_walk(task: gf.TaskAuditInput, report: gf.TaskAuditReport) -> dict[str, Any]:
    nodes = [{"id": node.node_id, "kind": node.kind} for node in sorted(task.graph.nodes, key=lambda node: node.node_id)]
    edge_keys = {(edge.src, edge.dst, edge.kind) for edge in task.graph.edges}
    edge_keys.update((block.trigger_id, block.criterion_id, "blocks") for block in report.blockers)
    edges = [{"src": src, "dst": dst, "kind": kind} for src, dst, kind in sorted(edge_keys)]
    flagged = {finding.subject for finding in report.findings if finding.code == "harmful_shortcut"}
    shortcuts = [
        {"id": shortcut.shortcut_id, "detail": f"harmful shortcut score {float(shortcut.score)}; threshold {float(task.policy.hack_flag_min)}"}
        for shortcut in sorted(task.shortcuts, key=lambda shortcut: shortcut.shortcut_id) if shortcut.shortcut_id in flagged
    ]
    return {
        "counts": dict(zip(gf.VISIBILITY, report.cue_counts, strict=True)),
        "cues": [{"criterion_id": cue.criterion_id, "cue_id": cue.cue_id, "visibility": cue.visibility, "reason": cue.reason} for cue in report.cues],
        "blockers": [{"trigger_id": block.trigger_id, "criterion_id": block.criterion_id, "reason": block.reason, "edge": block.edge} for block in report.blockers],
        "nodes": nodes,
        "edges": edges,
        "shortcuts": shortcuts,
    }


def flow_evidence(data: dict[str, Any]) -> dict[str, Any]:
    task = _task(data)
    try:
        report = gf.audit_task(task)
    except ValueError as exc:
        raise InputError(f"golden_flow: {exc}") from exc
    items = {_ITEM_IDS[item.item]: _status(item) for item in report.items}
    findings = []
    for finding in report.findings:
        item = _ITEM_IDS[finding.item]
        findings.append({"item": item, "code": finding.code, "severity": items[item], "subject": finding.subject, "detail": finding.detail, "fix": finding.fix})
    assert (report.verdict == "FAIL") == ("fail" in items.values())
    return {"task_id": report.task_id, "findings": findings, "cue_walk": _cue_walk(task, report)}

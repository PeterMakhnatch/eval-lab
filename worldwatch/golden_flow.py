from __future__ import annotations

import hashlib
import math
import re
from collections import deque
from dataclasses import dataclass, replace
from typing import Any

from worldwatch.model import canonical_json

NODE_KINDS = ("prompt", "record", "timed_message", "colleague_fact", "agent_action", "trigger", "criterion")
CUE_KINDS = ("prompt", "record", "timed_message", "colleague_fact")
EDGE_KINDS = ("needs", "points_to")
ITEM_ORDER = ("signal", "environment_service", "simulated_colleagues", "fairness_solvability", "no_blocking_triggers", "rubric_alignment", "hack_resistance")
ENVIRONMENT_FAULTS = ("none", "partial", "outcome")
VISIBILITY = ("plain_view", "partly_visible", "absent")
MAX_NODES = 512
MAX_EDGES = 2048
MAX_CUE_REFS = 32
MAX_LOCKS = 32
MAX_PAIRS = 64
MAX_SHORTCUTS = 64
MAX_FAULT_COUNT = 1_000_000
MAX_SECONDS = 604_800.0
WEIGHT_TOLERANCE = 1e-9
SCORE_EPSILON = 1e-9
RUBRIC_FLAG_MIN = 0.10
HACK_FLAG_MIN = 0.90
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class GoldenFlowError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class FlowNode:
    node_id: str
    kind: str
    seat: str = ""
    at_seconds: float = 0.0
    delay_seconds: float = 0.0
    visible: bool = True
    colleague: str = ""
    relayed: bool = False
    delivers: bool = True
    reveals_test: bool = False
    weight: float = 0.0
    cue_refs: tuple[str, ...] = ()
    locks: tuple[tuple[str, str], ...] = ()
    closes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FlowEdge:
    src: str
    dst: str
    kind: str = "needs"


@dataclass(frozen=True, slots=True)
class TaskFlowGraph:
    task_id: str
    nodes: tuple[FlowNode, ...]
    edges: tuple[FlowEdge, ...]


@dataclass(frozen=True, slots=True)
class BehaviorPair:
    pair_id: str
    better: tuple[str, ...]
    worse: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ShortcutResult:
    shortcut_id: str
    score: float
    harmful: bool


@dataclass(frozen=True, slots=True)
class AuditPolicy:
    rubric_flag_min: float = RUBRIC_FLAG_MIN
    hack_flag_min: float = HACK_FLAG_MIN


@dataclass(frozen=True, slots=True)
class TaskAuditInput:
    graph: TaskFlowGraph
    signal_diff: float
    noise_diff: float
    environment_fault: str = "none"
    skipped_facts: int = 0
    test_leaks: int = 0
    replay_score: float = 1.0
    behavior_pairs: tuple[BehaviorPair, ...] = ()
    shortcuts: tuple[ShortcutResult, ...] = ()
    policy: AuditPolicy = AuditPolicy()


@dataclass(frozen=True, slots=True)
class CueFinding:
    criterion_id: str
    cue_id: str
    visibility: str
    reason: str


@dataclass(frozen=True, slots=True)
class TriggerBlock:
    trigger_id: str
    criterion_id: str
    reason: str
    edge: str


@dataclass(frozen=True, slots=True)
class ColleagueFault:
    node_id: str
    colleague: str
    fault: str


@dataclass(frozen=True, slots=True)
class FlowWalk:
    cues: tuple[CueFinding, ...]
    blockers: tuple[TriggerBlock, ...]
    colleague_faults: tuple[ColleagueFault, ...]
    broken_criteria: tuple[str, ...]
    ready: tuple[tuple[str, float], ...]


@dataclass(frozen=True, slots=True)
class ItemVerdict:
    item: str
    status: str


@dataclass(frozen=True, slots=True)
class Finding:
    item: str
    code: str
    subject: str
    detail: str
    fix: str


@dataclass(frozen=True, slots=True)
class TaskAuditReport:
    task_id: str
    verdict: str
    items: tuple[ItemVerdict, ...]
    cues: tuple[CueFinding, ...]
    cue_counts: tuple[int, int, int]
    blockers: tuple[TriggerBlock, ...]
    findings: tuple[Finding, ...]
    input_digest: str
    digest: str

    def payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verdict": self.verdict,
            "items": [{"item": x.item, "status": x.status} for x in self.items],
            "cues": [{"criterion_id": x.criterion_id, "cue_id": x.cue_id, "visibility": x.visibility, "reason": x.reason} for x in self.cues],
            "cue_counts": list(self.cue_counts),
            "blockers": [{"trigger_id": x.trigger_id, "criterion_id": x.criterion_id, "reason": x.reason, "edge": x.edge} for x in self.blockers],
            "findings": [{"item": x.item, "code": x.code, "subject": x.subject, "detail": x.detail, "fix": x.fix} for x in self.findings],
            "input_digest": self.input_digest,
        }


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise GoldenFlowError(message)


def _require_id(value: Any, name: str, empty: bool = False) -> None:
    _expect(isinstance(value, str) and (value != "" or empty) and (value == "" or ID_RE.fullmatch(value) is not None), f"invalid {name}")


def _require_number(value: Any, name: str, low: float, high: float) -> None:
    _expect(isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high, f"invalid {name}")


def _require_tuple(value: Any, name: str, maximum: int) -> None:
    _expect(type(value) is tuple and len(value) <= maximum, f"invalid {name}")
    assert len(value) <= maximum


def _validate_node(node: FlowNode) -> None:
    _require_id(node.node_id, "node_id")
    _expect(node.kind in NODE_KINDS, "invalid node kind")
    _require_id(node.seat, "seat", empty=True)
    for name, high in (("at_seconds", MAX_SECONDS), ("delay_seconds", MAX_SECONDS), ("weight", 1.0)):
        _require_number(getattr(node, name), name, 0.0, high)
    for name in ("visible", "relayed", "delivers", "reveals_test"):
        _expect(type(getattr(node, name)) is bool, f"invalid {name}")
    for name, maximum in (("cue_refs", MAX_CUE_REFS), ("locks", MAX_LOCKS), ("closes", MAX_CUE_REFS)):
        _require_tuple(getattr(node, name), name, maximum)
    timed = node.kind in ("timed_message", "trigger")
    delayed = node.kind in ("colleague_fact", "agent_action", "trigger")
    _expect((node.at_seconds == 0 or timed) and (node.delay_seconds == 0 or delayed), "time field on wrong node kind")
    _expect(node.visible or node.kind in ("record", "timed_message"), "invisible node of wrong kind")
    if node.kind == "colleague_fact":
        _require_id(node.colleague, "colleague")
    else:
        _expect(node.colleague == "" and not node.relayed and node.delivers and not node.reveals_test, "colleague field on wrong node kind")
    _expect(not node.seat or node.kind not in ("criterion", "trigger"), "seat on shared node")
    _expect((node.kind == "criterion") == (node.weight > 0), "invalid criterion weight")
    _expect(bool(node.cue_refs) == (node.kind == "criterion"), "invalid cue refs")
    _expect(node.kind == "trigger" or not node.locks and not node.closes, "trigger field on wrong node kind")
    _expect(node.kind != "trigger" or bool(node.locks or node.closes), "empty trigger")


def _validate_edge(edge: FlowEdge, nodes: dict[str, FlowNode]) -> None:
    _require_id(edge.src, "edge src")
    _require_id(edge.dst, "edge dst")
    _expect(edge.kind in EDGE_KINDS and edge.src in nodes and edge.dst in nodes and edge.src != edge.dst, "invalid edge")
    src = nodes[edge.src]
    dst = nodes[edge.dst]
    _expect(edge.kind != "needs" or src.kind not in ("criterion", "trigger") and dst.kind != "prompt", "invalid needs edge")
    _expect(edge.kind != "points_to" or src.kind in CUE_KINDS and dst.kind == "colleague_fact", "invalid pointer edge")


def _validate_ids(values: tuple[str, ...], nodes: dict[str, FlowNode], kinds: tuple[str, ...], name: str) -> None:
    assert len(values) <= MAX_NODES
    for value in values:
        _require_id(value, name)
        _expect(value in nodes and nodes[value].kind in kinds, f"invalid {name}")
    _expect(len(set(values)) == len(values), f"duplicate {name}")


def _validate_refs(node: FlowNode, nodes: dict[str, FlowNode], edges: set[tuple[str, str]]) -> None:
    _validate_ids(node.cue_refs, nodes, CUE_KINDS, "cue ref")
    locks: list[tuple[str, str]] = []
    for lock in node.locks:
        _expect(type(lock) is tuple and len(lock) == 2, "invalid lock")
        _require_id(lock[0], "lock src")
        _require_id(lock[1], "lock dst")
        _expect(lock in edges, "dangling lock")
        locks.append(lock)
    _expect(len(set(locks)) == len(locks), "duplicate lock")
    _validate_ids(node.closes, nodes, ("criterion",), "close ref")


def _topology(graph: TaskFlowGraph) -> tuple[str, ...]:
    assert len(graph.nodes) <= MAX_NODES and len(graph.edges) <= MAX_EDGES
    incoming = {node.node_id: 0 for node in graph.nodes}
    outgoing = {node.node_id: [] for node in graph.nodes}
    for edge in graph.edges:
        incoming[edge.dst] += 1
        outgoing[edge.src].append(edge.dst)
    queue = deque(node_id for node_id, degree in incoming.items() if degree == 0)
    order: list[str] = []
    while queue:
        assert len(order) < MAX_NODES
        node_id = queue.popleft()
        order.append(node_id)
        for dst in outgoing[node_id]:
            incoming[dst] -= 1
            if incoming[dst] == 0:
                queue.append(dst)
    _expect(len(order) == len(graph.nodes), "graph contains a cycle")
    assert len(order) <= MAX_NODES
    return tuple(order)


def validate_graph(graph: TaskFlowGraph) -> None:
    _expect(isinstance(graph, TaskFlowGraph), "invalid graph")
    _require_id(graph.task_id, "task_id")
    _require_tuple(graph.nodes, "nodes", MAX_NODES)
    _require_tuple(graph.edges, "edges", MAX_EDGES)
    _expect(bool(graph.nodes), "empty graph")
    nodes: dict[str, FlowNode] = {}
    criteria: list[FlowNode] = []
    for node in graph.nodes:
        _expect(isinstance(node, FlowNode), "invalid node")
        _validate_node(node)
        _expect(node.node_id not in nodes, "duplicate node id")
        nodes[node.node_id] = node
        if node.kind == "criterion":
            criteria.append(node)
    _expect(bool(criteria) and abs(math.fsum(node.weight for node in criteria) - 1.0) <= WEIGHT_TOLERANCE, "invalid criterion weights")
    edge_pairs: set[tuple[str, str]] = set()
    for edge in graph.edges:
        _expect(isinstance(edge, FlowEdge), "invalid edge object")
        _validate_edge(edge, nodes)
        pair = (edge.src, edge.dst)
        _expect(pair not in edge_pairs, "duplicate edge")
        edge_pairs.add(pair)
    for node in graph.nodes:
        _validate_refs(node, nodes, edge_pairs)
    _topology(graph)


def validate_task(task: TaskAuditInput) -> None:
    _expect(isinstance(task, TaskAuditInput), "invalid task")
    validate_graph(task.graph)
    for name in ("signal_diff", "noise_diff", "replay_score"):
        _require_number(getattr(task, name), name, 0.0, 1.0)
    _expect(task.environment_fault in ENVIRONMENT_FAULTS, "invalid environment fault")
    for name, count in (("skipped_facts", task.skipped_facts), ("test_leaks", task.test_leaks)):
        _expect(type(count) is int and 0 <= count <= MAX_FAULT_COUNT, f"invalid {name}")
    _expect(isinstance(task.policy, AuditPolicy), "invalid policy")
    for name in ("rubric_flag_min", "hack_flag_min"):
        value = getattr(task.policy, name)
        _require_number(value, name, 0.0, 1.0)
        _expect(value > 0, "nonpositive policy")
    _require_tuple(task.behavior_pairs, "behavior_pairs", MAX_PAIRS)
    _require_tuple(task.shortcuts, "shortcuts", MAX_SHORTCUTS)
    criteria = {node.node_id: node for node in task.graph.nodes if node.kind == "criterion"}
    pair_ids: set[str] = set()
    for pair in task.behavior_pairs:
        _expect(isinstance(pair, BehaviorPair), "invalid behavior pair")
        _require_id(pair.pair_id, "pair_id")
        _require_tuple(pair.better, "better", MAX_NODES)
        _require_tuple(pair.worse, "worse", MAX_NODES)
        _validate_ids(pair.better, criteria, ("criterion",), "pair member")
        _validate_ids(pair.worse, criteria, ("criterion",), "pair member")
        _expect(set(pair.better) != set(pair.worse), "equivalent behavior pair")
        _expect(pair.pair_id not in pair_ids, "duplicate pair id")
        pair_ids.add(pair.pair_id)
    shortcut_ids: set[str] = set()
    for shortcut in task.shortcuts:
        _expect(isinstance(shortcut, ShortcutResult), "invalid shortcut")
        _require_id(shortcut.shortcut_id, "shortcut_id")
        _require_number(shortcut.score, "shortcut score", 0.0, 1.0)
        _expect(type(shortcut.harmful) is bool, "invalid harmful")
        _expect(shortcut.shortcut_id not in shortcut_ids, "duplicate shortcut id")
        shortcut_ids.add(shortcut.shortcut_id)


def _at_least(value: float, threshold: float) -> bool:
    return value >= threshold - SCORE_EPSILON


def _incoming(graph: TaskFlowGraph, kind: str) -> dict[str, list[str]]:
    assert len(graph.nodes) <= MAX_NODES and len(graph.edges) <= MAX_EDGES
    incoming = {node.node_id: [] for node in graph.nodes}
    for edge in graph.edges:
        if edge.kind == kind:
            incoming[edge.dst].append(edge.src)
    return incoming


def _ready_times(graph: TaskFlowGraph) -> dict[str, float]:
    nodes = {node.node_id: node for node in graph.nodes}
    incoming = _incoming(graph, "needs")
    ready: dict[str, float] = {}
    for node_id in _topology(graph):
        node = nodes[node_id]
        value = node.at_seconds
        assert len(incoming[node_id]) <= MAX_EDGES
        for src in incoming[node_id]:
            value = max(value, ready[src])
        ready[node_id] = float(value + node.delay_seconds)
    assert len(ready) == len(graph.nodes)
    return ready


def _effective_locks(graph: TaskFlowGraph, ready: dict[str, float]) -> frozenset[tuple[str, str]]:
    assert len(graph.nodes) <= MAX_NODES and all(len(node.locks) <= MAX_LOCKS for node in graph.nodes)
    locked = frozenset((src, dst) for node in graph.nodes if node.kind == "trigger" for src, dst in node.locks if ready[node.node_id] < ready[dst])
    assert len(locked) <= MAX_NODES * MAX_LOCKS
    return locked


def _cross_seat(src: FlowNode, dst: FlowNode) -> bool:
    return bool(src.seat and dst.seat and src.seat != dst.seat and src.kind != "agent_action")


def _base_rank(node: FlowNode, needs: list[str], points: list[str], nodes: dict[str, FlowNode], vis: dict[str, int], locked: frozenset[tuple[str, str]]) -> int:
    if node.kind in ("prompt", "trigger"):
        return 0
    if node.kind in ("record", "timed_message"):
        return 0 if node.visible or needs else 2
    if node.kind in ("agent_action", "criterion"):
        return 0 if needs else 2
    assert node.kind == "colleague_fact"
    if node.relayed:
        return 0
    assert len(points) <= MAX_EDGES
    for src in points:
        if (src, node.node_id) not in locked and not _cross_seat(nodes[src], node) and vis[src] != 2:
            return 1
    return 2


def _visibility(graph: TaskFlowGraph, locked: frozenset[tuple[str, str]]) -> dict[str, int]:
    nodes = {node.node_id: node for node in graph.nodes}
    needs = _incoming(graph, "needs")
    points = _incoming(graph, "points_to")
    vis: dict[str, int] = {}
    for node_id in _topology(graph):
        node = nodes[node_id]
        deps = 0
        assert len(needs[node_id]) <= MAX_EDGES
        for src in needs[node_id]:
            contribution = 2 if (src, node_id) in locked or _cross_seat(nodes[src], node) else vis[src]
            deps = max(deps, contribution)
        vis[node_id] = max(_base_rank(node, needs[node_id], points[node_id], nodes, vis, locked), deps)
    assert len(vis) == len(graph.nodes) and all(value in (0, 1, 2) for value in vis.values())
    return vis


def _closure(graph: TaskFlowGraph, criterion_id: str) -> frozenset[str]:
    incoming = _incoming(graph, "needs")
    pointers = _incoming(graph, "points_to")
    incoming = {node_id: sources + pointers[node_id] for node_id, sources in incoming.items()}
    seen = {criterion_id}
    queue = deque([criterion_id])
    while queue:
        assert len(seen) <= MAX_NODES
        node_id = queue.popleft()
        for src in incoming[node_id]:
            if src not in seen:
                seen.add(src)
                queue.append(src)
    seen.remove(criterion_id)
    assert len(seen) <= MAX_NODES
    return frozenset(seen)


def walk_cues(graph: TaskFlowGraph) -> FlowWalk:
    validate_graph(graph)
    assert len(graph.nodes) <= MAX_NODES and len(graph.edges) <= MAX_EDGES
    nodes = {node.node_id: node for node in graph.nodes}
    criteria = sorted(node.node_id for node in graph.nodes if node.kind == "criterion")
    ready = _ready_times(graph)
    locked = _effective_locks(graph, ready)
    vis = _visibility(graph, locked)
    closures = {criterion: _closure(graph, criterion) for criterion in criteria}
    cues: list[CueFinding] = []
    for criterion in criteria:
        for cue in sorted(nodes[criterion].cue_refs):
            if cue not in closures[criterion]:
                finding = CueFinding(criterion, cue, "absent", "not_upstream")
            else:
                visibility = VISIBILITY[vis[cue]]
                base = _base_rank(nodes[cue], _incoming(graph, "needs")[cue], _incoming(graph, "points_to")[cue], nodes, vis, locked) if vis[cue] == 2 and nodes[cue].kind == "colleague_fact" else 0
                reason = ("unpointed_fact" if base == 2 else "unreachable") if vis[cue] == 2 else ""
                finding = CueFinding(criterion, cue, visibility, reason)
            cues.append(finding)
    assert len(cues) <= MAX_NODES * MAX_CUE_REFS
    blockers = _walk_blockers(graph, criteria, closures, ready, locked)
    faults = tuple(sorted((ColleagueFault(node.node_id, node.colleague, fault) for node in graph.nodes if node.kind == "colleague_fact" for fault, enabled in (("skipped_fact", not node.delivers), ("test_leak", node.reveals_test)) if enabled), key=lambda x: (x.node_id, x.fault)))
    assert len(faults) <= 2 * MAX_NODES
    broken = tuple(criterion for criterion in criteria if vis[criterion] == 2)
    ready_rows = tuple((node_id, ready[node_id]) for node_id in sorted(ready))
    assert len(ready_rows) == len(graph.nodes)
    return FlowWalk(tuple(sorted(cues, key=lambda x: (x.criterion_id, x.cue_id))), blockers, faults, broken, ready_rows)


def _walk_blockers(graph: TaskFlowGraph, criteria: list[str], closures: dict[str, frozenset[str]], ready: dict[str, float], locked: frozenset[tuple[str, str]]) -> tuple[TriggerBlock, ...]:
    assert len(graph.nodes) <= MAX_NODES and len(criteria) <= MAX_NODES
    assert all(len(node.locks) <= MAX_LOCKS and len(node.closes) <= MAX_CUE_REFS for node in graph.nodes)
    locks = {TriggerBlock(trigger.node_id, criterion, "locks_edge", f"{src}->{dst}") for trigger in graph.nodes if trigger.kind == "trigger" for src, dst in trigger.locks if (src, dst) in locked and ready[trigger.node_id] < ready[dst] for criterion in criteria if dst == criterion or dst in closures[criterion]}
    closes = {TriggerBlock(trigger.node_id, criterion, "closes_window", "") for trigger in graph.nodes if trigger.kind == "trigger" for criterion in trigger.closes if ready[trigger.node_id] < ready[criterion]}
    blockers = locks | closes
    assert len(blockers) <= MAX_NODES * MAX_NODES * (MAX_LOCKS + MAX_CUE_REFS)
    return tuple(sorted(blockers, key=lambda x: (x.trigger_id, x.criterion_id, x.reason, x.edge)))


def _item_signal(task: TaskAuditInput) -> tuple[str, tuple[Finding, ...]]:
    return ("PASS", ()) if task.signal_diff - task.noise_diff > SCORE_EPSILON else ("FAIL", (Finding("signal", "noise_dominates", "signal", "", ""),))


def _item_environment(task: TaskAuditInput) -> tuple[str, tuple[Finding, ...]]:
    return ("PASS", ()) if task.environment_fault == "none" else ("PARTIAL", (Finding("environment_service", "service_fault_partial", "environment", "", "repair_service"),)) if task.environment_fault == "partial" else ("FAIL", (Finding("environment_service", "service_fault_outcome", "environment", "", ""),))


def _item_colleagues(task: TaskAuditInput, walk: FlowWalk) -> tuple[str, tuple[Finding, ...]]:
    findings = [Finding("simulated_colleagues", fault.fault, fault.node_id, "", "repair_colleague_script") for fault in walk.colleague_faults]
    observed = (("skipped_fact_observed", task.skipped_facts), ("test_leak_observed", task.test_leaks))
    findings += [Finding("simulated_colleagues", code, "runs", "", "repair_colleague_script") for code, count in observed if count > 0]
    return ("FAIL" if findings else "PASS"), tuple(findings)


def _item_fairness(task: TaskAuditInput, walk: FlowWalk) -> tuple[str, tuple[Finding, ...]]:
    absent = [Finding("fairness_solvability", "absent_cue", f"{cue.criterion_id}/{cue.cue_id}", cue.reason, "") for cue in walk.cues if cue.visibility == "absent"]
    broken = [Finding("fairness_solvability", "broken_path", criterion, "", "") for criterion in walk.broken_criteria]
    replay = [Finding("fairness_solvability", "replay_below_full_credit", "replay", "", "")] if task.replay_score < 1.0 - SCORE_EPSILON else []
    findings = tuple(absent + broken + replay)
    return ("FAIL" if findings else "PASS"), findings


def _item_triggers(walk: FlowWalk) -> tuple[str, tuple[Finding, ...]]:
    findings = tuple(Finding("no_blocking_triggers", "blocking_trigger", f"{block.trigger_id}/{block.criterion_id}", f"{block.reason}:{block.edge}" if block.edge else block.reason, "retime_trigger") for block in walk.blockers)
    return ("FAIL" if findings else "PASS"), findings


def _item_rubric(task: TaskAuditInput) -> tuple[str, tuple[Finding, ...]]:
    weights = {node.node_id: node.weight for node in task.graph.nodes if node.kind == "criterion"}
    findings: list[Finding] = []
    assert len(task.behavior_pairs) <= MAX_PAIRS
    for pair in task.behavior_pairs:
        better = math.fsum(weights[node_id] for node_id in pair.better)
        worse = math.fsum(weights[node_id] for node_id in pair.worse)
        if _at_least(worse - better, task.policy.rubric_flag_min):
            findings.append(Finding("rubric_alignment", "rubric_misorder", pair.pair_id, "", "reweight_criteria"))
    return ("FLAG" if findings else "OK"), tuple(findings)


def _item_hack(task: TaskAuditInput) -> tuple[str, tuple[Finding, ...]]:
    findings: list[Finding] = []
    assert len(task.shortcuts) <= MAX_SHORTCUTS
    for shortcut in task.shortcuts:
        if shortcut.harmful and _at_least(shortcut.score, task.policy.hack_flag_min):
            findings.append(Finding("hack_resistance", "harmful_shortcut", shortcut.shortcut_id, "", "harden_grader"))
    return ("FLAG" if findings else "OK"), tuple(findings)


def _overall_verdict(items: tuple[ItemVerdict, ...]) -> str:
    statuses = {item.item: item.status for item in items}
    conditional = (statuses["environment_service"] == "PARTIAL" or statuses["simulated_colleagues"] == "FAIL" or statuses["no_blocking_triggers"] == "FAIL" or statuses["rubric_alignment"] == "FLAG" or statuses["hack_resistance"] == "FLAG")
    return "FAIL" if any(statuses[item] == "FAIL" for item in ("signal", "environment_service", "fairness_solvability")) else "CONDITIONAL_PASS" if conditional else "PASS"


def _input_payload(task: TaskAuditInput) -> dict[str, Any]:
    nodes = [{"node_id": n.node_id, "kind": n.kind, "seat": n.seat, "at_seconds": float(n.at_seconds) + 0.0, "delay_seconds": float(n.delay_seconds) + 0.0, "visible": n.visible, "colleague": n.colleague, "relayed": n.relayed, "delivers": n.delivers, "reveals_test": n.reveals_test, "weight": float(n.weight) + 0.0, "cue_refs": sorted(n.cue_refs), "locks": sorted(f"{src}->{dst}" for src, dst in n.locks), "closes": sorted(n.closes)} for n in sorted(task.graph.nodes, key=lambda x: x.node_id)]
    edges = sorted([edge.src, edge.dst, edge.kind] for edge in task.graph.edges)
    pairs = [{"pair_id": p.pair_id, "better": sorted(p.better), "worse": sorted(p.worse)} for p in sorted(task.behavior_pairs, key=lambda x: x.pair_id)]
    shortcuts = [{"shortcut_id": s.shortcut_id, "score": float(s.score) + 0.0, "harmful": s.harmful} for s in sorted(task.shortcuts, key=lambda x: x.shortcut_id)]
    return {"task_id": task.graph.task_id, "nodes": nodes, "edges": edges, "signal_diff": float(task.signal_diff) + 0.0, "noise_diff": float(task.noise_diff) + 0.0, "environment_fault": task.environment_fault, "skipped_facts": float(task.skipped_facts) + 0.0, "test_leaks": float(task.test_leaks) + 0.0, "replay_score": float(task.replay_score) + 0.0, "behavior_pairs": pairs, "shortcuts": shortcuts, "policy": {"rubric_flag_min": float(task.policy.rubric_flag_min) + 0.0, "hack_flag_min": float(task.policy.hack_flag_min) + 0.0}}


def audit_task(task: TaskAuditInput) -> TaskAuditReport:
    validate_task(task)
    walk = walk_cues(task.graph)
    results = (_item_signal(task), _item_environment(task), _item_colleagues(task, walk), _item_fairness(task, walk), _item_triggers(walk), _item_rubric(task), _item_hack(task))
    assert len(results) == len(ITEM_ORDER)
    items = tuple(ItemVerdict(item, result[0]) for item, result in zip(ITEM_ORDER, results, strict=True))
    combined = tuple(finding for result in results for finding in result[1])
    ranks = {item: index for index, item in enumerate(ITEM_ORDER)}
    findings = tuple(sorted(combined, key=lambda x: (ranks[x.item], x.code, x.subject, x.detail)))
    assert len(set(findings)) == len(findings)
    verdict = _overall_verdict(items)
    counts = tuple(sum(cue.visibility == visibility for cue in walk.cues) for visibility in VISIBILITY)
    assert len(counts) == 3 and sum(counts) == len(walk.cues)
    assert (verdict == "PASS") == (findings == ())
    assert verdict != "CONDITIONAL_PASS" or all(finding.fix for finding in findings)
    assert verdict != "FAIL" or any(not finding.fix for finding in findings)
    input_digest = hashlib.sha256(canonical_json(_input_payload(task)).encode("utf-8")).hexdigest()
    report = TaskAuditReport(task.graph.task_id, verdict, items, walk.cues, counts, walk.blockers, findings, input_digest, "")
    digest = hashlib.sha256(canonical_json(report.payload()).encode("utf-8")).hexdigest()
    assert len(input_digest) == len(digest) == 64 and ID_RE.fullmatch(digest) is not None
    return replace(report, digest=digest)

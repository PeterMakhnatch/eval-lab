from __future__ import annotations

import hashlib
import math
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import FrozenInstanceError, fields, is_dataclass, replace
from fractions import Fraction
from random import Random
from typing import Any

from worldwatch import golden_flow as gf
from worldwatch._sim_cases import SimRun
from worldwatch.model import canonical_json

_STEP = "s17/golden-flow"
_RANDOM_GRAPHS = 8


def _graph(nodes: Any, edges: Any) -> gf.TaskFlowGraph:
    return gf.TaskFlowGraph("task", nodes, edges)


def _base() -> gf.TaskAuditInput:
    nodes = (
        gf.FlowNode("p", "prompt"), gf.FlowNode("r", "record"), gf.FlowNode("m", "timed_message", at_seconds=5.0), gf.FlowNode("f", "colleague_fact", colleague="alice", relayed=True),
        gf.FlowNode("a", "agent_action", delay_seconds=2.0), gf.FlowNode("tr", "trigger", at_seconds=20.0, locks=(("r", "a"),), closes=("c",)), gf.FlowNode("c", "criterion", weight=1.0, cue_refs=("r", "m", "f")),
    )
    edges = (gf.FlowEdge("p", "r"), gf.FlowEdge("r", "a"), gf.FlowEdge("m", "a"), gf.FlowEdge("p", "f", "points_to"), gf.FlowEdge("f", "a"), gf.FlowEdge("a", "c"))
    return gf.TaskAuditInput(_graph(nodes, edges), 0.8, 0.1)


def _weighted(margin: float, better: float = 0.3) -> gf.TaskAuditInput:
    task = _base()
    graph = task.graph
    worse = better + margin
    nodes = tuple(replace(node, weight=better, cue_refs=("r",)) if node.node_id == "c" else node for node in graph.nodes) + (
        gf.FlowNode("d", "criterion", weight=worse, cue_refs=("m",)), gf.FlowNode("e", "criterion", weight=1.0 - better - worse, cue_refs=("f",)),
    )
    edges = graph.edges + (gf.FlowEdge("a", "d"), gf.FlowEdge("a", "e"))
    return replace(task, graph=_graph(nodes, edges), behavior_pairs=(gf.BehaviorPair("pair", ("c",), ("d",)),))


def _report_checks(run: SimRun, name: str, report: gf.TaskAuditReport) -> None:
    step = f"{_STEP}/{name}"
    expected = tuple(gf.ITEM_ORDER)
    run.require(step, "report-item-order", tuple(item.item for item in report.items) == expected)
    run.require(step, "report-pass-empty", (report.verdict == "PASS") == (not report.findings))
    conditional = report.verdict != "CONDITIONAL_PASS" or all(row.fix for row in report.findings)
    run.require(step, "report-conditional-fixes", conditional)
    failed = report.verdict != "FAIL" or any(not row.fix for row in report.findings)
    run.require(step, "report-fail-unfixed", failed)
    keys = [(expected.index(row.item), row.code, row.subject, row.detail) for row in report.findings]
    run.require(step, "report-findings-sorted-unique", keys == sorted(set(keys)))
    counts = tuple(sum(cue.visibility == kind for cue in report.cues) for kind in gf.VISIBILITY)
    run.require(step, "report-cue-counts", report.cue_counts == counts)
    digest = hashlib.sha256(canonical_json(report.payload()).encode("utf-8")).hexdigest()
    run.require(step, "report-digest", report.digest == digest)


def _case(run: SimRun, name: str, task: gf.TaskAuditInput, verdict: str, item: str = "", status: str = "") -> None:
    step = f"{_STEP}/{name}"
    try:
        report = gf.audit_task(task)
    except Exception as exc:
        run.require(step, f"{name}-verdict", False, f"{type(exc).__name__}: {exc}")
        return
    run.require(step, f"{name}-verdict", report.verdict == verdict, report.verdict)
    if item:
        actual = dict((row.item, row.status) for row in report.items)[item]
        run.require(step, f"{name}-{item}", actual == status, actual)
    _report_checks(run, name, report)


def _node(task: gf.TaskAuditInput, node_id: str, **changes: Any) -> gf.TaskAuditInput:
    nodes = tuple(replace(node, **changes) if node.node_id == node_id else node for node in task.graph.nodes)
    return replace(task, graph=_graph(nodes, task.graph.edges))


def _directed(run: SimRun, compact: bool = False) -> dict[str, Any]:
    run.scenarios += 1
    base = _base()
    _case(run, "clean", base, "PASS")
    variants = (
        ("signal-fail", replace(base, signal_diff=0.1, noise_diff=0.8), "FAIL", "signal", "FAIL"), ("signal-tie", replace(base, signal_diff=0.1, noise_diff=0.1), "FAIL", "signal", "FAIL"), ("partial", replace(base, environment_fault="partial"), "CONDITIONAL_PASS", "environment_service", "PARTIAL"),
        ("outcome", replace(base, environment_fault="outcome"), "FAIL", "environment_service", "FAIL"), ("skipped", replace(base, skipped_facts=1), "CONDITIONAL_PASS", "simulated_colleagues", "FAIL"), ("leaks", replace(base, test_leaks=1), "CONDITIONAL_PASS", "simulated_colleagues", "FAIL"),
        ("graph-skip", _node(base, "f", delivers=False), "CONDITIONAL_PASS", "simulated_colleagues", "FAIL"), ("graph-leak", _node(base, "f", reveals_test=True), "CONDITIONAL_PASS", "simulated_colleagues", "FAIL"), ("replay", replace(base, replay_score=0.999), "FAIL", "fairness_solvability", "FAIL"),
    )
    for name, task, verdict, item, status in variants:
        _case(run, name, task, verdict, item, status)
        if not compact:
            _case(run, f"{name}-repaired", base, "PASS")
    graph = base.graph
    unpointed = _node(base, "f", relayed=False)
    unpointed = replace(unpointed, graph=_graph(unpointed.graph.nodes, tuple(edge for edge in graph.edges if edge.kind != "points_to")))
    hidden = replace(base, graph=_graph(graph.nodes + (gf.FlowNode("h", "record", visible=False),), graph.edges + (gf.FlowEdge("h", "a"),)))
    hidden = _node(hidden, "c", cue_refs=("r", "m", "f", "h"))
    isolated = replace(base, graph=_graph(graph.nodes + (gf.FlowNode("z", "record"),), graph.edges))
    isolated = _node(isolated, "c", cue_refs=("r", "m", "f", "z"))
    private = _node(_node(base, "p", seat="s1"), "r", seat="s2")
    for name, task, reason in (("unpointed", unpointed, "unpointed_fact"), ("hidden", hidden, "unreachable"), ("not-upstream", isolated, "not_upstream"), ("cross-seat", private, "unreachable")):
        _case(run, name, task, "FAIL", "fairness_solvability", "FAIL")
        cues = gf.walk_cues(task.graph).cues
        run.require(f"{_STEP}/{name}", "absent-reason", any(cue.visibility == "absent" and cue.reason == reason for cue in cues))
        if not compact:
            _case(run, f"{name}-repaired", base, "PASS")
    pointed = _node(base, "f", relayed=False)
    return _directed_boundaries(run, base, pointed, unpointed)


def _directed_boundaries(run: SimRun, base: gf.TaskAuditInput, pointed: gf.TaskAuditInput, unpointed: gf.TaskAuditInput) -> dict[str, Any]:
    for name, task, visibility in (("relayed", base, "plain_view"), ("pointed", pointed, "partly_visible"), ("unpointed-vis", unpointed, "absent")):
        cue = next(cue for cue in gf.walk_cues(task.graph).cues if cue.cue_id == "f")
        run.require(f"{_STEP}/{name}", "colleague-visibility", cue.visibility == visibility, cue.visibility)
    for kind in ("closes", "locks"):
        for offset, blocked in ((0, False), (-1, True)):
            task = _node(base, "tr", at_seconds=7.0 + offset, locks=() if kind == "closes" else (("r", "a"),), closes=("c",) if kind == "closes" else ())
            reasons = {block.reason for block in gf.walk_cues(task.graph).blockers}
            expected = {"closes_window"} if kind == "closes" else {"locks_edge"}
            run.require(f"{_STEP}/tie-{kind}-{offset}", "trigger-boundary", (bool(reasons) == blocked) and (not reasons or reasons == expected), str(reasons))
    _case(run, "closes-early", _node(base, "tr", at_seconds=6.0, locks=()), "CONDITIONAL_PASS", "no_blocking_triggers", "FAIL")
    locked = _node(base, "tr", at_seconds=6.0, closes=())
    _case(run, "locks-early", locked, "FAIL", "no_blocking_triggers", "FAIL")
    run.require(f"{_STEP}/locks-early", "fairness_solvability", dict((x.item, x.status) for x in gf.audit_task(locked).items)["fairness_solvability"] == "FAIL")
    for name, margin, better, flagged in (("rubric-exact", 0.1, 0.3, True), ("rubric-float", 0.1, 0.25, True), ("rubric-below", 0.099, 0.3, False), ("rubric-above", 0.101, 0.3, True)):
        task = _weighted(margin, better)
        expected = "FLAG" if flagged else "OK"
        _case(run, name, task, "CONDITIONAL_PASS" if flagged else "PASS", "rubric_alignment", expected)
    for name, score, harmful, flagged in (("hack-exact", 0.9, True, True), ("hack-below", 0.899, True, False), ("hack-benign", 1.0, False, False)):
        task = replace(base, shortcuts=(gf.ShortcutResult("cut", score, harmful),))
        _case(run, name, task, "CONDITIONAL_PASS" if flagged else "PASS", "hack_resistance", "FLAG" if flagged else "OK")
    custom = replace(_weighted(0.15), policy=gf.AuditPolicy(rubric_flag_min=0.2, hack_flag_min=0.95), shortcuts=(gf.ShortcutResult("cut", 0.92, True),))
    _case(run, "custom-policy", custom, "PASS", "rubric_alignment", "OK")
    run.require(f"{_STEP}/custom-policy", "hack_resistance", dict((x.item, x.status) for x in gf.audit_task(custom).items)["hack_resistance"] == "OK")
    return {"cases": 46, "digest": gf.audit_task(base).digest}


def _weights(rng: Random, profile: int) -> tuple[float, float, float]:
    special = ((300, 400, 300), (300, 399, 301), (300, 401, 299))
    if profile < 3:
        raw = special[profile]
    else:
        first, second = rng.randint(100, 500), rng.randint(100, 400)
        raw = (first, second, 1000 - first - second)
    assert sum(raw) == 1000 and min(raw) > 0
    return (raw[0] / 1000, raw[1] / 1000, raw[2] / 1000)


def _random_task(rng: Random, index: int) -> gf.TaskAuditInput:
    profile, clean = index % 6, index % 3 != 2
    count = rng.randint(12, 32)
    seats = tuple(f"s{seat}" for seat in range(rng.randint(2, 4)))
    kinds = ["prompt", "record", "timed_message", "colleague_fact", "agent_action", "trigger", "criterion", "criterion", "criterion"]
    kinds += [rng.choice(gf.NODE_KINDS[:-1]) for _ in range(count - len(kinds))]
    nodes: list[gf.FlowNode] = []
    for pos, kind in enumerate(kinds):
        node_id, seat = f"n{pos:02d}", "" if kind in ("criterion", "trigger") else rng.choice(("", *seats))
        nodes.append(gf.FlowNode(node_id, kind, seat=seat, colleague="alice" if kind == "colleague_fact" else ""))
    edges = [gf.FlowEdge("n00", "n03", "points_to"), gf.FlowEdge("n01", "n04"), gf.FlowEdge("n03", "n04"), gf.FlowEdge("n04", "n06")]
    used = {(edge.src, edge.dst) for edge in edges}
    for dst in range(1, len(nodes)):
        for src in range(dst):
            if rng.random() < 0.09:
                source, target = nodes[src].kind, nodes[dst].kind
                if source not in ("criterion", "trigger") and target not in ("prompt", "trigger") and (nodes[src].node_id, nodes[dst].node_id) not in used:
                    edges.append(gf.FlowEdge(nodes[src].node_id, nodes[dst].node_id))
    weights, criteria = _weights(rng, profile), [pos for pos, node in enumerate(nodes) if node.kind == "criterion"]
    for pos in criteria:
        cues = [node.node_id for node in nodes[:pos] if node.kind in gf.CUE_KINDS]
        refs = tuple(rng.sample(cues, min(len(cues), rng.randint(1, 3))))
        nodes[pos] = replace(nodes[pos], weight=weights[criteria.index(pos)], cue_refs=refs)
    for pos, node in enumerate(nodes):
        if node.kind == "trigger":
            lock = tuple((edge.src, edge.dst) for edge in rng.sample(edges, min(len(edges), 1)))
            closes = (nodes[rng.choice(criteria)].node_id,) if rng.random() < 0.5 else ()
            nodes[pos] = replace(node, locks=lock, closes=closes, at_seconds=float(rng.randint(0, 12)))
    task = gf.TaskAuditInput(_graph(tuple(nodes), tuple(edges)), 0.8, 0.1, behavior_pairs=(gf.BehaviorPair("pair", ("n06",), ("n07",)),))
    return _shape_random(task, rng, profile, clean)


def _shape_random(task: gf.TaskAuditInput, rng: Random, profile: int, clean: bool) -> gf.TaskAuditInput:
    nodes = list(task.graph.nodes)
    for pos, node in enumerate(nodes):
        changes: dict[str, Any] = {}
        if node.kind in ("record", "timed_message"):
            changes["visible"] = clean or rng.random() < 0.7
        if node.kind == "timed_message":
            changes["at_seconds"] = float(rng.randint(0, 8))
        if node.kind in ("colleague_fact", "agent_action", "trigger"):
            changes["delay_seconds"] = float(rng.randint(0, 3))
        if node.kind == "colleague_fact":
            changes.update(relayed=clean or rng.random() < 0.5, delivers=clean or rng.random() < 0.85, reveals_test=not clean and rng.random() < 0.1)
        if clean:
            changes["seat"] = ""
        nodes[pos] = replace(node, **changes)
    task = replace(task, graph=_graph(tuple(nodes), task.graph.edges))
    if profile == 2:
        edges = tuple(edge for edge in task.graph.edges if not (edge.kind == "needs" and edge.dst in ("n01", "n03")))
        task = replace(task, graph=_graph(task.graph.nodes, edges))
        task = _node(_node(task, "n00", seat=""), "n03", seat="", relayed=False, delay_seconds=0.0)
        task = _node(_node(task, "n01", visible=False), "n04", delay_seconds=2.0)
        task = _node(_node(task, "n06", cue_refs=("n01", "n03")), "n05", at_seconds=0.0, delay_seconds=0.0, locks=(("n01", "n04"),), closes=("n06",))
        for node in task.graph.nodes:
            if node.kind == "trigger" and node.node_id != "n05":
                task = _node(task, node.node_id, at_seconds=100.0, locks=(), closes=("n06",))
    if profile == 5:
        task = _node(task, "n04", delay_seconds=2.0)
        task = _node(task, "n05", at_seconds=_oracle_ready(task.graph)["n04"], delay_seconds=0.0, locks=(("n01", "n04"),), closes=())
    if clean:
        edges = list(task.graph.edges)
        used = {(edge.src, edge.dst) for edge in edges}
        for node in task.graph.nodes:
            for cue in node.cue_refs:
                if (cue, node.node_id) not in used:
                    edges.append(gf.FlowEdge(cue, node.node_id))
                    used.add((cue, node.node_id))
        task = replace(task, graph=_graph(task.graph.nodes, tuple(edges)))
        task = _node(task, "n05", at_seconds=100.0, locks=(), closes=("n06",))
        for node in task.graph.nodes:
            if node.kind == "trigger" and node.node_id != "n05":
                task = _node(task, node.node_id, at_seconds=100.0, locks=(), closes=(task.graph.nodes[6].node_id,))
        if profile == 1:
            task = _node(task, "n05", at_seconds=_oracle_ready(task.graph)["n06"], delay_seconds=0.0, locks=(), closes=("n06",))
    fault = "outcome" if not clean else ("partial" if profile % 3 == 1 else "none")
    score = (900 if profile == 0 else rng.randint(0, 1000)) / 1000
    shortcuts = (gf.ShortcutResult("cut", score, profile != 0),)
    policy = gf.AuditPolicy(0.2, 0.95) if profile >= 3 else gf.AuditPolicy()
    return replace(task, environment_fault=fault, skipped_facts=0 if clean else rng.randint(0, 2), test_leaks=0 if clean else rng.randint(0, 1), replay_score=1.0 if clean else rng.choice((1.0, 0.99)), behavior_pairs=() if profile == 0 else task.behavior_pairs, shortcuts=shortcuts, policy=policy)


def _oracle_ready(graph: gf.TaskFlowGraph) -> dict[str, float]:
    nodes = {node.node_id: node for node in graph.nodes}
    ready = {node.node_id: float(node.at_seconds) for node in graph.nodes}
    for _ in range(len(nodes)):
        nxt = {}
        for node_id, node in nodes.items():
            incoming = [ready[edge.src] for edge in graph.edges if edge.kind == "needs" and edge.dst == node_id]
            nxt[node_id] = max([float(node.at_seconds), *incoming]) + float(node.delay_seconds)
        ready = nxt
    return ready


def _oracle_visibility(graph: gf.TaskFlowGraph, ready: dict[str, float]) -> tuple[dict[str, int], dict[str, int]]:
    nodes = {node.node_id: node for node in graph.nodes}
    locked = frozenset((edge.src, edge.dst) for node in graph.nodes if node.kind == "trigger" for edge in graph.edges if (edge.src, edge.dst) in node.locks and ready[node.node_id] < ready[edge.dst])
    vis, bases = {node_id: 0 for node_id in nodes}, {}
    for _ in range(len(nodes)):
        nxt = {}
        for node_id, node in nodes.items():
            incoming = [edge for edge in graph.edges if edge.kind == "needs" and edge.dst == node_id]
            deps = max((2 if (edge.src, node_id) in locked or _cross(nodes[edge.src], node) else vis[edge.src] for edge in incoming), default=0)
            base = _oracle_base(node, graph, nodes, vis, locked, bool(incoming))
            bases[node_id], nxt[node_id] = base, max(base, deps)
        vis = nxt
    return vis, bases


def _cross(source: gf.FlowNode, target: gf.FlowNode) -> bool:
    return bool(source.seat and target.seat and source.seat != target.seat and source.kind != "agent_action")


def _oracle_base(node: gf.FlowNode, graph: gf.TaskFlowGraph, nodes: dict[str, gf.FlowNode], vis: dict[str, int], locked: frozenset[tuple[str, str]], has_needs: bool) -> int:
    if node.kind in ("prompt", "trigger"):
        return 0
    if node.kind in ("record", "timed_message"):
        return 0 if node.visible or has_needs else 2
    if node.kind in ("agent_action", "criterion"):
        return 0 if has_needs else 2
    if node.relayed:
        return 0
    pointers = [edge for edge in graph.edges if edge.kind == "points_to" and edge.dst == node.node_id]
    usable = any((edge.src, node.node_id) not in locked and not _cross(nodes[edge.src], node) and vis[edge.src] != 2 for edge in pointers)
    return 1 if usable else 2


def _oracle_closure(graph: gf.TaskFlowGraph, criterion: str) -> frozenset[str]:
    reached = {criterion}
    for _ in range(len(graph.nodes)):
        reached |= {edge.src for edge in graph.edges if edge.dst in reached}
    reached.discard(criterion)
    return frozenset(reached)


def _oracle_walk(graph: gf.TaskFlowGraph) -> dict[str, Any]:
    nodes = {node.node_id: node for node in graph.nodes}
    ready = _oracle_ready(graph)
    vis, bases = _oracle_visibility(graph, ready)
    closures = {node.node_id: _oracle_closure(graph, node.node_id) for node in graph.nodes if node.kind == "criterion"}
    cues = []
    for node in graph.nodes:
        for cue_id in node.cue_refs:
            visibility, reason = gf.VISIBILITY[vis[cue_id]], ""
            if cue_id not in closures[node.node_id]:
                visibility, reason = "absent", "not_upstream"
            elif vis[cue_id] == 2:
                reason = "unpointed_fact" if nodes[cue_id].kind == "colleague_fact" and bases[cue_id] == 2 else "unreachable"
            cues.append(gf.CueFinding(node.node_id, cue_id, visibility, reason))
    blockers = []
    for trigger in graph.nodes:
        if trigger.kind != "trigger":
            continue
        for src, dst in trigger.locks:
            if ready[trigger.node_id] < ready[dst]:
                for criterion, closure in closures.items():
                    if dst == criterion or dst in closure:
                        blockers.append(gf.TriggerBlock(trigger.node_id, criterion, "locks_edge", f"{src}->{dst}"))
        for criterion in trigger.closes:
            if ready[trigger.node_id] < ready[criterion]:
                blockers.append(gf.TriggerBlock(trigger.node_id, criterion, "closes_window", ""))
    faults = [gf.ColleagueFault(node.node_id, node.colleague, fault) for node in graph.nodes if node.kind == "colleague_fact" for fault, yes in (("skipped_fact", not node.delivers), ("test_leak", node.reveals_test)) if yes]
    return {"ready": tuple(sorted(ready.items())), "cues": tuple(sorted(cues, key=lambda x: (x.criterion_id, x.cue_id))), "blockers": tuple(sorted(set(blockers), key=lambda x: (x.trigger_id, x.criterion_id, x.reason, x.edge))), "faults": tuple(sorted(faults, key=lambda x: (x.node_id, x.fault))), "broken": tuple(sorted(node_id for node_id, rank in vis.items() if nodes[node_id].kind == "criterion" and rank == 2))}


def _fraction_score(ids: tuple[str, ...], weights: dict[str, Fraction]) -> Fraction:
    return sum((weights[node_id] for node_id in ids), Fraction(0))


def _oracle_items(task: gf.TaskAuditInput, walk: dict[str, Any]) -> tuple[dict[str, str], set[tuple[str, str, str, str]], str]:
    weights = {node.node_id: Fraction(str(node.weight)) for node in task.graph.nodes if node.kind == "criterion"}
    findings: set[tuple[str, str, str, str]] = set()
    items = {"signal": "PASS" if task.signal_diff - task.noise_diff > 1e-9 else "FAIL", "environment_service": {"none": "PASS", "partial": "PARTIAL", "outcome": "FAIL"}[task.environment_fault]}
    if items["signal"] == "FAIL":
        findings.add(("signal", "noise_dominates", "signal", ""))
    if task.environment_fault != "none":
        suffix = "partial" if task.environment_fault == "partial" else "outcome"
        findings.add(("environment_service", f"service_fault_{suffix}", "environment", "repair_service" if suffix == "partial" else ""))
    faults = list(walk["faults"])
    items["simulated_colleagues"] = "FAIL" if faults or task.skipped_facts or task.test_leaks else "PASS"
    findings |= {("simulated_colleagues", row.fault, row.node_id, "repair_colleague_script") for row in faults}
    for count, code in ((task.skipped_facts, "skipped_fact_observed"), (task.test_leaks, "test_leak_observed")):
        if count:
            findings.add(("simulated_colleagues", code, "runs", "repair_colleague_script"))
    absent = [cue for cue in walk["cues"] if cue.visibility == "absent"]
    items["fairness_solvability"] = "FAIL" if absent or walk["broken"] or task.replay_score < 1.0 - 1e-9 else "PASS"
    findings |= {("fairness_solvability", "absent_cue", f"{cue.criterion_id}/{cue.cue_id}", "") for cue in absent}
    findings |= {("fairness_solvability", "broken_path", node_id, "") for node_id in walk["broken"]}
    if task.replay_score < 1.0 - 1e-9:
        findings.add(("fairness_solvability", "replay_below_full_credit", "replay", ""))
    items["no_blocking_triggers"] = "FAIL" if walk["blockers"] else "PASS"
    findings |= {("no_blocking_triggers", "blocking_trigger", f"{row.trigger_id}/{row.criterion_id}", "retime_trigger") for row in walk["blockers"]}
    flagged = [pair for pair in task.behavior_pairs if _fraction_score(pair.worse, weights) - _fraction_score(pair.better, weights) >= Fraction(str(task.policy.rubric_flag_min)) - Fraction(1, 1_000_000_000)]
    items["rubric_alignment"] = "FLAG" if flagged else "OK"
    findings |= {("rubric_alignment", "rubric_misorder", pair.pair_id, "reweight_criteria") for pair in flagged}
    cuts = [cut for cut in task.shortcuts if cut.harmful and Fraction(str(cut.score)) >= Fraction(str(task.policy.hack_flag_min)) - Fraction(1, 1_000_000_000)]
    items["hack_resistance"] = "FLAG" if cuts else "OK"
    findings |= {("hack_resistance", "harmful_shortcut", cut.shortcut_id, "harden_grader") for cut in cuts}
    fail = any(items[name] == "FAIL" for name in ("signal", "environment_service", "fairness_solvability"))
    conditional = items["environment_service"] == "PARTIAL" or any(items[name] in ("FAIL", "FLAG") for name in ("simulated_colleagues", "no_blocking_triggers", "rubric_alignment", "hack_resistance"))
    return items, findings, "FAIL" if fail else ("CONDITIONAL_PASS" if conditional else "PASS")


def _random(run: SimRun, rng: Random, rounds: int = _RANDOM_GRAPHS) -> dict[str, Any]:
    run.scenarios += 1
    verdicts, visibilities, reasons, digests = set(), set(), set(), []
    for index in range(rounds):
        task = _random_task(rng, index)
        expected = _oracle_walk(task.graph)
        actual = gf.walk_cues(task.graph)
        step = f"{_STEP}/random-{index}"
        for field in ("ready", "cues", "blockers"):
            run.require(step, f"random-{index}-{field}", getattr(actual, field) == expected[field])
        run.require(step, f"random-{index}-colleague_faults", actual.colleague_faults == expected["faults"])
        run.require(step, f"random-{index}-broken_criteria", actual.broken_criteria == expected["broken"])
        report = gf.audit_task(task)
        items, findings, verdict = _oracle_items(task, expected)
        run.require(step, f"random-{index}-verdict", report.verdict == verdict, f"{report.verdict} != {verdict}")
        for item, status in items.items():
            run.require(step, f"random-{index}-item-{item}", dict((row.item, row.status) for row in report.items)[item] == status)
        observed = {(row.item, row.code, row.subject, row.fix) for row in report.findings}
        run.require(step, f"random-{index}-findings", observed == findings, str(observed ^ findings))
        _report_checks(run, f"random-{index}", report)
        verdicts.add(report.verdict)
        visibilities.update(cue.visibility for cue in report.cues)
        reasons.update(block.reason for block in report.blockers)
        digests.append(report.digest)
    if rounds == _RANDOM_GRAPHS:
        run.require(_STEP, "random-verdict-coverage", verdicts == {"PASS", "CONDITIONAL_PASS", "FAIL"}, str(verdicts))
        run.require(_STEP, "random-visibility-coverage", visibilities == set(gf.VISIBILITY), str(visibilities))
        run.require(_STEP, "random-blocker-coverage", reasons == {"locks_edge", "closes_window"}, str(reasons))
    return {"graphs": rounds, "verdicts": sorted(verdicts), "digests": digests}


def _shuffle(rng: Random, values: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(rng.sample(values, len(values)))


def _permutation(run: SimRun, rng: Random) -> dict[str, Any]:
    run.scenarios += 1
    task = replace(_weighted(0.1), shortcuts=(gf.ShortcutResult("cut", 0.9, True),))
    graph = task.graph
    nodes = tuple(replace(node, cue_refs=_shuffle(rng, node.cue_refs), locks=_shuffle(rng, node.locks), closes=_shuffle(rng, node.closes)) for node in _shuffle(rng, graph.nodes))
    pairs = tuple(replace(pair, better=_shuffle(rng, pair.better), worse=_shuffle(rng, pair.worse)) for pair in _shuffle(rng, task.behavior_pairs))
    moved = replace(task, graph=_graph(nodes, _shuffle(rng, graph.edges)), behavior_pairs=pairs, shortcuts=_shuffle(rng, task.shortcuts))
    one, two = gf.audit_task(task), gf.audit_task(moved)
    run.require(_STEP, "permutation-report", one == two)
    run.require(_STEP, "permutation-digest", one.digest == two.digest and one.input_digest == two.input_digest)
    run.require(_STEP, "repeat-determinism", one == gf.audit_task(task))
    integer = replace(task, signal_diff=1, noise_diff=0)
    floating = replace(task, signal_diff=1.0, noise_diff=0.0)
    run.require(_STEP, "number-spelling-digest", gf.audit_task(integer).input_digest == gf.audit_task(floating).input_digest)
    changed_weight = _node(task, "c", weight=0.3001)
    changed_weight = _node(changed_weight, "e", weight=0.2999)
    changed_edge = replace(task, graph=_graph(graph.nodes, tuple(replace(edge, kind="needs") if (edge.src, edge.dst) == ("p", "f") else edge for edge in graph.edges)))
    changed_score = replace(task, shortcuts=(gf.ShortcutResult("cut", 0.899, True),))
    changed_policy = replace(task, policy=gf.AuditPolicy(0.2, 0.9))
    for name, changed in (("weight", changed_weight), ("edge", changed_edge), ("shortcut", changed_score), ("threshold", changed_policy)):
        run.require(_STEP, f"semantic-{name}-digest", gf.audit_task(changed).input_digest != one.input_digest)
    return {"digest": one.digest}


def _plain_tree(value: Any, caller: set[int]) -> bool:
    pending, count = [value], 0
    while pending:
        count += 1
        assert count <= 2048
        current = pending.pop()
        if id(current) in caller or isinstance(current, (list, dict, set, bytearray)):
            return False
        if is_dataclass(current):
            pending.extend(getattr(current, field.name) for field in fields(current))
        elif isinstance(current, tuple):
            pending.extend(current)
        elif not isinstance(current, (str, int, float, bool)):
            return False
    return True


def _immutability(run: SimRun) -> dict[str, Any]:
    run.scenarios += 1
    task, before, text = _base(), deepcopy(_base()), repr(_base())
    gf.validate_task(task)
    gf.walk_cues(task.graph)
    report = gf.audit_task(task)
    run.require(_STEP, "caller-input-immutable", task == before and repr(task) == text)
    hostile = replace(task, graph=_graph(task.graph.nodes + (gf.FlowNode("x", "record"),), task.graph.edges), behavior_pairs=[])
    snapshot = repr(hostile)
    with suppress(ValueError):
        gf.validate_task(hostile)
    run.require(_STEP, "rejected-input-immutable", repr(hostile) == snapshot)
    frozen = []
    for obj, attribute in ((report, "verdict"), (report.items[0], "status"), (report.cues[0], "reason")):
        try:
            setattr(obj, attribute, "bad")
            frozen.append(False)
        except FrozenInstanceError:
            frozen.append(True)
    run.require(_STEP, "report-frozen", all(frozen))
    run.require(_STEP, "report-plain-detached", _plain_tree(report, set()))
    return {"digest": report.digest}


def _edit(obj: Any, **changes: Any) -> Any:
    return replace(obj, **changes)


def _hostile_graphs() -> tuple[tuple[str, Any], ...]:
    task, graph = _base(), _base().graph
    n, e = graph.nodes, graph.edges
    return (
        ("cycle2", _edit(task, graph=_graph(n, e + (gf.FlowEdge("a", "r"),)))), ("long-cycle", _edit(task, graph=_graph(n, e + (gf.FlowEdge("a", "p", "points_to"), gf.FlowEdge("c", "a"))))), ("points-cycle", _edit(task, graph=_graph(n, e + (gf.FlowEdge("f", "p", "points_to"),)))), ("self-loop", _edit(task, graph=_graph(n, e + (gf.FlowEdge("r", "r"),)))), ("dangling-src", _edit(task, graph=_graph(n, e + (gf.FlowEdge("missing", "r"),)))), ("dangling-dst", _edit(task, graph=_graph(n, e + (gf.FlowEdge("r", "missing"),)))), ("dangling-cue", _edit(task, graph=_graph(tuple(_edit(x, cue_refs=("missing",)) if x.node_id == "c" else x for x in n), e))), ("duplicate-node", _edit(task, graph=_graph(n + (n[0],), e))), ("duplicate-edge", _edit(task, graph=_graph(n, e + (e[0],)))), ("empty-graph", _edit(task, graph=_graph((), ()))), ("no-criterion", _edit(task, graph=_graph(tuple(x for x in n if x.node_id != "c"), e))), ("dangling-lock", _edit(task, graph=_graph(tuple(_edit(x, locks=(("x", "y"),)) if x.node_id == "tr" else x for x in n), e))), ("dangling-closes", _edit(task, graph=_graph(tuple(_edit(x, closes=("missing",)) if x.node_id == "tr" else x for x in n), e))), ("trigger-empty", _edit(task, graph=_graph(tuple(_edit(x, locks=(), closes=()) if x.node_id == "tr" else x for x in n), e))), ("locks-non-trigger", _edit(task, graph=_graph(tuple(_edit(x, locks=(("r", "a"),)) if x.node_id == "r" else x for x in n), e))), ("needs-from-criterion", _edit(task, graph=_graph(n, e + (gf.FlowEdge("c", "r"),)))), ("needs-from-trigger", _edit(task, graph=_graph(n, e + (gf.FlowEdge("tr", "r"),)))), ("needs-to-prompt", _edit(task, graph=_graph(n, e + (gf.FlowEdge("r", "p"),)))), ("points-to-record", _edit(task, graph=_graph(n, e + (gf.FlowEdge("p", "r", "points_to"),)))), ("bad-edge-kind", _edit(task, graph=_graph(n, (gf.FlowEdge("p", "r", "bad"),) + e[1:]))), ("bad-node-kind", _edit(task, graph=_graph((_edit(n[0], kind="bad"),) + n[1:], e))), ("criterion-no-cues", _edit(task, graph=_graph(tuple(_edit(x, cue_refs=()) if x.node_id == "c" else x for x in n), e))), ("cue-action", _edit(task, graph=_graph(tuple(_edit(x, cue_refs=("a",)) if x.node_id == "c" else x for x in n), e))),
    )


def _hostile_nodes() -> tuple[tuple[str, Any], ...]:
    task, graph = _base(), _base().graph
    n, e = graph.nodes, graph.edges
    changes = (
        ("negative-weight", "c", {"weight": -0.1}), ("zero-weight", "c", {"weight": 0.0}), ("over-weight", "c", {"weight": 1.1}), ("nan-weight", "c", {"weight": math.nan}), ("posinf-weight", "c", {"weight": math.inf}), ("neginf-weight", "c", {"weight": -math.inf}), ("bool-weight", "c", {"weight": True}), ("str-weight", "c", {"weight": "1"}), ("total-low", "c", {"weight": 0.9}), ("total-high", "c", {"weight": 1.1}), ("weight-record", "r", {"weight": 0.1}), ("fact-no-colleague", "f", {"colleague": ""}), ("record-colleague", "r", {"colleague": "alice"}), ("record-relayed", "r", {"relayed": True}), ("hidden-prompt", "p", {"visible": False}), ("criterion-seat", "c", {"seat": "s1"}), ("bad-id", "r", {"node_id": "bad id"}), ("long-id", "r", {"node_id": "x" * 65}), ("record-at", "r", {"at_seconds": 1.0}), ("negative-seconds", "m", {"at_seconds": -1.0}), ("nonfinite-seconds", "m", {"at_seconds": math.inf}), ("cue-list", "c", {"cue_refs": ["r"]}), ("none-field", "c", {"cue_refs": None}), ("huge-weight", "c", {"weight": 10**400}), ("huge-seconds", "m", {"at_seconds": 10**400}),
    )
    rows = []
    for name, node_id, change in changes:
        rows.append((name, _edit(task, graph=_graph(tuple(_edit(x, **change) if x.node_id == node_id else x for x in n), e))))
    rows.extend((("list-nodes", _edit(task, graph=_edit(task.graph, nodes=list(n)))), ("none-graph", _edit(task, graph=None)), ("non-dataclass-node", _edit(task, graph=_graph((object(),) + n[1:], e))), ("too-many-nodes", _edit(task, graph=_graph(n + tuple(gf.FlowNode(f"x{i}", "record") for i in range(gf.MAX_NODES)), e)))))
    return tuple(rows)


def _hostile_tasks() -> tuple[tuple[str, Any], ...]:
    task = _base()
    pair = gf.BehaviorPair("pair", ("c",), ())
    cut = gf.ShortcutResult("cut", 0.5, True)
    rows = [("shortcut-over", _edit(task, shortcuts=(_edit(cut, score=1.1),))), ("shortcut-nan", _edit(task, shortcuts=(_edit(cut, score=math.nan),))), ("shortcut-negative", _edit(task, shortcuts=(_edit(cut, score=-0.1),))), ("shortcut-duplicate", _edit(task, shortcuts=(cut, cut))), ("pair-unknown", _edit(task, behavior_pairs=(_edit(pair, worse=("missing",)),))), ("pair-equal", _edit(task, behavior_pairs=(gf.BehaviorPair("pair", ("c",), ("c",)),))), ("pair-duplicate", _edit(task, behavior_pairs=(pair, pair))), ("shortcut-huge", _edit(task, shortcuts=(_edit(cut, score=10**400),)))]
    for name, value in (("zero", 0.0), ("negative", -0.1), ("over", 1.1), ("nan", math.nan), ("bool", True)):
        rows.append((f"threshold-{name}", _edit(task, policy=gf.AuditPolicy(value, 0.9))))
    rows.extend((("unknown-fault", _edit(task, environment_fault="bad")), ("negative-count", _edit(task, skipped_facts=-1)), ("bool-count", _edit(task, test_leaks=True)), ("large-count", _edit(task, skipped_facts=gf.MAX_FAULT_COUNT + 1)), ("signal-range", _edit(task, signal_diff=1.1)), ("noise-nan", _edit(task, noise_diff=math.nan)), ("policy-type", _edit(task, policy=None)), ("pairs-list", _edit(task, behavior_pairs=[])), ("signal-huge", _edit(task, signal_diff=10**400)), ("threshold-huge", _edit(task, policy=gf.AuditPolicy(10**400, 0.9)))))
    return tuple(rows)


_HOSTILES = (*_hostile_graphs(), *_hostile_nodes(), *_hostile_tasks())


def _hostiles(run: SimRun, limit: int = 0) -> dict[str, Any]:
    run.scenarios += 1
    run.require(_STEP, "hostile-table-size", len(_HOSTILES) >= 40, str(len(_HOSTILES)))
    for name, task in _HOSTILES[:limit or len(_HOSTILES)]:
        try:
            gf.validate_task(task)
        except Exception as exc:
            holds = type(exc) is gf.GoldenFlowError and isinstance(exc, ValueError)
            detail = f"{type(exc).__name__}: {exc}"
        else:
            holds, detail = False, "accepted"
        run.require(_STEP, f"hostile-{name}-rejected", holds, detail)
    return {"hostiles": len(_HOSTILES)}


def _map_results(transform: Any) -> Any:
    def factory(original: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            return transform(original(*args, **kwargs))
        return wrapped
    return factory


def _leak_order(original: Any) -> Any:
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        result["order_leak"] = [node.node_id for node in args[0].graph.nodes] if hasattr(args[0], "graph") else [node.node_id for node in args[0].nodes]
        return result
    return wrapped


def _signal_ge(original: Any) -> Any:
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        task = next(arg for arg in args if isinstance(arg, gf.TaskAuditInput))
        if task.signal_diff == task.noise_diff:
            return "PASS", ()
        return original(*args, **kwargs)
    return wrapped


_MUTANTS = (
    ("strict-at-least", "_at_least", lambda original: (lambda *args, **kwargs: args[0] > args[1]), "rubric-float-rubric_alignment"), ("drop-delays", "_ready_times", _map_results(lambda result: {key: 0.0 for key in result}), "random-0-ready"), ("no-locks", "_effective_locks", _map_results(lambda result: type(result)()), "locks-early-no_blocking_triggers"), ("all-visible", "_visibility", _map_results(lambda result: {key: 0 for key in result}), "unpointed-fairness_solvability"), ("empty-closure", "_closure", _map_results(lambda result: type(result)()), "clean-verdict"), ("clean-colleagues", "_item_colleagues", _map_results(lambda result: ("PASS", ())), "skipped-simulated_colleagues"), ("clean-triggers", "_item_triggers", _map_results(lambda result: ("PASS", ())), "closes-early-no_blocking_triggers"), ("clean-hack", "_item_hack", _map_results(lambda result: ("OK", ())), "hack-exact-hack_resistance"), ("never-conditional", "_overall_verdict", _map_results(lambda result: "PASS" if result == "CONDITIONAL_PASS" else result), "partial-verdict"), ("leak-order", "_input_payload", _leak_order, "permutation-digest"), ("signal-ge", "_item_signal", _signal_ge, "signal-tie-signal"), ("validate-noop", "validate_task", lambda original: (lambda *args, **kwargs: None), "hostile-cycle2-rejected"),
)
_ORIGINALS = {attribute: getattr(gf, attribute) for _, attribute, _, _ in _MUTANTS}


@contextmanager
def _seeded_bug(attribute: str, factory: Any) -> Any:
    original = _ORIGINALS[attribute]
    setattr(gf, attribute, factory(original))
    try:
        yield
    finally:
        setattr(gf, attribute, original)


def _battery(run: SimRun) -> None:
    rng = Random(f"{run.seed}:goldenflow-battery")
    try:
        _directed(run, True)
        _random(run, rng, 1)
        _permutation(run, rng)
        _hostiles(run, 4)
    except Exception as exc:
        run.require(_STEP, "battery-completes", False, f"{type(exc).__name__}: {exc}")


def _mutants(run: SimRun) -> dict[str, Any]:
    run.scenarios += 1
    run.require(_STEP, "mutant-table-size", len(_MUTANTS) >= 10, str(len(_MUTANTS)))
    control = SimRun(run.seed)
    _battery(control)
    run.require(_STEP, "battery-control-is-clean", control.checks > 0 and not control.violations, "; ".join(row.format() for row in control.violations[:3]))
    caught = []
    for name, attribute, factory, target in _MUTANTS:
        probe = SimRun(run.seed)
        with _seeded_bug(attribute, factory):
            _battery(probe)
        hits = {row.invariant for row in probe.violations}
        run.require(_STEP, f"mutant-{name}-caught", target in hits, str(sorted(hits)))
        caught.append([name, sorted(hits)])
    restored = all(getattr(gf, attribute) is original for attribute, original in _ORIGINALS.items())
    run.require(_STEP, "mutants-leave-module-restored", restored)
    return {"mutants": len(_MUTANTS), "caught": caught}


def exercise_golden_flow(run: SimRun, rng: Random) -> None:
    assert isinstance(run, SimRun) and isinstance(rng, Random)
    summaries = [_directed(run), _random(run, rng), _permutation(run, rng), _immutability(run), _hostiles(run), _mutants(run)]
    run.record("golden_flow", hashlib.sha256(canonical_json(summaries).encode("utf-8")).hexdigest())

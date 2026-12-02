from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from random import Random
from typing import TYPE_CHECKING, Any

from .dag import (
    FAULTS,
    MANAGER_KEYS,
    MANAGER_PROTOCOLS,
    MANAGER_SEAT,
    OUTCOMES,
    WORKER_KEYS,
    DagError,
    Guards,
    Plan,
    Run,
    build_plan,
    path_segments,
    paths_overlap,
    plan_scenario,
    send_allowed,
    simulate,
)
from .schema import ISOLATION_PROFILES, PROTOCOLS, Assignment, DependencyPoint, Scenario, Task
from .templates import hub_source

if TYPE_CHECKING:
    from .sim import _Report

Edge = tuple[str, str, str]
_GRAPHS = 5
_MAX_GRAPH_NODES = 6
_MAX_CATALOG_TASKS = 64
_MAX_COMPLETED_MASKS = 64
_REPLAY_TIMEOUT_SECONDS = 60
_OVERLAPS = (
    ("src/a.py", "src/", True), ("src/a.py", "src/a.py", True), ("src/a.py", "src/ab.py", False),
    ("src", "src/", True), ("src/a", "src/a/b/c.py", True), ("src/a", "src/ab/c.py", False),
    ("src/a.py/", "src/a.py", True), ("a", "b", False), ("tests/x.py", "src/tests/x.py", False),
)
_BAD_PATHS = (
    ("/etc/passwd", "path-escaping"), ("../outside.py", "path-escaping"),
    ("src/../../outside.py", "path-escaping"), ("src\\a.py", "path-non-posix"),
    ("src/\x00a.py", "path-non-posix"), ("src/a\nb.py", "path-non-posix"), ("", "path-invalid"),
    ("src//a.py", "path-non-normal"), ("./src/a.py", "path-non-normal"), ("src/./a.py", "path-non-normal"),
)
_SIM_MUTANTS = (
    ("write_overlap", "async_private", "seats-shared", ("write_overlap",), "claim-exclusivity"),
    ("write_overlap", "async_private", "strict-separate", ("write_overlap",), "silent-overwrite"),
    ("write_overlap", "async_manager", "strict-separate", ("write_overlap",), "silent-overwrite"),
    ("manager_budget", "async_manager", "strict-separate", ("manager_budget_exhausted",), "manager-budget"),
    ("dependency_barrier", "async_private", "strict-separate", ("delayed_publish",), "dependency-barrier"),
    ("dependency_barrier", "caid_manager", "seats-shared", ("delayed_publish",), "dependency-barrier"),
    ("stale_read", "async_private", "seats-shared", ("stale_read",), "stale-contract-read"),
    ("communication_policy", "async_private", "seats-shared", (), "communication-policy"),
    ("communication_policy", "caid_manager", "strict-separate", (), "communication-policy"),
    ("communication_policy", "async_manager", "seats-shared", (), "communication-policy"),
)
_FAULT_KINDS = frozenset({
    "publish_delay", "barrier_wait", "refresh", "rebase", "claim_wait", "drop", "deliver",
    "send_denied", "manager_exhausted", "manager_unhandled", "manager_event",
})
_REPLAY = (
    "import sys\n"
    "from asyncode_harbor.dag import FAULTS, simulate\n"
    "from asyncode_harbor.schema import fixture_catalog\n"
    "scenario = fixture_catalog().select().scenario(sys.argv[1])\n"
    "run = simulate(scenario, sys.argv[2], int(sys.argv[3]), FAULTS)\n"
    "print(run.event_digest, run.merge_digest)\n"
)


@dataclass
class _Tally:
    plans: int = 0
    runs: int = 0
    mutants: int = 0
    caught: int = 0
    seeded: int = 0
    kinds: set[str] = field(default_factory=set)
    guards: set[str] = field(default_factory=set)
    digests: set[str] = field(default_factory=set)


def _oracle_overlap(left: str, right: str) -> bool:
    mine, theirs = left.rstrip("/"), right.rstrip("/")
    return mine == theirs or mine.startswith(theirs + "/") or theirs.startswith(mine + "/")


def _any_overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    return any(_oracle_overlap(mine, theirs) for mine in left for theirs in right)


def _edges(assignments: Sequence[Assignment], dependencies: Sequence[DependencyPoint]) -> list[Edge]:
    known = {item.subproblem_id for item in assignments}
    return [(item.producer_subproblem, item.consumer_subproblem, item.dependency_id) for item in dependencies
            if item.producer_subproblem in known and item.consumer_subproblem in known]


def _check_paths(report: _Report) -> None:
    for left, right, expected in _OVERLAPS:
        forward = paths_overlap(path_segments(left), path_segments(right))
        backward = paths_overlap(path_segments(right), path_segments(left))
        agreed = forward == backward == expected == _oracle_overlap(left, right)
        report.check(agreed, "dag-path-overlap-table", (left, right, expected))
    for path, code in _BAD_PATHS:
        seen = ""
        try:
            path_segments(path)
        except DagError as error:
            seen = error.code
        report.check(seen == code, "dag-path-rejected", (path, code, seen))


def _random_graph(rng: Random, size: int) -> tuple[tuple[Assignment, ...], tuple[DependencyPoint, ...]]:
    assert 2 <= size <= _MAX_GRAPH_NODES
    names = [f"n{index:02d}" for index in range(size)]
    rng.shuffle(names)
    assignments = [
        Assignment(
            f"agent_{name}", "specialist", name,
            (f"src/{name}/", f"src/{names[(index + 1) % size]}_ext/mod.py", f"tests/test_{name}.py"),
            (f"tests/test_{name}.py",),
        ) for index, name in enumerate(names)
    ]
    pairs = [(low, high) for low in range(size) for high in range(low + 1, size) if rng.randrange(100) < 40]
    pairs = pairs or [(0, 1)]
    dependencies = [
        DependencyPoint(
            f"dep.{names[low]}.{names[high]}.{copy}", names[low], names[high], "interface_dependency",
            f"{names[low]} contract {copy} for {names[high]}", (f"tests/test_{names[high]}.py::probe_{copy}",),
        ) for low, high in pairs for copy in range(1 + int(rng.randrange(5) == 0))
    ]
    rng.shuffle(dependencies)
    rng.shuffle(assignments)
    return tuple(assignments), tuple(dependencies)


def _oracle_order(nodes: list[str], edges: list[Edge]) -> list[str]:
    placed: list[str] = []
    for _ in range(len(nodes)):
        ready = [
            node for node in nodes if node not in placed
            and all(producer in placed for producer, consumer, _ in edges if consumer == node)
        ]
        if not ready:
            break
        placed.append(min(ready))
    return placed


def _oracle_reach(nodes: list[str], edges: list[Edge]) -> tuple[dict[str, int], dict[str, set[str]]]:
    depths = dict.fromkeys(nodes, 0)
    reach: dict[str, set[str]] = {node: set() for node in nodes}
    for _ in range(len(nodes)):
        for producer, consumer, _ in edges:
            depths[consumer] = max(depths[consumer], depths[producer] + 1)
            reach[consumer] |= reach[producer] | {producer}
    return depths, reach


def _plan_violations(assignments: Sequence[Assignment], dependencies: Sequence[DependencyPoint], plan: Plan) -> set[str]:
    found: set[str] = set()
    nodes = sorted(item.subproblem_id for item in assignments)
    paths = {item.subproblem_id: item.writable_paths for item in assignments}
    edges = _edges(assignments, dependencies)
    position = {node: index for index, node in enumerate(plan.order)}
    forward = all(position.get(edge[0], len(nodes)) < position.get(edge[1], -1) for edge in edges)
    if list(plan.order) != _oracle_order(nodes, edges) or not forward or sorted(plan.edges) != sorted(edges):
        return {"plan-order"}
    depths, reach = _oracle_reach(nodes, edges)
    waves = [tuple(node for node in nodes if depths[node] == depth) for depth in range(max(depths.values()) + 1)]
    if dict(plan.depths) != depths or list(plan.waves) != waves:
        found.add("plan-waves")
    critical = plan.critical_path
    steps = zip(critical, critical[1:], strict=False)
    linked = all(any(edge[:2] == step for edge in edges) for step in steps)
    if len(critical) != len(waves) or not linked or [depths[node] for node in critical] != list(range(len(waves))):
        found.add("plan-critical-path")
    concurrent = [(left, right) for index, left in enumerate(nodes) for right in nodes[index + 1:]
                  if left not in reach[right] and right not in reach[left]]
    if list(plan.concurrent) != concurrent:
        found.add("plan-concurrency")
    wanted = [pair for pair in concurrent if _any_overlap(paths[pair[0]], paths[pair[1]])]
    honest = all(_oracle_overlap(item[2], item[3]) and item[2] in paths[item[0]] and item[3] in paths[item[1]]
                 for item in plan.conflicts)
    if [item[:2] for item in plan.conflicts] != wanted or not honest:
        found.add("plan-conflicts")
    return found


def _check_hostile(
    report: _Report, assignments: tuple[Assignment, ...], dependencies: tuple[DependencyPoint, ...], plan: Plan
) -> None:
    first, head = dependencies[0], assignments[0]
    assert len(plan.critical_path) >= 2
    loop = replace(first, dependency_id="hostile.loop", producer_subproblem=plan.critical_path[-1],
                   consumer_subproblem=plan.critical_path[0])
    echo = replace(first, dependency_id="hostile.self", consumer_subproblem=first.producer_subproblem)
    ghost = replace(first, dependency_id="hostile.ghost", producer_subproblem="ghost")
    orphan = replace(first, dependency_id="hostile.orphan", consumer_subproblem="ghost")
    cases: list[tuple[str, tuple[Assignment, ...], tuple[DependencyPoint, ...]]] = [
        ("cycle", assignments, (*dependencies, loop)),
        ("self-dependency", assignments, (*dependencies, echo)),
        ("unknown-producer", assignments, (*dependencies, ghost)),
        ("unknown-consumer", assignments, (*dependencies, orphan)),
        ("duplicate-edge", assignments, (*dependencies, first)),
        ("duplicate-node", (*assignments, replace(head, agent_id="agent_clone")), dependencies),
        ("node-count", (), ()),
    ]
    for path, code in _BAD_PATHS:
        hostile = replace(head, writable_paths=(*head.writable_paths, path))
        cases.append((code, (hostile, *assignments[1:]), dependencies))
    for code, nodes, links in cases:
        seen = "accepted"
        try:
            build_plan(nodes, links)
        except DagError as error:
            seen = error.code
        report.check(seen == code, f"dag-hostile-{code}-rejected", seen)


def _audit_budgets(scenario: Scenario, run: Run, found: set[str]) -> None:
    budget = scenario.budget
    limits = (budget.tokens, budget.turns, budget.tests, budget.wall_clock_seconds)
    manager = (budget.manager_tokens, budget.manager_turns, budget.manager_active_seconds_total)
    spent: dict[str, list[int]] = {}
    exhausted = False
    for event in run.events:
        exhausted = exhausted or event["kind"] == "manager_exhausted"
        cost = event.get("cost")
        if cost is None:
            continue
        if any(type(value) is not int or value < 0 for value in cost):
            found.add("budget-integer")
        total = spent.setdefault(event["seat"], [0] * len(cost))
        for index, value in enumerate(cost):
            total[index] += value
        cap = budget.manager_event_turns
        if event["seat"] == MANAGER_SEAT and (exhausted or (cap is not None and cost[1] > cap)):
            found.add("manager-budget")
    for seat, ledger in run.ledgers.items():
        managed = seat == MANAGER_SEAT
        keys = MANAGER_KEYS if managed else WORKER_KEYS
        total = spent.get(seat, [0] * len(keys))
        if list(ledger) != list(keys) or [ledger[key] for key in keys] != total:
            found.add("budget-conservation")
        bounds = manager if managed else limits
        if any(bound is not None and value > bound for value, bound in zip(total, bounds, strict=True)):
            found.add("manager-budget" if managed else "worker-budget")
    if set(spent) - set(run.ledgers):
        found.add("budget-conservation")


def _audit_merges(edges: list[Edge], run: Run, found: set[str]) -> None:
    published: dict[Edge, int] = {}
    merged: set[str] = set()
    clock = 0
    for index, event in enumerate(run.events):
        if event["seq"] != index or event["time"] < clock:
            found.add("event-sequence")
        clock = event["time"]
        if event["kind"] == "publish":
            edge = (event["dep"][0], event["dep"][1], event["dep"][2])
            if event["version"] != published.get(edge, 0) + 1 or edge[0] in merged:
                found.add("publish-version")
            published[edge] = event["version"]
        elif event["kind"] == "merged":
            reads = {(item[0], item[1], item[2]): item[3] for item in event["reads"]}
            for edge in edges:
                if edge[1] != event["node"]:
                    continue
                if edge[0] not in merged or published.get(edge, 0) < 1:
                    found.add("dependency-barrier")
                elif reads.get(edge) != published[edge]:
                    found.add("stale-contract-read")
            merged.add(event["node"])


def _audit_writes(profile: str, run: Run, found: set[str]) -> None:
    landed: list[tuple[int, list[str]]] = []
    live: dict[str, list[str]] = {}
    for event in run.events:
        kind, seat = event["kind"], event["seat"]
        if kind == "start":
            if event["claim"] != (profile == "seats-shared"):
                found.add("claim-profile")
            if event["claim"] and any(_any_overlap(event["paths"], other) for other in live.values()):
                found.add("claim-exclusivity")
            live[seat] = event["paths"]
        elif kind in OUTCOMES:
            live.pop(seat, None)
        if kind == "merged":
            if event["rev"] != len(landed) + 1:
                found.add("merge-revision")
            stale = [rev for rev, paths in landed if rev > event["base_rev"] and _any_overlap(paths, event["paths"])]
            if stale:
                found.add("silent-overwrite")
            landed.append((event["rev"], event["paths"]))


def _send_legal(protocol: str, event: dict[str, Any], seats: set[str], merged: set[str], links: set[tuple[str, str]]) -> bool:
    sender, recipient = event["seat"], event["recipient"]
    if protocol in MANAGER_PROTOCOLS:
        worker = recipient if sender == MANAGER_SEAT else sender
        return (sender == MANAGER_SEAT) != (recipient == MANAGER_SEAT) and worker in seats
    if protocol == "serial_specialists":
        return sender in merged and recipient not in merged and (sender, recipient) in links
    return False


def _audit_messages(scenario: Scenario, edges: list[Edge], run: Run, found: set[str]) -> None:
    seat_of = {item.subproblem_id: item.agent_id for item in scenario.assignments}
    links = {(seat_of[edge[0]], seat_of[edge[1]]) for edge in edges}
    merged: set[str] = set()
    flying: dict[int, str] = {}
    for event in run.events:
        kind = event["kind"]
        if kind == "merged":
            merged.add(event["seat"])
        elif kind == "send":
            if not _send_legal(scenario.protocol, event, set(seat_of.values()), merged, links):
                found.add("communication-policy")
            if event["message"] in flying or event["message"] != len(flying) + 1:
                found.add("message-integrity")
            flying[event["message"]] = event["recipient"]
        elif kind in ("drop", "deliver"):
            if flying.get(event["message"]) != event["seat"]:
                found.add("message-integrity")
            flying[event["message"]] = ""
            if kind == "drop" and "message_drop" not in run.faults:
                found.add("message-integrity")
    if any(flying.values()):
        found.add("message-integrity")


def _audit_outcomes(scenario: Scenario, edges: list[Edge], run: Run, found: set[str]) -> None:
    node_of = {item.agent_id: item.subproblem_id for item in scenario.assignments}
    final: dict[str, str] = {}
    order: list[str] = []
    for event in run.events:
        node = node_of.get(event["seat"])
        if event["kind"] in OUTCOMES:
            if node in final or node != event["node"]:
                found.add("outcome-unique")
            final[event["node"]] = event["kind"]
            if event["kind"] == "merged":
                order.append(event["node"])
        elif node in final and "cost" in event:
            found.add("act-after-terminal")
    if final != run.outcomes or set(final) != set(node_of.values()) or tuple(order) != run.merges:
        found.add("outcome-ledger")
    if "deadlocked" in final.values():
        found.add("liveness-deadlock")
    for node, outcome in final.items():
        causes = {final.get(edge[0]) for edge in edges if edge[1] == node}
        if outcome == "blocked" and not causes & {"failed", "blocked"}:
            found.add("blocked-without-cause")


def _violations(scenario: Scenario, profile: str, run: Run) -> set[str]:
    found: set[str] = set()
    edges = _edges(scenario.assignments, scenario.dependencies)
    if (run.protocol, run.profile) != (scenario.protocol, profile):
        found.add("run-identity")
    _audit_budgets(scenario, run, found)
    _audit_merges(edges, run, found)
    _audit_writes(profile, run, found)
    _audit_messages(scenario, edges, run, found)
    _audit_outcomes(scenario, edges, run, found)
    return found


def _scenario(
    task: Task, protocol: str, assignments: Sequence[Assignment], dependencies: Sequence[DependencyPoint]
) -> Scenario:
    base = task.scenario(protocol)
    if protocol == "single":
        paths = tuple(sorted({path for item in assignments for path in item.writable_paths}))
        assignments = (replace(base.assignments[0], writable_paths=paths),)
    return replace(base, assignments=tuple(assignments), dependencies=tuple(dependencies))


def _load_hub() -> Any:
    module = types.ModuleType("_asyncode_dag_hub")
    exec(compile(hub_source(), "async_hub.py", "exec"), module.__dict__)
    return module


def _check_policy_parity(report: _Report, hub: Any, scenario: Scenario) -> None:
    config = {"scenario": json.loads(json.dumps(asdict(scenario), allow_nan=False))}
    seats = [item.agent_id for item in scenario.assignments]
    actors = [*seats, MANAGER_SEAT, "unknown"]
    mismatches: list[tuple[str, str, int]] = []
    for mask in range(min(1 << len(seats), _MAX_COMPLETED_MASKS)):
        completed = {seat for index, seat in enumerate(seats) if mask >> index & 1}
        for sender in actors:
            for recipient in actors:
                wanted = bool(hub.allowed_send(config, sender, recipient, completed))
                if send_allowed(scenario, sender, recipient, completed) != wanted:
                    mismatches.append((sender, recipient, mask))
    report.check(not mismatches, f"dag-policy-matches-hub-{scenario.protocol}", mismatches[:4])


def _exercise_matrix(
    report: _Report, tally: _Tally, hub: Any, task: Task, graph: tuple[Sequence[Assignment], Sequence[DependencyPoint]], rng: Random
) -> None:
    mixes = [(), *((fault,) for fault in FAULTS), FAULTS, tuple(fault for fault in FAULTS if rng.randrange(2))]
    for protocol in PROTOCOLS:
        scenario = _scenario(task, protocol, *graph)
        _check_policy_parity(report, hub, scenario)
        for profile in ISOLATION_PROFILES:
            for faults in mixes:
                seed = rng.getrandbits(32)
                run = simulate(scenario, profile, seed, faults)
                again = simulate(scenario, profile, seed, faults)
                tally.runs += 2
                tally.seeded += 1
                label, detail = f"{protocol}-{profile}", (faults, seed)
                found = _violations(scenario, profile, run)
                report.check(not found, f"dag-invariants-{label}", (detail, sorted(found)))
                same = (run.event_digest, run.merge_digest, run.events) == (again.event_digest, again.merge_digest, again.events)
                report.check(same and run.ledgers == again.ledgers, f"dag-replay-digest-{label}", detail)
                report.check(set(run.outcomes.values()) == {"merged"}, f"dag-all-merged-{label}", (detail, run.outcomes))
                tally.kinds |= {event["kind"] for event in run.events}
                tally.digests.add(run.event_digest)


def _overlap_variant(
    assignments: Sequence[Assignment], dependencies: Sequence[DependencyPoint], plan: Plan
) -> tuple[tuple[Assignment, ...], tuple[DependencyPoint, ...], tuple[str, str]]:
    links = tuple(dependencies) if plan.concurrent else ()
    left, right = plan.concurrent[0] if plan.concurrent else sorted(plan.order[:2])
    owner = next(item for item in assignments if item.subproblem_id == left)
    anchor = owner.writable_paths[0]
    shared = anchor + "shared.py" if anchor.endswith("/") else anchor
    widened = tuple(
        replace(item, writable_paths=(*item.writable_paths, shared)) if item.subproblem_id == right else item
        for item in assignments
    )
    return widened, links, (left, right)


def _exercise_overlap(
    report: _Report, tally: _Tally, task: Task, assignments: Sequence[Assignment],
    dependencies: Sequence[DependencyPoint], plan: Plan, seed: int,
) -> None:
    widened, links, pair = _overlap_variant(assignments, dependencies, plan)
    guarded = build_plan(widened, links)
    report.check(not _plan_violations(widened, links, guarded), "dag-overlap-plan-matches-oracle", pair)
    report.check(pair in [item[:2] for item in guarded.conflicts], "dag-overlap-conflict-detected", guarded.conflicts)
    blind = build_plan(widened, links, Guards(write_overlap=False))
    tally.mutants += 1
    tally.caught += int(report.check(
        "plan-conflicts" in _plan_violations(widened, links, blind), "dag-mutant-write_overlap-plan-caught", pair,
    ))
    for protocol in ("async_private", "caid_manager", "async_manager"):
        scenario = _scenario(task, protocol, widened, links)
        for profile, kind in (("seats-shared", "claim_wait"), ("strict-separate", "rebase")):
            run = simulate(scenario, profile, seed, ())
            tally.runs += 1
            found = _violations(scenario, profile, run)
            loud = any(event["kind"] == kind for event in run.events)
            clean = not found and set(run.outcomes.values()) == {"merged"}
            report.check(clean and loud, f"dag-overlap-gated-{protocol}-{profile}", (seed, sorted(found), run.outcomes))


def _exercise_starved(
    report: _Report, tally: _Tally, task: Task, graph: tuple[Sequence[Assignment], Sequence[DependencyPoint]], seed: int
) -> None:
    for protocol in PROTOCOLS:
        base = _scenario(task, protocol, *graph)
        scenario = replace(base, budget=replace(base.budget, tests=1))
        consumers = {edge[1] for edge in _edges(scenario.assignments, scenario.dependencies)}
        wanted = {
            item.subproblem_id: "blocked" if item.subproblem_id in consumers else "failed"
            for item in scenario.assignments
        }
        run = simulate(scenario, "strict-separate", seed, ("probe_failure",))
        found = _violations(scenario, "strict-separate", run)
        tally.runs += 1
        report.check(not found and run.outcomes == wanted, f"dag-starved-fails-loudly-{protocol}", (seed, sorted(found), run.outcomes))
        mutant = simulate(scenario, "strict-separate", seed, ("probe_failure",), Guards(worker_budget=False))
        tally.mutants += 1
        tally.guards.add("worker_budget")
        caught = "worker-budget" in _violations(scenario, "strict-separate", mutant)
        tally.caught += int(report.check(caught, f"dag-mutant-worker_budget-{protocol}-caught", seed))


def _exercise_mutants(
    report: _Report, tally: _Tally, task: Task, assignments: tuple[Assignment, ...],
    dependencies: tuple[DependencyPoint, ...], plan: Plan, seed: int,
) -> None:
    loop = replace(dependencies[0], dependency_id="mutant.loop", producer_subproblem=plan.critical_path[-1],
                   consumer_subproblem=plan.critical_path[0])
    cyclic = (*dependencies, loop)
    blind = build_plan(assignments, cyclic, Guards(cycle_detection=False))
    stuck = simulate(_scenario(task, "async_private", assignments, cyclic), "strict-separate", seed, (),
                     Guards(cycle_detection=False))
    caught = "plan-order" in _plan_violations(assignments, cyclic, blind)
    caught = caught and "deadlocked" in stuck.outcomes.values()
    tally.mutants += 1
    tally.guards.add("cycle_detection")
    tally.caught += int(report.check(caught, "dag-mutant-cycle_detection-caught", stuck.outcomes))
    for guard, protocol, profile, faults, wanted in _SIM_MUTANTS:
        scenario = _scenario(task, protocol, assignments, dependencies)
        control = _violations(scenario, profile, simulate(scenario, profile, seed, faults))
        broken = simulate(scenario, profile, seed, faults, replace(Guards(), **{guard: False}))
        found = _violations(scenario, profile, broken)
        tally.runs += 2
        tally.mutants += 1
        tally.guards.add(guard)
        label = f"dag-mutant-{guard}-{protocol}-{profile}"
        report.check(not control, f"{label}-control-clean", (seed, sorted(control)))
        tally.caught += int(report.check(wanted in found, f"{label}-caught", (seed, wanted, sorted(found))))


def _check_hash_seed_parity(report: _Report, task: Task, rng: Random) -> None:
    if not report.check(task.fixture, "dag-replay-fixture-task", task.task_id):
        return
    seed = rng.getrandbits(32)
    local = simulate(task.scenario("async_manager"), "strict-separate", seed, FAULTS)
    argv = [sys.executable, "-B", "-c", _REPLAY, "async_manager", "strict-separate", str(seed)]
    env = {**os.environ, "PYTHONHASHSEED": str(1 + rng.randrange(4096))}
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, check=False, env=env,
            cwd=Path(__file__).resolve().parent.parent, timeout=_REPLAY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        report.check(False, "dag-replay-across-processes", f"{type(error).__name__}: {error}")
        return
    wanted = f"{local.event_digest} {local.merge_digest}"
    report.check(proc.returncode == 0 and proc.stdout.strip() == wanted, "dag-replay-across-processes",
                 (proc.returncode, proc.stdout[-200:], proc.stderr[-2000:]))


def exercise_dag(report: _Report, task: Task, rng: Random) -> dict[str, int]:
    tally = _Tally()
    hub = _load_hub()
    _check_paths(report)
    base = task.scenario("caid_manager")
    graphs = [(base.assignments, base.dependencies)]
    for _ in range(_GRAPHS):
        graphs.append(_random_graph(rng, 2 + rng.randrange(_MAX_GRAPH_NODES - 1)))
    for assignments, dependencies in graphs:
        plan = build_plan(assignments, dependencies)
        tally.plans += 1
        found = _plan_violations(assignments, dependencies, plan)
        report.check(not found, "dag-plan-matches-oracle", (plan.order, sorted(found)))
        _check_hostile(report, assignments, dependencies, plan)
        _exercise_matrix(report, tally, hub, task, (assignments, dependencies), rng)
        seed = rng.getrandbits(32)
        _exercise_overlap(report, tally, task, assignments, dependencies, plan, seed)
        _exercise_starved(report, tally, task, (assignments, dependencies), seed)
        _exercise_mutants(report, tally, task, assignments, dependencies, plan, seed)
    _check_hash_seed_parity(report, task, rng)
    guards = {item.name for item in fields(Guards)}
    report.check(tally.guards == guards, "dag-every-guard-has-mutant", sorted(guards - tally.guards))
    report.check(tally.caught == tally.mutants, "dag-all-mutants-caught", (tally.caught, tally.mutants))
    report.check(tally.kinds >= _FAULT_KINDS, "dag-fault-effects-observed", sorted(_FAULT_KINDS - tally.kinds))
    report.check(len(tally.digests) * 10 >= tally.seeded * 9, "dag-schedules-vary-with-seed", (len(tally.digests), tally.seeded))
    return {
        "dag_plans": tally.plans, "dag_runs": tally.runs,
        "dag_mutants": tally.mutants, "dag_mutants_caught": tally.caught,
    }


def exercise_catalog(report: _Report, tasks: Sequence[Task]) -> dict[str, int]:
    assert len(tasks) <= _MAX_CATALOG_TASKS
    planned = cyclic = 0
    for task in tasks:
        rejected: set[str] = set()
        for scenario in task.scenarios:
            try:
                plan = plan_scenario(scenario)
            except DagError as error:
                rejected.add(scenario.protocol)
                report.check(error.code == "cycle", "real-dag-rejection-is-cycle", (task.task_id, error))
                continue
            planned += 1
            found = _plan_violations(scenario.assignments, scenario.dependencies, plan)
            for profile in ISOLATION_PROFILES:
                run = simulate(scenario, profile, planned, ())
                found |= _violations(scenario, profile, run)
                found |= set() if set(run.outcomes.values()) == {"merged"} else {"liveness"}
            report.check(not found, "real-dag-schedule-clean", (task.task_id, scenario.protocol, sorted(found)))
        cyclic += len(rejected)
        whole = rejected in (set(), set(PROTOCOLS) - {"single"})
        report.check(whole, "real-dag-cycle-spans-multi-seat-protocols", (task.task_id, sorted(rejected)))
    return {"real_dag_planned": planned, "real_dag_cyclic": cyclic}

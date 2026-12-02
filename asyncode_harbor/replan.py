from __future__ import annotations

import hashlib
import heapq
import json
from collections.abc import Mapping
from dataclasses import dataclass, field

from .dag import MAX_EDGES, MAX_NODES, MAX_PATHS, DagError, Lane, lanes_overlap, path_segments
from .schema import Scenario

STATUSES = ("pending", "running", "completed", "rolled_back", "quarantined")
REPLAN_FAULTS = ("seat_crash", "probe_failure", "stale_branch", "capability_drop", "budget_exhaust")
SEAT_FAULTS = ("seat_crash", "capability_drop")
TRIP_REASONS = ("worker-budget", "node-rollback-budget", "replan-budget", "no-capable-seat")
ESCALATE = "escalate_to_human"
REPLANNED = "replanned"
BREAKER_CAUSE = "circuit_breaker"
SNAPSHOT_SCHEMA = "asyncode-replan-v1"
MAX_SEATS = 64
MAX_CAPABILITIES = 16
MAX_ID_CHARS = 128
MAX_REPLANS = 1024
MAX_NODE_ROLLBACKS = 64
MAX_LEDGER = 1 << 16
_LEDGER_RESERVE = 4 * MAX_NODES
_SHA_LENGTHS = (40, 64)
_HEX = frozenset("0123456789abcdef")
_BRIEF_CHARS = 64


@dataclass(frozen=True)
class NodeSpec:
    node: str
    requires: tuple[str, ...]
    writes: tuple[str, ...]


@dataclass(frozen=True)
class SeatSpec:
    seat: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class ReplanBudget:
    max_replans: int
    max_node_rollbacks: int


@dataclass(frozen=True)
class ReplanGuards:
    lease_release: bool = True
    exact_closure: bool = True
    circuit_breaker: bool = True


ALL_REPLAN_GUARDS = ReplanGuards()


@dataclass(frozen=True)
class Entry:
    seq: int
    kind: str
    node: str
    seat: str
    lease: int
    cause: str
    from_sha: str
    to_sha: str


@dataclass(frozen=True)
class Lease:
    lease: int
    node: str
    seat: str
    claims: tuple[Lane, ...]


@dataclass(frozen=True)
class Escalation:
    action: str
    reason: str
    nodes: tuple[str, ...]
    snapshot: str
    digest: str


@dataclass(frozen=True)
class ReplanOutcome:
    fault: str
    target: str
    roots: tuple[str, ...]
    impacted: tuple[str, ...]
    rolled_back: tuple[str, ...]
    released: tuple[int, ...]
    completed_preserved: tuple[str, ...]
    granted: tuple[int, ...]
    action: str


@dataclass
class LaneState:
    node: str
    requires: frozenset[str]
    writes: tuple[str, ...]
    claims: tuple[Lane, ...]
    status: str = "pending"
    seat: str = ""
    lease: int = 0
    checkpoint_sha: str = ""
    head_sha: str = ""
    claimed: tuple[str, ...] = ()
    rollbacks: int = 0


@dataclass
class ReplanWorld:
    order: tuple[str, ...]
    predecessors: dict[str, tuple[str, ...]]
    successors: dict[str, tuple[str, ...]]
    lanes: dict[str, LaneState]
    capabilities: dict[str, frozenset[str]]
    budget: ReplanBudget
    base_sha: str
    guards: ReplanGuards
    down: set[str] = field(default_factory=set)
    leases: dict[int, Lease] = field(default_factory=dict)
    ledger: list[Entry] = field(default_factory=list)
    replans: int = 0
    granted: int = 0
    escalation: Escalation | None = None


def _brief(value: object) -> str:
    return value[:_BRIEF_CHARS] if isinstance(value, str) else type(value).__name__


def _items(value: object, limit: int, code: str) -> tuple[object, ...]:
    if not isinstance(value, (tuple, list)):
        raise DagError("container-invalid", f"{code} {type(value).__name__}")
    if len(value) > limit:
        raise DagError(code, len(value))
    return tuple(value)


def _name(value: object, code: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_ID_CHARS or not value.isprintable():
        raise DagError(code, _brief(value))
    return value


def _sha(value: object) -> str:
    if not isinstance(value, str) or len(value) not in _SHA_LENGTHS or not _HEX.issuperset(value):
        raise DagError("sha-invalid", _brief(value))
    return value


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def tighten(paths: object) -> tuple[str, ...]:
    kept: list[Lane] = []
    for segments in sorted({path_segments(path) for path in _items(paths, MAX_PATHS, "path-count")}):
        if not kept or kept[-1] != segments[:len(kept[-1])]:
            kept.append(segments)
    assert all(kept[index] < kept[index + 1] for index in range(len(kept) - 1))
    return tuple("/".join(segments) for segments in kept)


def impacted_closure(successors: object, roots: object) -> tuple[str, ...]:
    if not isinstance(successors, Mapping) or len(successors) > MAX_NODES:
        raise DagError("graph-invalid", _brief(successors))
    queue: list[str] = []
    for root in sorted({_name(item, "target-unknown") for item in _items(roots, MAX_NODES, "node-count")}):
        if root not in successors:
            raise DagError("target-unknown", root)
        queue.append(root)
    seen = set(queue)
    for index in range(len(successors)):
        if index >= len(queue):
            break
        for consumer in _items(successors[queue[index]], MAX_NODES, "edge-count"):
            if not isinstance(consumer, str) or consumer not in successors:
                raise DagError("unknown-consumer", _brief(consumer))
            if consumer not in seen:
                seen.add(consumer)
                queue.append(consumer)
    assert len(queue) == len(seen) <= len(successors)
    return tuple(sorted(queue))


def _lanes(nodes: object) -> dict[str, LaneState]:
    specs = _items(nodes, MAX_NODES, "node-count")
    if not specs:
        raise DagError("node-count", 0)
    lanes: dict[str, LaneState] = {}
    for spec in specs:
        if not isinstance(spec, NodeSpec):
            raise DagError("node-invalid", _brief(spec))
        node = _name(spec.node, "node-invalid")
        if node in lanes:
            raise DagError("duplicate-node", node)
        needs = _items(spec.requires, MAX_CAPABILITIES, "capability-count")
        writes = tighten(spec.writes)
        lanes[node] = LaneState(node, frozenset(_name(item, "capability-invalid") for item in needs), writes,
                                tuple(path_segments(path) for path in writes))
    return lanes


def _graph(lanes: Mapping[str, LaneState], edges: object) -> tuple[
        tuple[str, ...], dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    seen: set[tuple[str, str]] = set()
    for pair in _items(edges, MAX_EDGES, "edge-count"):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise DagError("edge-invalid", _brief(pair))
        producer, consumer = pair
        if not isinstance(producer, str) or producer not in lanes:
            raise DagError("unknown-producer", _brief(producer))
        if not isinstance(consumer, str) or consumer not in lanes:
            raise DagError("unknown-consumer", _brief(consumer))
        if producer == consumer:
            raise DagError("self-dependency", producer)
        if (producer, consumer) in seen:
            raise DagError("duplicate-edge", f"{producer}>{consumer}")
        seen.add((producer, consumer))
    successors: dict[str, list[str]] = {node: [] for node in lanes}
    predecessors: dict[str, list[str]] = {node: [] for node in lanes}
    for producer, consumer in sorted(seen):
        successors[producer].append(consumer)
        predecessors[consumer].append(producer)
    indegree = {node: len(items) for node, items in predecessors.items()}
    ready = sorted(node for node, count in indegree.items() if count == 0)
    order: list[str] = []
    for _ in range(len(lanes)):
        if not ready:
            break
        node = heapq.heappop(ready)
        order.append(node)
        for consumer in successors[node]:
            indegree[consumer] -= 1
            if indegree[consumer] == 0:
                heapq.heappush(ready, consumer)
    if len(order) != len(lanes):
        raise DagError("cycle", ",".join(sorted(set(lanes) - set(order))))
    return (tuple(order), {node: tuple(items) for node, items in predecessors.items()},
            {node: tuple(items) for node, items in successors.items()})


def _seats(seats: object) -> dict[str, frozenset[str]]:
    specs = _items(seats, MAX_SEATS, "seat-count")
    if not specs:
        raise DagError("seat-count", 0)
    found: dict[str, frozenset[str]] = {}
    for spec in specs:
        if not isinstance(spec, SeatSpec):
            raise DagError("seat-invalid", _brief(spec))
        seat = _name(spec.seat, "seat-invalid")
        if seat in found:
            raise DagError("duplicate-seat", seat)
        held = _items(spec.capabilities, MAX_CAPABILITIES, "capability-count")
        found[seat] = frozenset(_name(item, "capability-invalid") for item in held)
    return found


def _budget(budget: object) -> ReplanBudget:
    if not isinstance(budget, ReplanBudget):
        raise DagError("budget-invalid", _brief(budget))
    for value, limit in ((budget.max_replans, MAX_REPLANS), (budget.max_node_rollbacks, MAX_NODE_ROLLBACKS)):
        if type(value) is not int or not 0 <= value <= limit:
            raise DagError("budget-invalid", _brief(value))
    return budget


def _emit(world: ReplanWorld, kind: str, node: str, seat: str, lease: int, cause: str = "",
          from_sha: str = "", to_sha: str = "") -> None:
    assert len(world.ledger) < MAX_LEDGER
    world.ledger.append(Entry(len(world.ledger), kind, node, seat, lease, cause, from_sha, to_sha))


def _capable(world: ReplanWorld, lane: LaneState) -> list[str]:
    seats = [seat for seat, held in world.capabilities.items() if seat not in world.down and held >= lane.requires]
    return sorted(seats, key=lambda seat: (len(world.capabilities[seat]), seat))


def _stranded(world: ReplanWorld) -> tuple[str, ...]:
    return tuple(node for node in world.order
                 if world.lanes[node].status != "completed" and not _capable(world, world.lanes[node]))


def _checkpoint(world: ReplanWorld, node: str) -> str:
    parents = [[item, world.lanes[item].head_sha] for item in world.predecessors[node]]
    return _digest(["checkpoint", world.base_sha, node, parents])


def _dispatch(world: ReplanWorld) -> tuple[int, ...]:
    busy = {lease.seat for lease in world.leases.values()}
    granted: list[int] = []
    for node in world.order:
        lane = world.lanes[node]
        if lane.status not in ("pending", "rolled_back"):
            continue
        if any(world.lanes[item].status != "completed" for item in world.predecessors[node]):
            continue
        if any(lanes_overlap(lane.claims, held.claims) for held in world.leases.values()):
            continue
        seat = next((item for item in _capable(world, lane) if item not in busy), "")
        if not seat:
            continue
        world.granted += 1
        lane.status, lane.seat, lane.lease, lane.claimed = "running", seat, world.granted, lane.writes
        lane.checkpoint_sha = lane.head_sha = _checkpoint(world, node)
        world.leases[world.granted] = Lease(world.granted, node, seat, lane.claims)
        busy.add(seat)
        _emit(world, "lease", node, seat, world.granted, to_sha=lane.checkpoint_sha)
        granted.append(world.granted)
    assert len(busy) == len(world.leases) <= len(world.capabilities)
    return tuple(granted)


def _settled(world: ReplanWorld) -> None:
    lanes = world.lanes.values()
    running = [lane for lane in lanes if lane.status == "running"]
    for lane in running:
        held = world.leases.get(lane.lease)
        assert held is not None and held.node == lane.node and held.seat == lane.seat
        assert lane.seat not in world.down and world.capabilities[lane.seat] >= lane.requires
    assert all(lane.checkpoint_sha == _checkpoint(world, lane.node)
               for lane in lanes if lane.status in ("running", "completed"))
    assert all(lane.head_sha == lane.checkpoint_sha for lane in lanes if lane.status == "rolled_back")
    if world.escalation is not None:
        assert not running
        return
    assert not any(lane.status == "quarantined" for lane in lanes)
    if world.guards.lease_release:
        assert len(running) == len(world.leases)
        assert running or all(lane.status == "completed" for lane in lanes)


def open_replan(nodes: object, edges: object, seats: object, budget: object, base_sha: object,
                guards: ReplanGuards = ALL_REPLAN_GUARDS) -> ReplanWorld:
    lanes = _lanes(nodes)
    order, predecessors, successors = _graph(lanes, edges)
    capabilities = _seats(seats)
    if not isinstance(guards, ReplanGuards):
        raise DagError("guards-invalid", _brief(guards))
    world = ReplanWorld(order, predecessors, successors, lanes, capabilities, _budget(budget), _sha(base_sha), guards)
    stranded = _stranded(world)
    if stranded:
        raise DagError("no-capable-seat", ",".join(stranded))
    _dispatch(world)
    _settled(world)
    assert world.leases
    return world


def scenario_specs(scenario: Scenario) -> tuple[
        tuple[NodeSpec, ...], tuple[tuple[str, str], ...], tuple[SeatSpec, ...]]:
    if len(scenario.assignments) > MAX_NODES:
        raise DagError("node-count", len(scenario.assignments))
    if len(scenario.dependencies) > MAX_EDGES:
        raise DagError("edge-count", len(scenario.dependencies))
    known = {item.subproblem_id for item in scenario.assignments}
    nodes = tuple(NodeSpec(item.subproblem_id, (item.role,), item.writable_paths) for item in scenario.assignments)
    edges = {(item.producer_subproblem, item.consumer_subproblem) for item in scenario.dependencies
             if item.producer_subproblem in known and item.consumer_subproblem in known}
    seats = tuple(SeatSpec(item.agent_id, (item.role,)) for item in scenario.assignments)
    return nodes, tuple(sorted(edges)), seats


def _enter(world: object) -> ReplanWorld:
    if not isinstance(world, ReplanWorld):
        raise DagError("world-invalid", _brief(world))
    if world.escalation is not None:
        raise DagError("escalated", world.escalation.reason)
    if len(world.ledger) + _LEDGER_RESERVE > MAX_LEDGER:
        raise DagError("ledger-full", len(world.ledger))
    return world


def _held(world: ReplanWorld, node: object, lease: object) -> LaneState:
    lanes = _enter(world).lanes
    lane = lanes.get(node) if isinstance(node, str) else None
    if lane is None:
        raise DagError("target-unknown", _brief(node))
    if lane.status != "running" or type(lease) is not int or lane.lease != lease:
        raise DagError("stale-lease", f"{node} {_brief(lease)}")
    return lane


def advance(world: ReplanWorld, node: str, lease: int, head_sha: str) -> None:
    lane = _held(world, node, lease)
    moved = _sha(head_sha)
    _emit(world, "advance", lane.node, lane.seat, lane.lease, from_sha=lane.head_sha, to_sha=moved)
    lane.head_sha = moved


def complete(world: ReplanWorld, node: str, lease: int) -> tuple[int, ...]:
    lane = _held(world, node, lease)
    del world.leases[lane.lease]
    _emit(world, "complete", lane.node, lane.seat, lane.lease, to_sha=lane.head_sha)
    lane.status, lane.lease, lane.claimed = "completed", 0, ()
    granted = _dispatch(world)
    _settled(world)
    return granted


def _rollback(world: ReplanWorld, lane: LaneState, cause: str, counted: bool) -> int:
    assert lane.status in ("running", "completed") and lane.checkpoint_sha
    released = lane.lease if world.guards.lease_release else 0
    _emit(world, "rollback", lane.node, lane.seat, lane.lease, cause, lane.head_sha, lane.checkpoint_sha)
    if released:
        del world.leases[released]
        _emit(world, "release", lane.node, lane.seat, released, cause)
    lane.status, lane.seat, lane.lease, lane.claimed = "rolled_back", "", 0, ()
    lane.head_sha = lane.checkpoint_sha
    lane.rollbacks += int(counted)
    return released


def _strike(world: ReplanWorld, kind: object, target: object, capability: object) -> tuple[str, ...]:
    if not isinstance(kind, str) or kind not in REPLAN_FAULTS:
        raise DagError("fault-unknown", _brief(kind))
    if not isinstance(target, str):
        raise DagError("target-unknown", _brief(target))
    if kind in SEAT_FAULTS:
        if target not in world.capabilities:
            raise DagError("target-unknown", target)
        if target in world.down:
            raise DagError("target-state", target)
        held = world.capabilities[target]
        if kind == "capability_drop" and (not isinstance(capability, str) or capability not in held):
            raise DagError("capability-unknown", _brief(capability))
        running = tuple(node for node in world.order
                        if world.lanes[node].status == "running" and world.lanes[node].seat == target)
        if kind == "seat_crash":
            world.down.add(target)
            return running
        world.capabilities[target] = held - {capability}
        return tuple(node for node in running if capability in world.lanes[node].requires)
    lane = world.lanes.get(target)
    if lane is None:
        raise DagError("target-unknown", target)
    if lane.status != "running" and (kind == "budget_exhaust" or lane.status != "completed"):
        raise DagError("target-state", f"{target} {lane.status}")
    return (target,)


def _breach(world: ReplanWorld, kind: str, roots: tuple[str, ...], rolled: list[str]) -> tuple[str, tuple[str, ...]]:
    if world.guards.circuit_breaker:
        over = tuple(node for node in rolled if world.lanes[node].rollbacks > world.budget.max_node_rollbacks)
        if kind == "budget_exhaust":
            return "worker-budget", roots
        if over:
            return "node-rollback-budget", over
        if world.replans > world.budget.max_replans:
            return "replan-budget", roots
    stranded = _stranded(world)
    return ("no-capable-seat", stranded) if stranded else ("", ())


def snapshot(world: ReplanWorld) -> dict[str, object]:
    lanes = [[lane.node, lane.status, lane.seat, lane.lease, lane.checkpoint_sha, lane.head_sha, list(lane.claimed),
              lane.rollbacks, sorted(lane.requires), list(lane.writes)]
             for lane in (world.lanes[node] for node in sorted(world.lanes))]
    return {
        "schema": SNAPSHOT_SCHEMA,
        "base_sha": world.base_sha,
        "budget": [world.budget.max_replans, world.budget.max_node_rollbacks],
        "replans": world.replans,
        "edges": [[node, consumer] for node in sorted(world.successors) for consumer in world.successors[node]],
        "lanes": lanes,
        "seats": [[seat, seat not in world.down, sorted(world.capabilities[seat])] for seat in sorted(world.capabilities)],
        "leases": [[lease, held.node, held.seat] for lease, held in sorted(world.leases.items())],
        "ledger": [[entry.seq, entry.kind, entry.node, entry.seat, entry.lease, entry.cause, entry.from_sha, entry.to_sha]
                   for entry in world.ledger],
    }


def replan_digest(world: ReplanWorld) -> str:
    return _digest(snapshot(world))


def _trip(world: ReplanWorld, reason: str, nodes: tuple[str, ...]) -> tuple[int, ...]:
    assert reason in TRIP_REASONS and world.escalation is None
    for node in nodes:
        lane = world.lanes[node]
        assert lane.status in ("pending", "rolled_back") and not lane.lease
        lane.status = "quarantined"
        _emit(world, "quarantine", node, "", 0, reason)
    for node in world.order:
        if world.lanes[node].status == "running":
            _rollback(world, world.lanes[node], BREAKER_CAUSE, False)
    _emit(world, "escalate", "", "", 0, reason)
    text = _canonical(snapshot(world))
    world.escalation = Escalation(ESCALATE, reason, nodes, text, hashlib.sha256(text.encode("utf-8")).hexdigest())
    return ()


def fault(world: ReplanWorld, kind: str, target: str, capability: str = "") -> ReplanOutcome:
    roots = _strike(_enter(world), kind, target, capability)
    world.replans += 1
    on_seat = kind in SEAT_FAULTS
    _emit(world, "fault", "" if on_seat else target, target if on_seat else "", 0, kind)
    completed = [node for node in world.order if world.lanes[node].status == "completed"]
    closure = set(impacted_closure(world.successors, roots) if world.guards.exact_closure else world.order)
    rolled: list[str] = []
    released: list[int] = []
    for node in world.order:
        lane = world.lanes[node]
        if node in closure and lane.status in ("running", "completed"):
            lease = _rollback(world, lane, kind, True)
            rolled.append(node)
            if lease:
                released.append(lease)
    preserved = tuple(node for node in completed if node not in closure)
    assert all(world.lanes[node].status == "completed" for node in preserved)
    reason, nodes = _breach(world, kind, roots, rolled)
    granted = _trip(world, reason, nodes) if reason else _dispatch(world)
    _settled(world)
    return ReplanOutcome(kind, target, roots, tuple(node for node in world.order if node in closure), tuple(rolled),
                         tuple(released), preserved, granted, ESCALATE if reason else REPLANNED)

from __future__ import annotations

import hashlib
import heapq
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from random import Random
from typing import Any

from .schema import ISOLATION_PROFILES, PROTOCOLS, Assignment, DependencyPoint, Scenario

Edge = tuple[str, str, str]
Lane = tuple[str, ...]

FAULTS = ("delayed_publish", "stale_read", "write_overlap", "message_drop", "message_reorder",
          "manager_budget_exhausted", "probe_failure")
OUTCOMES = ("merged", "failed", "blocked", "deadlocked")
MANAGER_PROTOCOLS = ("caid_manager", "async_manager")
SERIAL_PROTOCOLS = ("single", "serial_specialists")
MANAGER_SEAT = "manager"
WORKER_KEYS = ("tokens", "turns", "tests", "seconds")
MANAGER_KEYS = ("tokens", "turns", "seconds")
MAX_NODES = 64
MAX_EDGES = 256
MAX_PATHS = 256
MAX_PATH_CHARS = 1024
MAX_QUEUE = 4096
MAX_STEPS = 1 << 16
MAX_EVENTS = 1 << 18
_MAX_DETAIL_CHARS = 240


class DagError(ValueError):
    def __init__(self, code: str, detail: object = "") -> None:
        super().__init__(f"{code}: {str(detail)[:_MAX_DETAIL_CHARS]}")
        self.code = code


@dataclass(frozen=True)
class Guards:
    cycle_detection: bool = True
    write_overlap: bool = True
    manager_budget: bool = True
    dependency_barrier: bool = True
    stale_read: bool = True
    communication_policy: bool = True
    worker_budget: bool = True


ALL_GUARDS = Guards()


@dataclass(frozen=True)
class Plan:
    order: tuple[str, ...]
    waves: tuple[tuple[str, ...], ...]
    depths: tuple[tuple[str, int], ...]
    edges: tuple[Edge, ...]
    boundary: tuple[str, ...]
    concurrent: tuple[tuple[str, str], ...]
    conflicts: tuple[tuple[str, str, str, str], ...]
    critical_path: tuple[str, ...]


@dataclass(frozen=True)
class Run:
    protocol: str
    profile: str
    seed: int
    faults: tuple[str, ...]
    plan: Plan
    events: tuple[dict[str, Any], ...]
    merges: tuple[str, ...]
    outcomes: dict[str, str]
    ledgers: dict[str, dict[str, int]]
    event_digest: str
    merge_digest: str


def path_segments(raw: object) -> Lane:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PATH_CHARS:
        raise DagError("path-invalid", repr(raw))
    if "\\" in raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise DagError("path-non-posix", repr(raw))
    segments = tuple((raw[:-1] if raw.endswith("/") else raw).split("/"))
    if raw.startswith("/") or ".." in segments:
        raise DagError("path-escaping", raw)
    if "" in segments or "." in segments:
        raise DagError("path-non-normal", raw)
    return segments


def paths_overlap(left: Lane, right: Lane) -> bool:
    assert left and right
    return all(mine == theirs for mine, theirs in zip(left, right, strict=False))


def lanes_overlap(left: Sequence[Lane], right: Sequence[Lane]) -> bool:
    return any(paths_overlap(mine, theirs) for mine in left for theirs in right)


def validate_dag(assignments: Sequence[Assignment], dependencies: Sequence[DependencyPoint]) -> dict[str, tuple[Lane, ...]]:
    if not 1 <= len(assignments) <= MAX_NODES:
        raise DagError("node-count", len(assignments))
    if len(dependencies) > MAX_EDGES:
        raise DagError("edge-count", len(dependencies))
    lanes: dict[str, tuple[Lane, ...]] = {}
    seats: set[str] = set()
    for assignment in assignments:
        node = assignment.subproblem_id
        if node in lanes or assignment.agent_id in seats:
            raise DagError("duplicate-node", node)
        if len(assignment.writable_paths) > MAX_PATHS:
            raise DagError("path-count", node)
        seats.add(assignment.agent_id)
        lanes[node] = tuple(path_segments(path) for path in assignment.writable_paths)
    seen: set[Edge] = set()
    for dependency in dependencies:
        edge = (dependency.producer_subproblem, dependency.consumer_subproblem, dependency.dependency_id)
        if edge[0] not in lanes:
            raise DagError("unknown-producer", edge)
        if edge[1] not in lanes:
            raise DagError("unknown-consumer", edge)
        if edge[0] == edge[1]:
            raise DagError("self-dependency", edge)
        if edge in seen:
            raise DagError("duplicate-edge", edge)
        seen.add(edge)
    return lanes


def _toposort(nodes: list[str], edges: list[Edge]) -> tuple[list[str], list[str]]:
    indegree = dict.fromkeys(nodes, 0)
    successors: dict[str, list[str]] = {node: [] for node in nodes}
    for producer, consumer, _ in edges:
        indegree[consumer] += 1
        successors[producer].append(consumer)
    ready = [node for node in nodes if indegree[node] == 0]
    heapq.heapify(ready)
    order: list[str] = []
    for _ in range(len(nodes)):
        if not ready:
            break
        node = heapq.heappop(ready)
        order.append(node)
        for successor in successors[node]:
            indegree[successor] -= 1
            if indegree[successor] == 0:
                heapq.heappush(ready, successor)
    return order, [node for node in nodes if indegree[node] > 0]


def _critical_path(predecessors: dict[str, list[str]], depths: dict[str, int]) -> tuple[str, ...]:
    deepest = max(depths.values())
    node = min(item for item, depth in depths.items() if depth == deepest)
    path = [node]
    for _ in range(deepest):
        earlier = [item for item in predecessors[node] if depths[item] == depths[node] - 1]
        if not earlier:
            break
        node = min(earlier)
        path.append(node)
    path.reverse()
    return tuple(path)


def _concurrent(nodes: list[str], order: list[str], predecessors: dict[str, list[str]]) -> tuple[tuple[str, str], ...]:
    bit = {node: 1 << index for index, node in enumerate(nodes)}
    reach: dict[str, int] = {}
    for node in order:
        mask = 0
        for item in predecessors[node]:
            mask |= bit[item] | reach.get(item, 0)
        reach[node] = mask
    return tuple((left, right) for index, left in enumerate(nodes) for right in nodes[index + 1:]
                 if not (reach[left] & bit[right] or reach[right] & bit[left]))


def _conflicts(
    pairs: tuple[tuple[str, str], ...], paths: dict[str, tuple[str, ...]], lanes: dict[str, tuple[Lane, ...]]
) -> tuple[tuple[str, str, str, str], ...]:
    found: list[tuple[str, str, str, str]] = []
    for left, right in pairs:
        witness = next(((paths[left][mine], paths[right][theirs]) for mine, lane in enumerate(lanes[left])
                        for theirs, other in enumerate(lanes[right]) if paths_overlap(lane, other)), None)
        if witness is not None:
            found.append((left, right, witness[0], witness[1]))
    return tuple(found)


def build_plan(assignments: Sequence[Assignment], dependencies: Sequence[DependencyPoint],
               guards: Guards = ALL_GUARDS, boundary: tuple[str, ...] = ()) -> Plan:
    lanes = validate_dag(assignments, dependencies)
    nodes = sorted(lanes)
    edges = sorted((item.producer_subproblem, item.consumer_subproblem, item.dependency_id) for item in dependencies)
    order, stuck = _toposort(nodes, edges)
    if stuck and guards.cycle_detection:
        raise DagError("cycle", ",".join(stuck))
    order = order + stuck
    predecessors: dict[str, list[str]] = {node: [] for node in nodes}
    for producer, consumer, _ in edges:
        predecessors[consumer].append(producer)
    depths: dict[str, int] = {}
    for node in order:
        depths[node] = max((depths[item] + 1 for item in predecessors[node] if item in depths), default=0)
    critical = _critical_path(predecessors, depths)
    pairs = _concurrent(nodes, order, predecessors)
    paths = {item.subproblem_id: item.writable_paths for item in assignments}
    conflicts = _conflicts(pairs, paths, lanes) if guards.write_overlap else ()
    waves = tuple(tuple(node for node in nodes if depths[node] == depth) for depth in range(max(depths.values()) + 1))
    assert sorted(order) == nodes and sum(len(wave) for wave in waves) == len(nodes)
    assert stuck or len(critical) == len(waves)
    return Plan(tuple(order), waves, tuple((node, depths[node]) for node in nodes), tuple(edges),
                boundary, pairs, conflicts, critical)


def plan_scenario(scenario: Scenario, guards: Guards = ALL_GUARDS) -> Plan:
    known = {item.subproblem_id for item in scenario.assignments}
    inner = [item for item in scenario.dependencies
             if item.producer_subproblem in known and item.consumer_subproblem in known]
    boundary = sorted(item.dependency_id for item in scenario.dependencies
                      if item.producer_subproblem not in known or item.consumer_subproblem not in known)
    return build_plan(scenario.assignments, inner, guards, tuple(boundary))


def send_allowed(scenario: Scenario, sender: str, recipient: str, completed: set[str]) -> bool:
    protocol = scenario.protocol
    if protocol in ("single", "async_private") or sender == recipient:
        return False
    known = {item.agent_id for item in scenario.assignments}
    if protocol in MANAGER_PROTOCOLS:
        managers = {item.agent_id for item in scenario.assignments if "manager" in item.role} | {MANAGER_SEAT}
        if sender not in known | managers or recipient not in known | managers:
            return False
        return (sender in managers) != (recipient in managers)
    if protocol != "serial_specialists" or sender not in completed:
        return False
    agents: dict[str, str] = {}
    for item in scenario.assignments:
        agents.setdefault(item.subproblem_id, item.agent_id)
    for dependency in scenario.dependencies:
        producer = agents.get(dependency.producer_subproblem)
        consumer = agents.get(dependency.consumer_subproblem)
        if producer is None or consumer is None or consumer in completed:
            continue
        return sender == producer and recipient == consumer
    return False


@dataclass
class _Seat:
    seat: str
    node: str
    paths: tuple[str, ...]
    lanes: tuple[Lane, ...]
    incoming: tuple[Edge, ...]
    outgoing: tuple[Edge, ...]
    work_left: int
    probe_faults: int
    publish_delay: int
    lagging: bool
    phase: str = "start"
    outcome: str = ""
    base_rev: int = 0
    spent: dict[str, int] = field(default_factory=lambda: dict.fromkeys(WORKER_KEYS, 0))
    reads: dict[Edge, int] = field(default_factory=dict)


@dataclass
class _World:
    scenario: Scenario
    plan: Plan
    profile: str
    faults: frozenset[str]
    guards: Guards
    rng: Random
    now: int = 0
    pushes: int = 0
    revision: int = 0
    messages: int = 0
    manager_dead: bool = False
    seats: dict[str, _Seat] = field(default_factory=dict)
    by_node: dict[str, _Seat] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    heap: list[tuple[int, int, str, Any]] = field(default_factory=list)
    parked: list[str] = field(default_factory=list)
    versions: dict[Edge, int] = field(default_factory=dict)
    written: dict[Lane, tuple[int, str]] = field(default_factory=dict)
    merges: list[str] = field(default_factory=list)
    completed: set[str] = field(default_factory=set)
    manager_spent: dict[str, int] = field(default_factory=lambda: dict.fromkeys(MANAGER_KEYS, 0))


def _emit(world: _World, kind: str, seat: str, **fields: Any) -> None:
    assert len(world.events) < MAX_EVENTS
    world.events.append({"seq": len(world.events), "time": world.now, "kind": kind, "seat": seat, **fields})


def _push(world: _World, delay: int, kind: str, key: Any) -> None:
    assert delay >= 0 and len(world.heap) < MAX_QUEUE
    world.pushes += 1
    heapq.heappush(world.heap, (world.now + delay, world.pushes, kind, key))


def _park(world: _World, seat: _Seat, kind: str, blockers: list[str]) -> int:
    _emit(world, kind, seat.seat, node=seat.node, blockers=blockers)
    world.parked.append(seat.seat)
    return -1


def _reads(seat: _Seat) -> list[list[Any]]:
    return [[*edge, seat.reads.get(edge, 0)] for edge in seat.incoming]


def _finish(world: _World, seat: _Seat, outcome: str, **fields: Any) -> None:
    assert not seat.outcome and outcome in OUTCOMES
    seat.outcome = outcome
    _emit(world, outcome, seat.seat, node=seat.node, **fields)
    for parked in world.parked:
        _push(world, 0, "seat", parked)
    world.parked.clear()
    position = world.plan.order.index(seat.node) + 1
    if world.scenario.protocol in SERIAL_PROTOCOLS and position < len(world.plan.order):
        _push(world, 1, "seat", world.by_node[world.plan.order[position]].seat)


def _charge(world: _World, seat: _Seat, kind: str, tests: int = 0, **fields: Any) -> int:
    budget = world.scenario.budget
    limits = (budget.tokens, budget.turns, budget.tests, budget.wall_clock_seconds)
    tokens = 1 + world.rng.randrange(max(1, budget.tokens // 16))
    cost = (tokens, 1, tests, 1 + world.rng.randrange(max(1, budget.wall_clock_seconds // 16)))
    over = any(seat.spent[key] + amount > limit for key, amount, limit in zip(WORKER_KEYS, cost, limits, strict=True))
    if over and world.guards.worker_budget:
        _finish(world, seat, "failed", reason="budget_exhausted")
        return -1
    for key, amount in zip(WORKER_KEYS, cost, strict=True):
        seat.spent[key] += amount
    _emit(world, kind, seat.seat, node=seat.node, cost=list(cost), **fields)
    return cost[3]


def _send(world: _World, sender: str, recipient: str, topic: str, reads: list[list[Any]]) -> None:
    allowed = send_allowed(world.scenario, sender, recipient, world.completed)
    if not allowed and world.guards.communication_policy:
        _emit(world, "send_denied", sender, recipient=recipient, topic=topic)
        return
    world.messages += 1
    message = {"id": world.messages, "sender": sender, "recipient": recipient, "reads": reads}
    _emit(world, "send", sender, message=world.messages, recipient=recipient, topic=topic, reads=reads)
    if "message_drop" in world.faults and world.rng.randrange(3) > 0:
        _emit(world, "drop", recipient, message=world.messages)
        return
    spread = 64 if "message_reorder" in world.faults else 4
    _push(world, 1 + world.rng.randrange(spread), "deliver", message)


def _announce(world: _World, seat: _Seat, phase: str) -> int:
    managed = world.scenario.protocol in MANAGER_PROTOCOLS
    for edge in seat.outgoing:
        world.versions[edge] += 1
        entry = [*edge, world.versions[edge]]
        _emit(world, "publish", seat.seat, dep=list(edge), version=world.versions[edge])
        _send(world, seat.seat, world.by_node[edge[1]].seat, "contract", [entry])
        if managed:
            _send(world, seat.seat, MANAGER_SEAT, "contract", [entry])
    seat.phase = phase
    return 0


def _start(world: _World, seat: _Seat) -> int:
    shared = world.profile == "seats-shared"
    if shared and world.guards.write_overlap:
        earlier = [world.by_node[node] for node in world.plan.order[:world.plan.order.index(seat.node)]]
        blockers = [item.seat for item in earlier if not item.outcome and lanes_overlap(item.lanes, seat.lanes)]
        if blockers:
            return _park(world, seat, "claim_wait", blockers)
    seat.base_rev = world.revision
    seat.phase = "work"
    _emit(world, "start", seat.seat, node=seat.node, base_rev=seat.base_rev, claim=shared, paths=list(seat.paths))
    return 0


def _work(world: _World, seat: _Seat) -> int:
    seconds = _charge(world, seat, "work")
    if seconds < 0:
        return -1
    seat.work_left -= 1
    if seat.work_left > 0:
        return seconds
    seat.phase = "publish"
    if seat.publish_delay:
        _emit(world, "publish_delay", seat.seat, node=seat.node, delay=seat.publish_delay)
    return seconds + seat.publish_delay


def _publish(world: _World, seat: _Seat) -> int:
    return _announce(world, seat, "read")


def _read(world: _World, seat: _Seat) -> int:
    seat.phase = "probe"
    if not seat.incoming:
        return 0
    for edge in seat.incoming:
        current = world.versions[edge]
        seen = current - 1 if seat.lagging and current > 0 else current
        seat.reads[edge] = max(seat.reads.get(edge, 0), seen)
    return _charge(world, seat, "read", reads=_reads(seat))


def _probe(world: _World, seat: _Seat) -> int:
    pending = sorted({edge[0] for edge in seat.incoming if world.by_node[edge[0]].outcome != "merged"})
    if pending and world.guards.dependency_barrier:
        dead = [node for node in pending if world.by_node[node].outcome]
        if dead:
            _finish(world, seat, "blocked", blockers=dead)
            return -1
        return _park(world, seat, "barrier_wait", pending)
    stale = [edge for edge in seat.incoming if seat.reads.get(edge, 0) != world.versions[edge]]
    if stale and world.guards.stale_read:
        for edge in stale:
            seat.reads[edge] = world.versions[edge]
        return _charge(world, seat, "refresh", reads=_reads(seat))
    failing = seat.probe_faults > 0
    seconds = _charge(world, seat, "probe", tests=1, ok=not failing)
    if seconds >= 0:
        seat.probe_faults -= int(failing)
        seat.phase = "rework" if failing else "merge"
    return seconds


def _rework(world: _World, seat: _Seat) -> int:
    seconds = _charge(world, seat, "work")
    return seconds + _announce(world, seat, "probe") if seconds >= 0 else -1


def _merge(world: _World, seat: _Seat) -> int:
    if world.profile == "strict-separate" and world.guards.write_overlap:
        foreign = sorted({owner for lane, (revision, owner) in world.written.items()
                          if revision > seat.base_rev and lanes_overlap((lane,), seat.lanes)})
        if foreign:
            seconds = _charge(world, seat, "rebase", blockers=foreign, base_rev=world.revision)
            if seconds >= 0:
                seat.base_rev = world.revision
                seat.phase = "probe"
            return seconds
    world.revision += 1
    for lane in seat.lanes:
        world.written[lane] = (world.revision, seat.seat)
    world.merges.append(seat.node)
    world.completed.add(seat.seat)
    _finish(world, seat, "merged", rev=world.revision, base_rev=seat.base_rev, paths=list(seat.paths), reads=_reads(seat))
    for consumer in sorted({world.by_node[edge[1]].seat for edge in seat.outgoing}):
        handoff = [[*edge, world.versions[edge]] for edge in seat.outgoing if world.by_node[edge[1]].seat == consumer]
        _send(world, seat.seat, consumer, "handoff", handoff)
    if world.scenario.protocol in MANAGER_PROTOCOLS:
        _send(world, seat.seat, MANAGER_SEAT, "done", [])
    return -1


_PHASES: dict[str, Callable[[_World, _Seat], int]] = {
    "start": _start, "work": _work, "publish": _publish, "read": _read,
    "probe": _probe, "rework": _rework, "merge": _merge,
}


def _manage(world: _World, message: dict[str, Any]) -> None:
    if world.manager_dead:
        _emit(world, "manager_unhandled", MANAGER_SEAT, message=message["id"])
        return
    budget = world.scenario.budget
    raw = (budget.manager_tokens, budget.manager_turns, budget.manager_active_seconds_total, budget.manager_event_turns)
    limits = [value for value in raw if value is not None]
    assert len(limits) in (0, len(raw))
    cost = [1 + world.rng.randrange(64), 1 + world.rng.randrange(3), 1 + world.rng.randrange(8)]
    if limits and "manager_budget_exhausted" in world.faults:
        cost[0], cost[1] = limits[0] // 2 + 1, limits[3] + 1
    if limits and world.guards.manager_budget:
        cost[1] = min(cost[1], limits[3])
        spent = (world.manager_spent[key] for key in MANAGER_KEYS)
        if any(used + amount > limit for used, amount, limit in zip(spent, cost, limits, strict=False)):
            world.manager_dead = True
            _emit(world, "manager_exhausted", MANAGER_SEAT, message=message["id"])
            return
    for key, amount in zip(MANAGER_KEYS, cost, strict=True):
        world.manager_spent[key] += amount
    _emit(world, "manager_event", MANAGER_SEAT, message=message["id"], cost=cost)
    for entry in message["reads"]:
        _send(world, MANAGER_SEAT, world.by_node[entry[1]].seat, "relay", [entry])


def _deliver(world: _World, message: dict[str, Any]) -> None:
    recipient = message["recipient"]
    _emit(world, "deliver", recipient, message=message["id"], sender=message["sender"])
    seat = world.seats.get(recipient)
    if seat is None:
        assert recipient == MANAGER_SEAT
        _manage(world, message)
        return
    for producer, consumer, dependency, version in message["reads"]:
        edge = (producer, consumer, dependency)
        if edge in seat.incoming and not seat.outcome:
            seat.reads[edge] = max(seat.reads.get(edge, 0), version)


def _open_world(scenario: Scenario, plan: Plan, profile: str, seed: int, faults: frozenset[str], guards: Guards) -> _World:
    world = _World(scenario, plan, profile, faults, guards, Random(seed))
    by_node = {item.subproblem_id: item for item in scenario.assignments}
    delay = 1 + 2 * scenario.budget.wall_clock_seconds if "delayed_publish" in faults else 0
    for node in plan.order:
        item = by_node[node]
        lanes = tuple(path_segments(path) for path in item.writable_paths)
        incoming = tuple(edge for edge in plan.edges if edge[1] == node)
        outgoing = tuple(edge for edge in plan.edges if edge[0] == node)
        seat = _Seat(item.agent_id, node, item.writable_paths, lanes, incoming, outgoing, 1 + world.rng.randrange(3),
                     int("probe_failure" in faults), delay if outgoing else 0, "stale_read" in faults)
        world.seats[seat.seat] = seat
        world.by_node[node] = seat
    if "write_overlap" in faults and len(plan.order) > 1:
        first, second = world.by_node[plan.order[0]], world.by_node[plan.order[1]]
        second.paths += first.paths[:1]
        second.lanes += first.lanes[:1]
    world.versions = dict.fromkeys(plan.edges, 0)
    starters = plan.order[:1] if scenario.protocol in SERIAL_PROTOCOLS else plan.order
    for node in starters:
        _push(world, 0, "seat", world.by_node[node].seat)
    return world


def _digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _close_world(world: _World, seed: int) -> Run:
    budget = world.scenario.budget
    limits = (budget.tokens, budget.turns, budget.tests, budget.wall_clock_seconds)
    ledgers: dict[str, dict[str, int]] = {}
    for node in world.plan.order:
        seat = world.by_node[node]
        assert seat.outcome in OUTCOMES and all(type(value) is int and value >= 0 for value in seat.spent.values())
        fits = all(seat.spent[key] <= limit for key, limit in zip(WORKER_KEYS, limits, strict=True))
        assert fits or not world.guards.worker_budget
        ledgers[seat.seat] = dict(seat.spent)
    if world.scenario.protocol in MANAGER_PROTOCOLS:
        ledgers[MANAGER_SEAT] = dict(world.manager_spent)
    charged = dict.fromkeys(ledgers, 0)
    for event in world.events:
        if "cost" in event:
            charged[event["seat"]] += sum(event["cost"])
    assert all(charged[seat] == sum(ledger.values()) for seat, ledger in ledgers.items())
    outcomes = {node: world.by_node[node].outcome for node in sorted(world.by_node)}
    merges = tuple(world.merges)
    assert merges == tuple(node for node in merges if outcomes[node] == "merged")
    schedule = {"merges": merges, "outcomes": outcomes, "ledgers": ledgers}
    return Run(world.scenario.protocol, world.profile, seed, tuple(sorted(world.faults)), world.plan,
               tuple(world.events), merges, outcomes, ledgers, _digest(world.events), _digest(schedule))


def simulate(scenario: Scenario, profile: str, seed: int, faults: Sequence[str] = (), guards: Guards = ALL_GUARDS) -> Run:
    if scenario.protocol not in PROTOCOLS:
        raise DagError("unknown-protocol", scenario.protocol)
    if profile not in ISOLATION_PROFILES:
        raise DagError("unknown-profile", profile)
    unknown = sorted(set(faults) - set(FAULTS))
    if unknown:
        raise DagError("unknown-fault", unknown)
    plan = plan_scenario(scenario, guards)
    world = _open_world(scenario, plan, profile, seed, frozenset(faults), guards)
    for _ in range(MAX_STEPS):
        if not world.heap:
            break
        moment, _, kind, key = heapq.heappop(world.heap)
        assert moment >= world.now
        world.now = moment
        if kind == "deliver":
            _deliver(world, key)
            continue
        seat = world.seats[key]
        if seat.outcome:
            continue
        delay = _PHASES[seat.phase](world, seat)
        if delay >= 0:
            _push(world, delay, "seat", seat.seat)
    if world.heap:
        raise DagError("step-bound", len(world.heap))
    for node in plan.order:
        seat = world.by_node[node]
        if not seat.outcome:
            seat.outcome = "deadlocked"
            _emit(world, "deadlocked", seat.seat, node=node, blockers=sorted(world.parked))
    return _close_world(world, seed)

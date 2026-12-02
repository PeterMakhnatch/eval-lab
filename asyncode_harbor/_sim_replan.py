from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Collection, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from random import Random
from typing import TYPE_CHECKING, Any

from . import replan as rp
from .dag import MAX_EDGES, MAX_NODES, MAX_PATHS, DagError
from .replan import ESCALATE, REPLANNED, NodeSpec, ReplanBudget, ReplanWorld, SeatSpec
from .schema import Task

if TYPE_CHECKING:
    from .sim import _Report

_WALKS = 40
_MUTANT_WALKS = 12
_TIGHTEN_ROUNDS = 32
_MAX_WALK_NODES = 10
_MAX_STEPS = 600
_REPLAY_TIMEOUT_SECONDS = 60
_BASE = "0" * 40
_CAPS = ("py", "sql", "ui")
_PATHS = ("src/", "src/api/", "src/api/routes.py", "src/core", "src/core/db.py", "docs/", "docs/guide.md",
          "tests/a.py", "tests/b.py", "web/app.js")
_FAULT_WEIGHTS = (4, 5, 5, 3, 1)
_MUTANTS = (("lease_release", "orphaned-lease"), ("exact_closure", "completed-lost"), ("circuit_breaker", "rollback-bound"))
_TRIPS = (
    ("worker-budget", (5, 5), (("budget_exhaust", "a", ""),)),
    ("replan-budget", (1, 5), (("probe_failure", "a", ""), ("stale_branch", "a", ""))),
    ("replan-budget", (0, 5), (("seat_crash", "s2", ""),)),
    ("node-rollback-budget", (5, 1), (("probe_failure", "a", ""), ("stale_branch", "a", ""))),
    ("node-rollback-budget", (5, 0), (("stale_branch", "a", ""),)),
    ("no-capable-seat", (5, 5), (("capability_drop", "s1", "py"), ("seat_crash", "s2", ""))),
)
_REPLAY = "import sys\nfrom asyncode_harbor._sim_replan import walk_digest\nprint(walk_digest(int(sys.argv[1])))\n"


@dataclass
class _Shadow:
    requires: dict[str, set[str]]
    writes: dict[str, tuple[str, ...]]
    preds: dict[str, set[str]]
    edges: list[tuple[str, str]]
    caps: dict[str, set[str]]
    budget: ReplanBudget
    down: set[str] = field(default_factory=set)
    done: set[str] = field(default_factory=set)
    running: dict[str, int] = field(default_factory=dict)
    heads: dict[str, str] = field(default_factory=dict)
    checkpoints: dict[str, str] = field(default_factory=dict)
    rollbacks: dict[str, int] = field(default_factory=dict)
    memo: dict[tuple[Any, ...], str] = field(default_factory=dict)
    open: set[int] = field(default_factory=set)
    replans: int = 0
    seen: int = 0
    last: rp.Entry | None = None
    reason: str = ""


@dataclass
class _Trace:
    found: set[str] = field(default_factory=set)
    seen: set[str] = field(default_factory=set)
    reason: str = ""
    faults: int = 0
    finished: bool = False
    digest: str = ""


def _sha(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


def _flag(found: set[str], bad: object, name: str) -> None:
    if bad:
        found.add(name)


def _overlap(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _collide(left: Sequence[str], right: Sequence[str]) -> bool:
    return any(_overlap(mine, theirs) for mine in left for theirs in right)


def _reach(edges: Sequence[tuple[str, str]], roots: set[str]) -> set[str]:
    seen = set(roots)
    for _ in range(len(edges) + 1):
        seen |= {consumer for producer, consumer in edges if producer in seen}
    return seen


def _code(call: Callable[..., object], *args: Any) -> str:
    try:
        call(*args)
    except DagError as error:
        return error.code
    except Exception as error:
        return type(error).__name__
    return "accepted"


def _seat_free(shadow: _Shadow, node: str, busy: Collection[str]) -> bool:
    return any(seat not in busy and seat not in shadow.down and held >= shadow.requires[node]
               for seat, held in shadow.caps.items())


def _placed(world: ReplanWorld) -> dict[str, str]:
    return {lane.node: lane.seat for lane in world.lanes.values() if lane.status == "running"}


def _audit_ledger(world: ReplanWorld, shadow: _Shadow) -> set[str]:
    found, ledger = set[str](), world.ledger
    if not shadow.seen <= len(ledger) <= rp.MAX_LEDGER or (shadow.seen and ledger[shadow.seen - 1] is not shadow.last):
        return {"ledger-rewritten"}
    for entry in ledger[shadow.seen:]:
        _flag(found, entry.seq != shadow.seen, "ledger-sequence")
        shadow.seen += 1
        if entry.kind == "lease":
            shadow.open.add(entry.lease)
        elif entry.kind in ("complete", "release"):
            _flag(found, entry.lease not in shadow.open, "ledger-lease-drift")
            shadow.open.discard(entry.lease)
    shadow.last = ledger[-1]
    return found


def _audit_leases(world: ReplanWorld, shadow: _Shadow) -> set[str]:
    found, held = set[str](), sorted(world.leases.items())
    _flag(found, len({item.seat for _, item in held}) != len(held), "seat-double-booked")
    _flag(found, len(shadow.running) != len(held) or shadow.open != set(world.leases), "orphaned-lease")
    for index, (lease, item) in enumerate(held):
        lane = world.lanes[item.node]
        owned = lane.status == "running" and (lane.lease, lane.seat) == (lease, item.seat)
        _flag(found, not owned or shadow.running.get(item.node) != lease, "orphaned-lease")
        capable = item.seat not in shadow.down and shadow.caps[item.seat] >= shadow.requires[item.node]
        _flag(found, not capable, "capability-violated")
        clash = any(_collide(shadow.writes[item.node], shadow.writes[other.node]) for _, other in held[index + 1:])
        _flag(found, clash, "write-overlap")
    return found


def _audit_lanes(world: ReplanWorld, shadow: _Shadow) -> set[str]:
    found: set[str] = set()
    for node, lane in world.lanes.items():
        status = lane.status
        _flag(found, status not in rp.STATUSES or (status == "quarantined" and world.escalation is None), "status-invalid")
        if (status == "completed") != (node in shadow.done):
            found.add("completed-lost" if node in shadow.done else "completed-forged")
        _flag(found, (status == "running") != (node in shadow.running), "running-drift")
        _flag(found, status in ("running", "completed") and not shadow.preds[node] <= shadow.done, "dependency-barrier")
        if (lane.head_sha, lane.checkpoint_sha) != (shadow.heads.get(node, ""), shadow.checkpoints.get(node, "")):
            found.add("checkpoint-restore" if status in ("rolled_back", "quarantined") else "head-drift")
        _flag(found, lane.rollbacks != shadow.rollbacks.get(node, 0), "rollback-count-drift")
        loose = any(not any(path == kept or path.startswith(kept + "/") for kept in lane.claimed)
                    for path in shadow.writes[node])
        _flag(found, loose if status == "running" else bool(lane.claimed or lane.lease), "claim-drift")
    return found


def _audit_escalation(world: ReplanWorld, shadow: _Shadow) -> set[str]:
    found: set[str] = set()
    escalation = world.escalation
    assert escalation is not None
    text, digest = escalation.snapshot, escalation.digest
    ledger = json.loads(text)["ledger"]
    _flag(found, {hashlib.sha256(text.encode("utf-8")).hexdigest(), rp.replan_digest(world)} != {digest}, "escalation-digest")
    tail = len(ledger) == len(world.ledger) and ledger[-1][1] == "escalate" and ledger[-1][5] == escalation.reason
    _flag(found, not tail, "escalation-provenance")
    _flag(found, escalation.action != ESCALATE or escalation.reason != shadow.reason, "escalation-reason")
    quarantined = {node for node, lane in world.lanes.items() if lane.status == "quarantined"}
    _flag(found, quarantined != set(escalation.nodes) or quarantined & shadow.done, "quarantine-set")
    _flag(found, world.leases or _placed(world), "orphaned-lease")
    node = min(world.lanes)
    codes = {_code(rp.fault, world, "probe_failure", node), _code(rp.complete, world, node, 1),
             _code(rp.advance, world, node, 1, _BASE), _code(rp.fault, world, "seat_crash", min(shadow.caps))}
    _flag(found, codes != {"escalated"} or rp.replan_digest(world) != digest, "escalation-not-frozen")
    return found


def _audit_bounds(world: ReplanWorld, shadow: _Shadow) -> set[str]:
    found, budget = set[str](), shadow.budget
    over = shadow.replans > budget.max_replans or any(count > budget.max_node_rollbacks for count in shadow.rollbacks.values())
    _flag(found, (over and world.escalation is None) or world.replans != shadow.replans, "rollback-bound")
    _flag(found, bool(shadow.reason) != (world.escalation is not None), "breaker-wrong")
    if world.escalation is not None:
        return found | _audit_escalation(world, shadow)
    busy = {item.seat for item in world.leases.values()}
    active = [path for item in world.leases.values() for path in shadow.writes[item.node]]
    ready = [node for node in shadow.preds
             if node not in shadow.done and node not in shadow.running and shadow.preds[node] <= shadow.done]
    idle = any(_seat_free(shadow, node, busy) and not _collide(shadow.writes[node], active) for node in ready)
    _flag(found, idle, "idle-ready-node")
    _flag(found, not world.leases and len(shadow.done) < len(shadow.preds), "stalled")
    return found


def _audit(world: ReplanWorld, shadow: _Shadow) -> set[str]:
    return _audit_ledger(world, shadow) | _audit_leases(world, shadow) | _audit_lanes(world, shadow) | _audit_bounds(world, shadow)


def _grant(world: ReplanWorld, shadow: _Shadow, found: set[str], granted: Sequence[int]) -> None:
    for lease in granted:
        item = world.leases.get(lease)
        if item is None or item.node in shadow.running or item.node in shadow.done:
            found.add("grant-invalid")
            continue
        lane = world.lanes[item.node]
        parents = sorted((producer, shadow.heads.get(producer, "")) for producer in shadow.preds[item.node])
        known = shadow.memo.setdefault((item.node, *parents), lane.checkpoint_sha)
        stable = known == lane.checkpoint_sha == lane.head_sha and list(shadow.memo.values()).count(known) == 1
        _flag(found, not stable, "checkpoint-unstable")
        shadow.running[item.node] = lease
        shadow.checkpoints[item.node] = shadow.heads[item.node] = lane.checkpoint_sha


def _check_compensation(entries: Sequence[rp.Entry], kind: str, before: dict[str, str], shadow: _Shadow,
                        undone: set[str], halted: set[str], released: set[int], found: set[str]) -> None:
    rollbacks = [entry for entry in entries if entry.kind == "rollback"]
    freed = sorted(entry.lease for entry in entries if entry.kind == "release")
    _flag(found, not entries or (entries[0].kind, entries[0].cause) != ("fault", kind), "ledger-fault-missing")
    exact = sorted(entry.node for entry in rollbacks) == sorted(undone) and freed == sorted(released)
    _flag(found, not exact, "compensation-missing")
    for entry in rollbacks:
        cause = rp.BREAKER_CAUSE if entry.node in halted else kind
        restored = (entry.from_sha, entry.to_sha) == (before.get(entry.node), shadow.checkpoints.get(entry.node))
        _flag(found, entry.cause != cause or not restored, "checkpoint-restore")


def _expected_reason(shadow: _Shadow, kind: str, rolled: set[str]) -> str:
    budget = shadow.budget
    if kind == "budget_exhaust":
        return "worker-budget"
    if any(shadow.rollbacks[node] > budget.max_node_rollbacks for node in rolled):
        return "node-rollback-budget"
    if shadow.replans > budget.max_replans:
        return "replan-budget"
    stranded = any(node not in shadow.done and not _seat_free(shadow, node, ()) for node in shadow.preds)
    return "no-capable-seat" if stranded else ""


def _inject(world: ReplanWorld, shadow: _Shadow, found: set[str], kind: str, target: str, capability: str) -> None:
    on_seat = {node for node, lease in shadow.running.items() if world.leases[lease].seat == target}
    before, mark = dict(shadow.heads), len(world.ledger)
    outcome = rp.fault(world, kind, target, capability)
    roots = {target}
    if kind == "seat_crash":
        shadow.down.add(target)
        roots = on_seat
    elif kind == "capability_drop":
        shadow.caps[target].discard(capability)
        roots = {node for node in on_seat if capability in shadow.requires[node]}
    closure = _reach(shadow.edges, roots)
    rolled = {node for node in closure if node in shadow.running or node in shadow.done}
    released = {shadow.running[node] for node in closure if node in shadow.running}
    _flag(found, set(outcome.roots) != roots or (outcome.fault, outcome.target) != (kind, target), "roots-wrong")
    _flag(found, set(outcome.impacted) != closure or len(outcome.impacted) != len(closure), "closure-inexact")
    _flag(found, set(outcome.rolled_back) != rolled or set(outcome.released) != released, "rollback-set")
    _flag(found, set(outcome.completed_preserved) != shadow.done - closure, "preserved-wrong")
    shadow.replans += 1
    shadow.done -= closure
    for node in rolled:
        shadow.rollbacks[node] = shadow.rollbacks.get(node, 0) + 1
        shadow.heads[node] = shadow.checkpoints[node]
        shadow.running.pop(node, None)
    shadow.reason = _expected_reason(shadow, kind, rolled)
    halted = set(shadow.running) if shadow.reason else set()
    for node in halted:
        released.add(shadow.running.pop(node))
        shadow.heads[node] = shadow.checkpoints[node]
    _flag(found, outcome.action != (ESCALATE if shadow.reason else REPLANNED), "breaker-wrong")
    _check_compensation(world.ledger[mark:], kind, before, shadow, rolled | halted, halted, released, found)
    _grant(world, shadow, found, outcome.granted)


def _random_inputs(rng: Random, storm: bool) -> tuple[list[NodeSpec], list[tuple[str, str]], list[SeatSpec], ReplanBudget, str]:
    count = 3 + rng.randrange(_MAX_WALK_NODES - 2)
    names = rng.sample([f"n{index:02d}" for index in range(count)], count)
    nodes = [NodeSpec(name, tuple(rng.sample(_CAPS, rng.randrange(3))), tuple(rng.sample(_PATHS, rng.randrange(4))))
             for name in names]
    edges = [(names[left], names[right]) for right in range(count) for left in range(right) if rng.random() < 0.3]
    seats = [SeatSpec(f"s{index}", tuple(rng.sample(_CAPS, 1 + rng.randrange(3)))) for index in range(1 + rng.randrange(4))]
    seats.insert(rng.randrange(len(seats) + 1), SeatSpec("s9", _CAPS))
    budget = ReplanBudget(1 + rng.randrange(2 if storm else 10), 1 + rng.randrange(1 if storm else 3))
    return nodes, edges, seats, budget, _sha("base", rng.getrandbits(64))


def _target(shadow: _Shadow, rng: Random, kind: str) -> tuple[str, str]:
    up = sorted(set(shadow.caps) - shadow.down)
    if kind == "seat_crash":
        return rng.choice(up), ""
    if kind == "capability_drop":
        seat = rng.choice([item for item in up if shadow.caps[item]] or [""])
        return seat, rng.choice(sorted(shadow.caps[seat])) if seat else ""
    narrow = kind == "budget_exhaust" or rng.random() < 0.5
    return rng.choice(sorted(shadow.running) if narrow else sorted(shadow.done | set(shadow.running))), ""


def _walk(seed: int, guards: rp.ReplanGuards = rp.ALL_REPLAN_GUARDS, storm: bool = False, featured: str = "") -> _Trace:
    rng = Random(seed)
    nodes, edges, seats, budget, base = _random_inputs(rng, storm)
    frozen = deepcopy((nodes, edges, seats))
    world = rp.open_replan(nodes, edges, seats, budget, base, guards)
    trace = _Trace()
    shadow = _Shadow({item.node: set(item.requires) for item in nodes},
                     {item.node: tuple(path.rstrip("/") for path in item.writes) for item in nodes},
                     {item.node: {producer for producer, consumer in edges if consumer == item.node} for item in nodes},
                     list(edges), {item.seat: set(item.capabilities) for item in seats}, budget)
    _grant(world, shadow, trace.found, sorted(world.leases))
    for step in range(_MAX_STEPS):
        trace.found |= _audit(world, shadow)
        trace.seen |= {lane.status for lane in world.lanes.values()}
        if trace.found or world.escalation is not None or len(shadow.done) == len(nodes):
            break
        roll = rng.random()
        kind = featured if step == 0 else ""
        if not kind and step >= 2 * int(storm) and roll < (0.6 if storm else 0.25):
            kind = rng.choices(rp.REPLAN_FAULTS, _FAULT_WEIGHTS)[0]
        target, capability = _target(shadow, rng, kind) if kind else ("", "")
        node = rng.choice(sorted(shadow.running))
        if target:
            trace.seen.add(kind)
            _inject(world, shadow, trace.found, kind, target, capability)
        elif roll > 0.8:
            shadow.heads[node] = _sha(seed, step)
            rp.advance(world, node, shadow.running[node], shadow.heads[node])
        else:
            granted = rp.complete(world, node, shadow.running.pop(node))
            shadow.done.add(node)
            _grant(world, shadow, trace.found, granted)
    else:
        trace.found.add("walk-unbounded")
    _flag(trace.found, (nodes, edges, seats) != frozen, "input-mutated")
    trace.reason = world.escalation.reason if world.escalation is not None else ""
    trace.faults, trace.finished, trace.digest = world.replans, len(shadow.done) == len(nodes), rp.replan_digest(world)
    return trace


def walk_digest(seed: int) -> str:
    return _walk(seed).digest


def _check_scripted(report: _Report) -> None:
    nodes = [NodeSpec("a", ("py",), ("src/a/",)), NodeSpec("b", ("py",), ("src/b/",)), NodeSpec("c", ("sql",), ("db/",)),
             NodeSpec("d", ("py",), ("src/d/",)), NodeSpec("e", ("ui",), ("web/",)), NodeSpec("f", ("ui",), ("web/app.js",))]
    seats = [SeatSpec("s4", _CAPS), SeatSpec("s2", ("py", "sql")), SeatSpec("s1", ("py",)), SeatSpec("s3", ("ui",))]
    world = rp.open_replan(nodes, [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")], seats, ReplanBudget(6, 2), _BASE)
    lanes = world.lanes
    report.check(_placed(world) == {"a": "s1", "e": "s3"}, "replan-script-tightest-seat-and-claim-deferral", _placed(world))
    first = lanes["a"].checkpoint_sha
    rp.complete(world, "a", lanes["a"].lease)
    rp.complete(world, "e", lanes["e"].lease)
    report.check(_placed(world) == {"b": "s1", "c": "s2", "f": "s3"}, "replan-script-second-wave", _placed(world))
    rp.complete(world, "b", lanes["b"].lease)
    rp.advance(world, "c", lanes["c"].lease, _sha("c", 1))
    kept, lease_c, lease_f, base_c = lanes["e"].head_sha, lanes["c"].lease, lanes["f"].lease, lanes["c"].checkpoint_sha
    outcome = rp.fault(world, "probe_failure", "a")
    exact = (outcome.roots, outcome.impacted, outcome.rolled_back, outcome.released, outcome.completed_preserved)
    wanted = (("a",), ("a", "b", "c", "d"), ("a", "b", "c"), (lease_c,), ("e",))
    report.check(exact == wanted and outcome.action == REPLANNED, "replan-script-exact-closure", outcome)
    intact = lanes["e"].status == "completed" and lanes["e"].head_sha == kept and lanes["f"].lease == lease_f
    report.check(intact, "replan-script-independent-branches-intact", (lanes["e"], lanes["f"]))
    restored = lanes["c"].head_sha == base_c == lanes["c"].checkpoint_sha and lanes["a"].checkpoint_sha == first
    report.check(restored and _placed(world) == {"a": "s1", "f": "s3"}, "replan-script-exact-checkpoint-restore", lanes["c"])
    entry = next(item for item in world.ledger if item.kind == "rollback" and item.node == "c")
    undo = (entry.from_sha, entry.to_sha, entry.lease, entry.cause) == (_sha("c", 1), base_c, lease_c, "probe_failure")
    report.check(undo, "replan-script-compensating-event", entry)
    stale = lanes["a"].lease
    crash = rp.fault(world, "seat_crash", "s1")
    moved = crash.roots == ("a",) and len(crash.granted) == 1 and _placed(world) == {"a": "s2", "f": "s3"}
    report.check(moved, "replan-script-reassigns-to-healthy-capable-seat", (crash, _placed(world)))
    fenced = [_code(rp.complete, world, "a", stale), _code(rp.complete, world, "c", lease_c)]
    report.check(fenced == ["stale-lease"] * 2, "replan-script-fenced-leases", fenced)
    trip = rp.fault(world, "stale_branch", "a")
    escalation = world.escalation
    halted = (trip.action == ESCALATE and escalation is not None and escalation.reason == "node-rollback-budget"
              and escalation.nodes == ("a",) and not world.leases and lanes["a"].status == "quarantined"
              and lanes["f"].status == "rolled_back" and lanes["e"].status == "completed")
    report.check(halted, "replan-script-breaker-trips-at-bound", (trip, {node: lane.status for node, lane in lanes.items()}))
    forged = {_code(setattr, world.ledger[0], name, "forged") for name in ("kind", "to_sha")}
    report.check(forged == {"FrozenInstanceError"} and world.ledger[0].kind == "lease", "replan-ledger-entries-immutable", forged)


def _check_trips(report: _Report, task: Task) -> None:
    for reason, limits, faults in _TRIPS:
        world = rp.open_replan([NodeSpec("a", ("py",), ("src",)), NodeSpec("b", ("py",), ("lib",))], [("a", "b")],
                               [SeatSpec("s1", ("py",)), SeatSpec("s2", ("py",))], ReplanBudget(*limits), _BASE)
        actions = [rp.fault(world, *item).action for item in faults]
        got = world.escalation.reason if world.escalation is not None else ""
        wanted = [REPLANNED] * (len(faults) - 1) + [ESCALATE]
        report.check(actions == wanted and got == reason, f"replan-trip-{reason}-exact", (limits, actions, got))
    if not report.check(task.fixture, "replan-fixture-task", task.task_id):
        return
    world = rp.open_replan(*rp.scenario_specs(task.scenario("caid_manager")), ReplanBudget(2, 2), _BASE)
    first, seat = world.order[0], world.lanes[world.order[0]].seat
    rp.complete(world, first, world.lanes[first].lease)
    stale = rp.fault(world, "stale_branch", first)
    replanned = stale.impacted == world.order and stale.action == REPLANNED and world.lanes[first].seat == seat
    report.check(replanned, "replan-fixture-stale-branch-replans", stale)
    lost = rp.fault(world, "seat_crash", seat)
    reason = world.escalation.reason if world.escalation is not None else ""
    report.check(lost.action == ESCALATE and reason == "no-capable-seat", "replan-fixture-sole-seat-loss-escalates", lost)


def _hostile_inputs() -> list[tuple[str, tuple[Any, ...]]]:
    make: Any = NodeSpec
    limit: Any = ReplanBudget
    a, b, seat = make("a", ("py",), ("src/a.py",)), make("b", (), ()), SeatSpec("s", ("py",))
    many = [make(f"n{index}", (), ()) for index in range(MAX_NODES + 1)]
    good: tuple[Any, ...] = ([a, b], [], [seat], limit(2, 2), _BASE)
    swaps: list[tuple[str, int, Any]] = [
        ("node-count", 0, []), ("node-count", 0, many), ("container-invalid", 0, None), ("container-invalid", 0, {"a": a}),
        ("node-invalid", 0, [None]), ("node-invalid", 0, [make(7, (), ())]), ("node-invalid", 0, [make("", (), ())]),
        ("node-invalid", 0, [make("x" * (rp.MAX_ID_CHARS + 1), (), ())]), ("node-invalid", 0, [make("a\nb", (), ())]),
        ("duplicate-node", 0, [a, a]), ("no-capable-seat", 0, [make("a", ("go",), ())]),
        ("path-count", 0, [make("a", (), tuple(f"p{index}" for index in range(MAX_PATHS + 1)))]),
        ("path-escaping", 0, [make("a", (), ("../x",))]), ("path-escaping", 0, [make("a", (), ("/etc/passwd",))]),
        ("path-invalid", 0, [make("a", (), (b"src",))]), ("container-invalid", 0, [make("a", (), "src")]),
        ("container-invalid", 0, [make("a", "py", ())]), ("capability-invalid", 0, [make("a", (None,), ())]),
        ("capability-count", 0, [make("a", tuple(f"c{index}" for index in range(rp.MAX_CAPABILITIES + 1)), ())]),
        ("edge-count", 1, [("a", "b")] * (MAX_EDGES + 1)), ("edge-invalid", 1, [("a",)]), ("edge-invalid", 1, ["ab"]),
        ("unknown-producer", 1, [("z", "a")]), ("unknown-producer", 1, [(["a"], "b")]),
        ("unknown-consumer", 1, [("a", "z")]), ("self-dependency", 1, [("a", "a")]),
        ("duplicate-edge", 1, [("a", "b"), ["a", "b"]]), ("cycle", 1, [("a", "b"), ("b", "a")]),
        ("seat-count", 2, []), ("seat-count", 2, [SeatSpec(f"s{index}", ()) for index in range(rp.MAX_SEATS + 1)]),
        ("seat-invalid", 2, ["s"]), ("duplicate-seat", 2, [seat, seat]), ("budget-invalid", 3, None),
        ("budget-invalid", 3, limit(-1, 1)), ("budget-invalid", 3, limit(True, 1)), ("budget-invalid", 3, limit(1.5, 1)),
        ("budget-invalid", 3, limit(rp.MAX_REPLANS + 1, 1)), ("budget-invalid", 3, limit(1, rp.MAX_NODE_ROLLBACKS + 1)),
        ("budget-invalid", 3, limit(10 ** 5000, 1)), ("sha-invalid", 4, "zz"), ("sha-invalid", 4, None),
        ("sha-invalid", 4, "A" * 40), ("sha-invalid", 4, "0" * 41),
    ]
    cases = [(code, good[:index] + (value,) + good[index + 1:]) for code, index, value in swaps]
    ring = [(f"n{index}", f"n{(index + 1) % 9}") for index in range(9)]
    cases.append(("cycle", (many[:9], ring, [SeatSpec("s", ())], limit(2, 2), _BASE)))
    return cases


def _check_hostile(report: _Report) -> None:
    for code, args in _hostile_inputs():
        frozen = deepcopy(args)
        got = _code(rp.open_replan, *args)
        report.check(got == code and args == frozen, f"replan-hostile-{code}-rejected", (code, got))
    world = rp.open_replan([NodeSpec("a", ("py",), ("src",)), NodeSpec("b", (), ("lib",))], [("a", "b")],
                           [SeatSpec("s1", ("py",)), SeatSpec("s2", ())], ReplanBudget(3, 3), _BASE)
    lease, before, closure = world.lanes["a"].lease, rp.replan_digest(world), rp.impacted_closure
    rows: list[tuple[str, Callable[..., object], tuple[Any, ...]]] = [
        ("fault-unknown", rp.fault, (world, "meteor", "a")), ("fault-unknown", rp.fault, (world, ["seat_crash"], "a")),
        ("target-unknown", rp.fault, (world, "seat_crash", "ghost")), ("target-unknown", rp.fault, (world, "probe_failure", 7)),
        ("target-unknown", rp.fault, (world, "stale_branch", "s1")), ("target-state", rp.fault, (world, "probe_failure", "b")),
        ("target-state", rp.fault, (world, "budget_exhaust", "b")), ("world-invalid", rp.fault, ({}, "seat_crash", "s1")),
        ("capability-unknown", rp.fault, (world, "capability_drop", "s1", "go")),
        ("capability-unknown", rp.fault, (world, "capability_drop", "s1", ["py"])),
        ("stale-lease", rp.complete, (world, "a", lease + 1)), ("stale-lease", rp.complete, (world, "a", True)),
        ("stale-lease", rp.complete, (world, "b", 0)), ("stale-lease", rp.advance, (world, "a", str(lease), _BASE)),
        ("target-unknown", rp.complete, (world, None, lease)), ("sha-invalid", rp.advance, (world, "a", lease, "g" * 40)),
        ("sha-invalid", rp.advance, (world, "a", lease, None)), ("target-unknown", closure, ({"a": ()}, ["z"])),
        ("unknown-consumer", closure, ({"a": ("z",)}, ["a"])), ("graph-invalid", closure, ([], ["a"])),
        ("container-invalid", closure, ({"a": ()}, "a")),
    ]
    for index, (code, call, args) in enumerate(rows):
        got = _code(call, *args)
        report.check(got == code, f"replan-rejects-{code}", (index, got))
    report.check(rp.replan_digest(world) == before, "replan-rejection-atomic", before)
    loop = closure({"a": ("b",), "b": ("a", "c"), "c": (), "d": ("a",)}, ["b"])
    report.check(loop == ("a", "b", "c"), "replan-closure-bounded-on-cyclic-graph", loop)
    for _ in range(rp.MAX_LEDGER + 1):
        if _code(rp.advance, world, "a", lease, _BASE) != "accepted":
            break
    size = len(world.ledger)
    refused = [_code(rp.advance, world, "a", lease, _BASE), _code(rp.fault, world, "probe_failure", "a"),
               _code(rp.complete, world, "a", lease)]
    bounded = refused == ["ledger-full"] * 3 and size == len(world.ledger) <= rp.MAX_LEDGER
    report.check(bounded, "replan-ledger-bounded", (refused, size))


def _check_tighten(report: _Report, rng: Random) -> None:
    cover = rp.tighten(["src/", "src/a.py", "docs/x", "src", "docs/x/", "srcs"])
    report.check(cover == ("docs/x", "src", "srcs"), "replan-tighten-minimal-cover", cover)
    for _ in range(_TIGHTEN_ROUNDS):
        paths = rng.choices(_PATHS, k=rng.randrange(7))
        kept = rp.tighten(paths)
        covered = all(any(_overlap(path.rstrip("/"), item) and len(item) <= len(path) for item in kept) for path in paths)
        tight = not any(_overlap(kept[left], kept[right]) for right in range(len(kept)) for left in range(right))
        subset = set(kept) <= {path.rstrip("/") for path in paths} and rp.tighten(kept) == kept
        report.check(covered and tight and subset, "replan-tighten-covers-without-overlap", (paths, kept))


def _check_replay(report: _Report, rng: Random) -> None:
    seed = rng.getrandbits(32)
    env = {**os.environ, "PYTHONHASHSEED": str(1 + rng.randrange(4096))}
    try:
        proc = subprocess.run([sys.executable, "-B", "-c", _REPLAY, str(seed)], capture_output=True, text=True, check=False,
                              env=env, cwd=Path(__file__).resolve().parent.parent, timeout=_REPLAY_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        report.check(False, "replan-replay-across-processes", f"{type(error).__name__}: {error}")
        return
    report.check(proc.returncode == 0 and proc.stdout.strip() == walk_digest(seed), "replan-replay-across-processes",
                 (seed, proc.returncode, proc.stdout[-200:], proc.stderr[-2000:]))


def _exercise_mutants(report: _Report, rng: Random) -> int:
    caught = 0
    for guard, wanted in _MUTANTS:
        mutant = replace(rp.ALL_REPLAN_GUARDS, **{guard: False})
        seen: set[str] = set()
        for _ in range(_MUTANT_WALKS):
            seed = rng.getrandbits(32)
            control = _walk(seed, storm=True).found
            report.check(not control, f"replan-mutant-{guard}-control-clean", (seed, sorted(control)))
            seen |= _walk(seed, mutant, storm=True).found
        caught += int(report.check(wanted in seen, f"replan-mutant-{guard}-caught", (wanted, sorted(seen))))
    named = {item.name for item in fields(rp.ReplanGuards)}
    report.check(named == {guard for guard, _ in _MUTANTS}, "replan-every-guard-has-mutant", sorted(named))
    return caught


def exercise_replan(report: _Report, task: Task, rng: Random) -> dict[str, int]:
    _check_tighten(report, rng)
    _check_scripted(report)
    _check_trips(report, task)
    _check_hostile(report)
    seen, digests = set[str](), set[str]()
    faults = recovered = escalated = 0
    for index in range(_WALKS):
        seed = rng.getrandbits(32)
        featured = rp.REPLAN_FAULTS[index] if index < len(rp.REPLAN_FAULTS) else ""
        trace = _walk(seed, featured=featured)
        report.check(not trace.found, "replan-walk-invariants-hold", (seed, sorted(trace.found)))
        report.check(trace.finished != bool(trace.reason), "replan-walk-ends-completed-or-escalated", (seed, trace.reason))
        report.check(_walk(seed, featured=featured).digest == trace.digest, "replan-walk-digest-deterministic", seed)
        seen |= trace.seen
        digests.add(trace.digest)
        faults += trace.faults
        recovered += int(trace.finished and trace.faults > 0)
        escalated += int(bool(trace.reason))
    report.check(seen == {*rp.REPLAN_FAULTS, *rp.STATUSES}, "replan-every-fault-and-status-observed", sorted(seen))
    report.check(recovered > 0 and escalated > 0, "replan-recovery-and-escalation-observed", (recovered, escalated))
    report.check(len(digests) == _WALKS, "replan-digests-vary-with-seed", len(digests))
    _check_replay(report, rng)
    caught = _exercise_mutants(report, rng)
    return {"replan_walks": _WALKS, "replan_faults": faults, "replan_mutants": len(_MUTANTS), "replan_mutants_caught": caught}

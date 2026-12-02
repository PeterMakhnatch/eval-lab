from __future__ import annotations

import heapq
import itertools
import math
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import partial
from types import MappingProxyType
from typing import Protocol

Value = int | float | str

MAX_SEATS = 64
MAX_ARTIFACTS = 256
MAX_EVENTS = 256
MAX_CHANNELS_PER_EVENT = 64
MAX_REPLAYS = 100_000
INTERVENTION_KINDS = ("drop_step", "replace_with_oracle", "quarantine_seat", "revert_artifact")
DATA_FLOW_KINDS = ("artifact", "message")
EDGE_KINDS = (*DATA_FLOW_KINDS, "overwrite")
SEAT_ROLES = ("target", "upstream", "downstream", "bystander")
INITIAL_VERSION = -1
_NO_STEPS: frozenset[int] = frozenset()
_NO_WRITES: frozenset[tuple[int, str]] = frozenset()


@dataclass(frozen=True)
class SeatEvent:
    step_id: str
    seat: str
    timestamp: float
    action: str = ""
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    receives: tuple[str, ...] = ()
    sends: tuple[str, ...] = ()
    pinned_reads: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CausalEdge:
    source: str
    target: str
    kind: str
    channel: str


@dataclass(frozen=True)
class Trace:
    seats: tuple[str, ...]
    artifacts: tuple[str, ...]
    events: tuple[SeatEvent, ...]


@dataclass(frozen=True)
class CausalGraph:
    seats: tuple[str, ...]
    artifacts: tuple[str, ...]
    events: tuple[SeatEvent, ...]
    edges: tuple[CausalEdge, ...]


@dataclass(frozen=True)
class Intervention:
    kind: str
    target: str
    step_id: str = ""


@dataclass(frozen=True)
class ReplayOutcome:
    intervention: Intervention
    factual_passed: bool
    counterfactual_passed: bool
    necessary: bool
    sufficient: bool
    artifacts: tuple[tuple[str, Value], ...]


@dataclass(frozen=True)
class BlameReport:
    failed: bool
    attributable: bool
    first_fault_step: str | None
    first_fault_seat: str | None
    step_responsibility: tuple[tuple[str, Fraction], ...]
    witnesses: tuple[tuple[str, tuple[str, ...]], ...]
    seat_responsibility: tuple[tuple[str, Fraction], ...]
    seat_blame: tuple[tuple[str, Fraction], ...]
    victim_seats: tuple[str, ...]


class WorldModel(Protocol):
    def initial(self, artifact: str) -> Value: ...

    def act(self, event: SeatEvent, inputs: Mapping[str, Value], oracle: bool) -> Mapping[str, Value]: ...

    def passes(self, artifacts: Mapping[str, Value]) -> bool: ...


@dataclass(frozen=True)
class _Plan:
    seats: tuple[str, ...]
    artifacts: tuple[str, ...]
    events: tuple[SeatEvent, ...]
    sources: tuple[tuple[tuple[str, int], ...], ...]
    previous: Mapping[tuple[int, str], int]
    final: Mapping[str, int]
    initial: Mapping[str, Value]


def _reject(condition: bool, message: str) -> None:
    if condition:
        raise ValueError(message)


def _require_not_bool(name: str, value: object) -> None:
    _reject(isinstance(value, bool), f"{name} must not be a bool")


def _require_timestamp(name: str, value: object) -> None:
    _require_not_bool(name, value)
    if not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be an int or a float")
    _reject(isinstance(value, float) and not math.isfinite(value), f"{name} must be finite")
    _reject(value < 0, f"{name} must not be negative")


def _require_value(name: str, value: object) -> Value:
    _require_not_bool(name, value)
    if isinstance(value, (str, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ValueError(f"{name} must be a str, an int, or a finite float")


def _require_count(name: str, value: object, upper: int) -> int:
    _require_not_bool(name, value)
    if not isinstance(value, int) or not 0 <= value <= upper:
        raise ValueError(f"{name} must be an int from 0 to {upper}")
    return value


def _require_names(name: str, values: object, upper: int) -> None:
    if not isinstance(values, tuple) or len(values) > upper:
        raise ValueError(f"{name} must be a tuple of at most {upper} names")
    for value in values:
        _reject(not isinstance(value, str) or not value, f"{name} must hold non-empty str names")
    _reject(len(set(values)) != len(values), f"{name} must not repeat a name")


def _require_pins(label: str, pins: object) -> None:
    if not isinstance(pins, tuple) or len(pins) > MAX_CHANNELS_PER_EVENT:
        raise ValueError(f"{label}: pinned_reads must be a tuple of at most {MAX_CHANNELS_PER_EVENT} pairs")
    for pin in pins:
        paired = isinstance(pin, tuple) and len(pin) == 2 and all(isinstance(part, str) and part for part in pin)
        _reject(not paired, f"{label}: a pinned read must be an (artifact, step_id) pair of non-empty str")


def _validate_event(event: SeatEvent, seats: frozenset[str], artifacts: frozenset[str]) -> None:
    _reject(not isinstance(event, SeatEvent), "trace.events must hold SeatEvent values")
    _reject(not isinstance(event.step_id, str) or not event.step_id, "step_id must be a non-empty str")
    label = f"step {event.step_id!r}"
    _reject(not isinstance(event.action, str), f"{label}: action must be a str")
    _reject(not isinstance(event.seat, str) or event.seat not in seats, f"{label}: unknown seat {event.seat!r}")
    _require_timestamp(f"{label}: timestamp", event.timestamp)
    channels = (("reads", event.reads), ("writes", event.writes), ("receives", event.receives), ("sends", event.sends))
    for name, values in channels:
        _require_names(f"{label}: {name}", values, MAX_CHANNELS_PER_EVENT)
    _require_pins(label, event.pinned_reads)
    read = (*event.reads, *(artifact for artifact, _ in event.pinned_reads))
    _reject(len(set(read)) != len(read), f"{label}: an artifact is read twice")
    for artifact in (*read, *event.writes):
        _reject(artifact not in artifacts, f"{label}: unknown artifact {artifact!r}")
    for message in (*event.receives, *event.sends):
        _reject(message in artifacts, f"{label}: message {message!r} has the name of an artifact")


def _validate_trace(trace: Trace) -> None:
    _reject(not isinstance(trace, Trace), "trace must be a Trace")
    _require_names("trace.seats", trace.seats, MAX_SEATS)
    _require_names("trace.artifacts", trace.artifacts, MAX_ARTIFACTS)
    if not isinstance(trace.events, tuple) or len(trace.events) > MAX_EVENTS:
        raise ValueError(f"trace.events must be a tuple of at most {MAX_EVENTS} events")
    seats, artifacts = frozenset(trace.seats), frozenset(trace.artifacts)
    seen: set[str] = set()
    for event in trace.events:
        _validate_event(event, seats, artifacts)
        _reject(event.step_id in seen, f"duplicate step id {event.step_id!r}")
        seen.add(event.step_id)


def _clock_order(events: Sequence[SeatEvent]) -> list[int]:
    return sorted(range(len(events)), key=lambda index: (events[index].timestamp, events[index].step_id))


def _message_senders(events: Sequence[SeatEvent]) -> dict[str, str]:
    senders: dict[str, str] = {}
    for event in events:
        for message in event.sends:
            _reject(message in senders, f"message {message!r} is sent more than once")
            senders[message] = event.step_id
    return senders


def _bind_edges(ordered: Sequence[SeatEvent]) -> list[CausalEdge]:
    senders = _message_senders(ordered)
    written = {(event.step_id, artifact) for event in ordered for artifact in event.writes}
    latest: dict[str, str] = {}
    edges: list[CausalEdge] = []
    for event in ordered:
        step = event.step_id
        for artifact in event.reads:
            if artifact in latest:
                edges.append(CausalEdge(latest[artifact], step, "artifact", artifact))
        for artifact, writer in event.pinned_reads:
            pinned = (writer, artifact) in written
            _reject(not pinned, f"step {step!r}: pinned step {writer!r} does not write {artifact!r}")
            edges.append(CausalEdge(writer, step, "artifact", artifact))
        for message in event.receives:
            _reject(message not in senders, f"step {step!r}: unknown message {message!r}")
            edges.append(CausalEdge(senders[message], step, "message", message))
        for artifact in event.writes:
            if artifact in latest:
                edges.append(CausalEdge(latest[artifact], step, "overwrite", artifact))
            latest[artifact] = step
    return edges


def _topological_order(names: Sequence[str], pairs: Sequence[tuple[int, int]]) -> tuple[int, ...]:
    count = len(names)
    indegree = [0] * count
    children: list[list[int]] = [[] for _ in range(count)]
    for source, target in pairs:
        children[source].append(target)
        indegree[target] += 1
    ready = [node for node in range(count) if indegree[node] == 0]
    order: list[int] = []
    for _ in range(count):
        if not ready:
            break
        node = heapq.heappop(ready)
        order.append(node)
        for child in children[node]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)
    if len(order) != count:
        placed = set(order)
        blocked = sorted(names[node] for node in range(count) if node not in placed)
        raise ValueError(f"causal cycle blocks steps {blocked}")
    return tuple(order)


def build_causal_graph(trace: Trace) -> CausalGraph:
    _validate_trace(trace)
    clock = _clock_order(trace.events)
    assert sorted(clock) == list(range(len(trace.events))), "clock order must be a permutation"
    ordered = [trace.events[index] for index in clock]
    edges = _bind_edges(ordered)
    names = [event.step_id for event in ordered]
    rank = {name: index for index, name in enumerate(names)}
    order = _topological_order(names, [(rank[edge.source], rank[edge.target]) for edge in edges])
    events = tuple(ordered[index] for index in order)
    position = {event.step_id: index for index, event in enumerate(events)}
    assert len(position) == len(trace.events), "every step must be placed once"
    assert all(position[edge.source] < position[edge.target] for edge in edges), "edges must point forward"
    edges.sort(key=lambda edge: (position[edge.target], position[edge.source], edge.kind, edge.channel))
    return CausalGraph(tuple(sorted(trace.seats)), tuple(sorted(trace.artifacts)), events, tuple(edges))


def _reach(graph: CausalGraph, start: str, max_depth: int, forward: bool) -> tuple[str, ...]:
    position = {event.step_id: index for index, event in enumerate(graph.events)}
    _reject(not isinstance(start, str) or start not in position, f"unknown step {start!r}")
    limit = _require_count("max_depth", max_depth, MAX_EVENTS)
    neighbors: dict[str, list[str]] = {}
    for edge in graph.edges:
        known = edge.source in position and edge.target in position and edge.kind in EDGE_KINDS
        _reject(not known, f"edge {edge.source!r} -> {edge.target!r} is not part of the graph")
        if edge.kind in DATA_FLOW_KINDS:
            near, far = (edge.source, edge.target) if forward else (edge.target, edge.source)
            neighbors.setdefault(near, []).append(far)
    depth = {start: 0}
    queue = deque([start])
    for _ in range(len(position)):
        if not queue:
            break
        step = queue.popleft()
        if depth[step] == limit:
            continue
        for other in neighbors.get(step, ()):
            if other not in depth:
                depth[other] = depth[step] + 1
                queue.append(other)
    assert not queue, "each step is visited at most once"
    return tuple(sorted((step for step in depth if step != start), key=position.__getitem__))


def causal_ancestors(graph: CausalGraph, target_step: str, max_depth: int) -> tuple[str, ...]:
    return _reach(graph, target_step, max_depth, False)


def causal_descendants(graph: CausalGraph, source_step: str, max_depth: int) -> tuple[str, ...]:
    return _reach(graph, source_step, max_depth, True)


def seat_roles(graph: CausalGraph, target_step: str, max_depth: int) -> tuple[tuple[str, str], ...]:
    upstream_steps = causal_ancestors(graph, target_step, max_depth)
    downstream_steps = causal_descendants(graph, target_step, max_depth)
    owner = {event.step_id: event.seat for event in graph.events}
    upstream = {owner[step] for step in upstream_steps}
    downstream = {owner[step] for step in downstream_steps}
    roles: list[tuple[str, str]] = []
    for seat in graph.seats:
        if seat == owner[target_step]:
            roles.append((seat, "target"))
        elif seat in upstream:
            roles.append((seat, "upstream"))
        elif seat in downstream:
            roles.append((seat, "downstream"))
        else:
            roles.append((seat, "bystander"))
    return tuple(roles)


def _plan(graph: CausalGraph, world_model: WorldModel) -> _Plan:
    position = {event.step_id: index for index, event in enumerate(graph.events)}
    bound: dict[tuple[int, str], int] = {}
    previous: dict[tuple[int, str], int] = {}
    superseded: set[tuple[int, str]] = set()
    for edge in graph.edges:
        key = (position[edge.target], edge.channel)
        if edge.kind == "overwrite":
            previous[key] = position[edge.source]
            superseded.add((position[edge.source], edge.channel))
        else:
            bound[key] = position[edge.source]
    sources: list[tuple[tuple[str, int], ...]] = []
    final = {artifact: INITIAL_VERSION for artifact in graph.artifacts}
    for index, event in enumerate(graph.events):
        channels = (*event.reads, *(artifact for artifact, _ in event.pinned_reads), *event.receives)
        row = tuple((channel, bound.get((index, channel), INITIAL_VERSION)) for channel in channels)
        assert all(source < index for _, source in row), "sources must come before their readers"
        sources.append(row)
        for artifact in event.writes:
            if (index, artifact) not in superseded:
                assert final[artifact] == INITIAL_VERSION, "an artifact has one final version"
                final[artifact] = index
    initial = {name: _require_value(f"initial {name!r}", world_model.initial(name)) for name in graph.artifacts}
    return _Plan(graph.seats, graph.artifacts, graph.events, tuple(sources), previous, final, initial)


def _act(world_model: WorldModel, event: SeatEvent, inputs: dict[str, Value], oracle: bool) -> dict[str, Value]:
    outputs = world_model.act(event, MappingProxyType(inputs), oracle)
    label = f"step {event.step_id!r}"
    _reject(not isinstance(outputs, Mapping), f"{label}: world model outputs must be a mapping")
    channels = (*event.writes, *event.sends)
    _reject(set(outputs) != set(channels), f"{label}: world model outputs must be exactly {sorted(channels)}")
    return {channel: _require_value(f"{label}: output {channel!r}", outputs[channel]) for channel in channels}


def _replay(
    plan: _Plan,
    world_model: WorldModel,
    oracle: frozenset[int],
    dropped: frozenset[int],
    reverted: frozenset[tuple[int, str]],
) -> tuple[bool, dict[str, Value]]:
    initial = plan.initial
    versions: dict[tuple[int, str], Value] = {}
    for index, event in enumerate(plan.events):
        inputs: dict[str, Value] = {}
        for channel, source in plan.sources[index]:
            if source == INITIAL_VERSION:
                inputs[channel] = initial[channel]
            elif (source, channel) in versions:
                inputs[channel] = versions[(source, channel)]
        ran = index not in dropped
        outputs = _act(world_model, event, inputs, index in oracle) if ran else {}
        for artifact in event.writes:
            if ran and (index, artifact) not in reverted:
                versions[(index, artifact)] = outputs[artifact]
                continue
            earlier = plan.previous.get((index, artifact), INITIAL_VERSION)
            kept = initial[artifact] if earlier == INITIAL_VERSION else versions[(earlier, artifact)]
            versions[(index, artifact)] = kept
        for message in event.sends if ran else ():
            versions[(index, message)] = outputs[message]
    final = {
        name: initial[name] if writer == INITIAL_VERSION else versions[(writer, name)]
        for name, writer in plan.final.items()
    }
    verdict = world_model.passes(MappingProxyType(final))
    _reject(not isinstance(verdict, bool), "world model verdict must be a bool")
    return verdict, final


def _intervention_modes(
    plan: _Plan, intervention: Intervention
) -> tuple[frozenset[int], frozenset[int], frozenset[tuple[int, str]]]:
    _reject(not isinstance(intervention, Intervention), "intervention must be an Intervention")
    kind, target, step = intervention.kind, intervention.target, intervention.step_id
    _reject(kind not in INTERVENTION_KINDS, f"unknown intervention kind {kind!r}")
    _reject(not isinstance(target, str) or not isinstance(step, str), "intervention target and step_id must be str")
    position = {event.step_id: index for index, event in enumerate(plan.events)}
    if kind == "revert_artifact":
        _reject(target not in plan.artifacts, f"unknown artifact {target!r}")
        writes = frozenset(
            (index, target)
            for index, event in enumerate(plan.events)
            if target in event.writes and step in ("", event.step_id)
        )
        _reject(step != "" and not writes, f"step {step!r} does not write {target!r}")
        return _NO_STEPS, _NO_STEPS, writes
    _reject(step != "", f"{kind} takes no step_id")
    if kind == "quarantine_seat":
        _reject(target not in plan.seats, f"unknown seat {target!r}")
        seated = frozenset(index for index, event in enumerate(plan.events) if event.seat == target)
        return _NO_STEPS, seated, _NO_WRITES
    _reject(target not in position, f"unknown step {target!r}")
    chosen = frozenset({position[target]})
    return (chosen, _NO_STEPS, _NO_WRITES) if kind == "replace_with_oracle" else (_NO_STEPS, chosen, _NO_WRITES)


def intervene_and_replay(trace: Trace, world_model: WorldModel, intervention: Intervention) -> ReplayOutcome:
    plan = _plan(build_causal_graph(trace), world_model)
    oracle, dropped, reverted = _intervention_modes(plan, intervention)
    targeted = oracle | dropped | {index for index, _ in reverted}
    everyone = frozenset(range(len(plan.events)))
    factual_passed, _ = _replay(plan, world_model, _NO_STEPS, _NO_STEPS, _NO_WRITES)
    counterfactual_passed, artifacts = _replay(plan, world_model, oracle, dropped, reverted)
    oracle_passed, _ = _replay(plan, world_model, everyone, _NO_STEPS, _NO_WRITES)
    injected_passed, _ = _replay(plan, world_model, everyone - targeted, _NO_STEPS, _NO_WRITES)
    return ReplayOutcome(
        intervention=intervention,
        factual_passed=factual_passed,
        counterfactual_passed=counterfactual_passed,
        necessary=not factual_passed and counterfactual_passed,
        sufficient=oracle_passed and not injected_passed,
        artifacts=tuple(sorted(artifacts.items())),
    )


def _memo_verdict(
    plan: _Plan, world_model: WorldModel, memo: dict[frozenset[int], bool], oracle: frozenset[int]
) -> bool:
    if oracle not in memo:
        assert len(memo) < MAX_REPLAYS, "the replay budget is checked before the search"
        memo[oracle] = _replay(plan, world_model, oracle, _NO_STEPS, _NO_WRITES)[0]
    return memo[oracle]


def _minimal_witness(
    verdict: Callable[[frozenset[int]], bool], index: int, count: int, max_size: int
) -> tuple[int, ...] | None:
    others = [other for other in range(count) if other != index]
    for size in range(min(max_size, len(others)) + 1):
        for witness in itertools.combinations(others, size):
            contingency = frozenset(witness)
            if not verdict(contingency) and verdict(contingency | {index}):
                return witness
    return None


def _step_witnesses(
    verdict: Callable[[frozenset[int]], bool], count: int, max_size: int
) -> dict[int, tuple[int, ...]]:
    if verdict(_NO_STEPS):
        return {}
    found: dict[int, tuple[int, ...]] = {}
    for index in range(count):
        witness = _minimal_witness(verdict, index, count, max_size)
        if witness is not None:
            found[index] = witness
    return found


def _first_fault(witnesses: Mapping[int, tuple[int, ...]]) -> int | None:
    return min(witnesses, default=None)


def _seat_totals(graph: CausalGraph, responsibility: Mapping[str, Fraction]) -> dict[str, Fraction]:
    totals = {seat: Fraction(0) for seat in graph.seats}
    for event in graph.events:
        totals[event.seat] += responsibility.get(event.step_id, Fraction(0))
    return totals


def _normalize_blame(totals: Mapping[str, Fraction]) -> dict[str, Fraction]:
    whole = sum(totals.values(), Fraction(0))
    return {seat: share / whole if whole else Fraction(0) for seat, share in totals.items()}


def _check_report(report: BlameReport) -> None:
    whole = sum((share for _, share in report.seat_blame), Fraction(0))
    assert whole == (1 if report.attributable else 0), "seat blame must sum to 1 on attributable failures, else 0"
    assert all(0 <= share <= 1 for _, share in report.seat_blame), "a seat blame share must be from 0 to 1"
    assert report.failed or not report.attributable, "a passing trace carries no blame"
    assert (report.first_fault_step is None) == (not report.attributable), "a first fault needs a cause"
    assert all(0 <= share <= 1 for _, share in report.step_responsibility), "responsibility must be from 0 to 1"


def _build_report(graph: CausalGraph, failed: bool, witnesses: Mapping[int, tuple[int, ...]]) -> BlameReport:
    steps = [event.step_id for event in graph.events]
    owner = {event.step_id: event.seat for event in graph.events}
    responsibility = {steps[index]: Fraction(1, 1 + len(witness)) for index, witness in witnesses.items()}
    blame = _normalize_blame(_seat_totals(graph, responsibility))
    peak = {seat: Fraction(0) for seat in graph.seats}
    for step, share in responsibility.items():
        peak[owner[step]] = max(peak[owner[step]], share)
    first = _first_fault(witnesses)
    root = None if first is None else steps[first]
    poisoned = () if root is None else _reach(graph, root, len(steps), True)
    report = BlameReport(
        failed=failed,
        attributable=bool(witnesses),
        first_fault_step=root,
        first_fault_seat=None if root is None else owner[root],
        step_responsibility=tuple((step, responsibility.get(step, Fraction(0))) for step in steps),
        witnesses=tuple((steps[index], tuple(steps[other] for other in witnesses[index])) for index in sorted(witnesses)),
        seat_responsibility=tuple(sorted(peak.items())),
        seat_blame=tuple(sorted(blame.items())),
        victim_seats=tuple(sorted({owner[step] for step in poisoned if blame[owner[step]] == 0})),
    )
    _check_report(report)
    return report


def attribute_blame(trace: Trace, world_model: WorldModel, max_witness_size: int) -> BlameReport:
    size = _require_count("max_witness_size", max_witness_size, MAX_EVENTS)
    graph = build_causal_graph(trace)
    plan = _plan(graph, world_model)
    count = len(plan.events)
    replays = sum(math.comb(count, chosen) for chosen in range(min(size + 1, count) + 1))
    _reject(replays > MAX_REPLAYS, f"blame search needs {replays} replays, above the bound of {MAX_REPLAYS}")
    memo: dict[frozenset[int], bool] = {}
    verdict = partial(_memo_verdict, plan, world_model, memo)
    witnesses = _step_witnesses(verdict, count, size)
    assert len(memo) <= replays, "the search must stay inside its replay budget"
    return _build_report(graph, not verdict(_NO_STEPS), witnesses)

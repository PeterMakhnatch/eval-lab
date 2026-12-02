from __future__ import annotations

import hashlib
import itertools
import json
import math
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import partial
from typing import Any

from seatcore import counterfactual as engine
from seatcore.counterfactual import (
    BlameReport,
    CausalEdge,
    CausalGraph,
    Intervention,
    SeatEvent,
    Trace,
    Value,
    attribute_blame,
    build_causal_graph,
    causal_ancestors,
    causal_descendants,
    intervene_and_replay,
    seat_roles,
)

SEEDS = (17, 29, 43, 71, 113)
SUITE_DIGEST = "fd16ebfea83557bdeb246033db46cb372c584bb52e704b69ba1777d131985e3d"
_DEPTH = 8
_PIPELINES_PER_SEED = 24


@dataclass(frozen=True)
class _PipelineWorld:
    truth: int
    goals: tuple[tuple[str, int], ...]
    seeded: tuple[str, ...] = ()

    def initial(self, artifact: str) -> Value:
        return dict(self.goals)[artifact] if artifact in self.seeded else 0

    def act(self, event: SeatEvent, inputs: Mapping[str, Value], oracle: bool) -> Mapping[str, Value]:
        kind, _, fault = event.action.partition("/")
        honest = oracle or not fault
        carried = sum(int(inputs[channel]) for channel in sorted(inputs))
        if kind == "source":
            value = self.truth if honest else self.truth + int(fault)
        elif kind == "relay":
            value = carried if honest else carried + int(fault)
        else:
            assert kind == "gate", kind
            value = self.truth if honest else carried
        return {channel: value for channel in (*event.writes, *event.sends)}

    def passes(self, artifacts: Mapping[str, Value]) -> bool:
        return all(artifacts[artifact] == expected for artifact, expected in self.goals)


@dataclass(frozen=True)
class _FlawedWorld:
    flaw: str

    def initial(self, artifact: str) -> Any:
        return self.flaw == "bool-initial" or 0

    def act(self, event: SeatEvent, inputs: Mapping[str, Value], oracle: bool) -> Any:
        flawed = {"bool-output": True, "nan-output": math.nan, "inf-output": math.inf, "list-output": [1]}
        outputs = {channel: flawed.get(self.flaw, 1) for channel in (*event.writes, *event.sends)}
        if self.flaw == "stray-output":
            outputs["stray"] = 1
        return {} if self.flaw == "missing-output" else outputs

    def passes(self, artifacts: Mapping[str, Value]) -> Any:
        return 1 if self.flaw == "int-verdict" else True


def _label(rng: random.Random, role: str) -> str:
    return f"{rng.randrange(1000):03d}-{role}"


def _clock(rng: random.Random, tick: int) -> float:
    stamp = tick * 10 + rng.randrange(5)
    return stamp if rng.getrandbits(1) else float(stamp)


def _flags(trace: Trace, world: _PipelineWorld, kind: str, target: str, step_id: str = "") -> tuple[bool, bool]:
    outcome = intervene_and_replay(trace, world, Intervention(kind, target, step_id))
    assert outcome == intervene_and_replay(trace, world, Intervention(kind, target, step_id)), "replay is deterministic"
    return outcome.necessary, outcome.sufficient


def _stable_blame(name: str, rng: random.Random, trace: Trace, world: _PipelineWorld, size: int) -> BlameReport:
    report = attribute_blame(trace, world, size)
    graph = build_causal_graph(trace)
    shuffled = list(trace.events)
    rng.shuffle(shuffled)
    for events in (trace.events[::-1], tuple(shuffled)):
        twin = replace(trace, events=events, seats=trace.seats[::-1], artifacts=trace.artifacts[::-1])
        assert build_causal_graph(twin) == graph, f"{name}: the graph must ignore input order"
        assert attribute_blame(twin, world, size) == report, f"{name}: blame must ignore input order"
    whole = sum(share for _, share in report.seat_blame)
    assert whole == (1 if report.attributable else 0), f"{name}: seat blame must sum to 1 or to 0"
    assert {seat for seat, _ in report.seat_blame} == set(trace.seats), f"{name}: every seat gets a share"
    return report


def _document(trace: Trace, report: BlameReport, flags: Mapping[str, tuple[bool, bool]]) -> dict[str, Any]:
    graph = build_causal_graph(trace)
    return {
        "order": [event.step_id for event in graph.events],
        "edges": [[edge.source, edge.target, edge.kind, edge.channel] for edge in graph.edges],
        "failed": report.failed,
        "attributable": report.attributable,
        "first_fault": [report.first_fault_step, report.first_fault_seat],
        "steps": [[step, str(share)] for step, share in report.step_responsibility],
        "witnesses": [[step, list(witness)] for step, witness in report.witnesses],
        "seat_responsibility": [[seat, str(share)] for seat, share in report.seat_responsibility],
        "seat_blame": [[seat, str(share)] for seat, share in report.seat_blame],
        "victims": list(report.victim_seats),
        "flags": {name: list(pair) for name, pair in sorted(flags.items())},
    }


def _single_culprit(rng: random.Random) -> dict[str, Any]:
    truth, delta = rng.randrange(10, 99), rng.randrange(1, 9)
    culprit, victim = _label(rng, "culprit"), _label(rng, "victim")
    poison, relay = _label(rng, "poison"), _label(rng, "relay")
    events = (
        SeatEvent(poison, culprit, _clock(rng, 1), f"source/{delta}", sends=("handoff",)),
        SeatEvent(relay, victim, _clock(rng, 2), "relay", receives=("handoff",), writes=("final",)),
    )
    trace = Trace((culprit, victim), ("final",), events)
    world = _PipelineWorld(truth, (("final", truth),), ("final",))
    report = _stable_blame("single-culprit", rng, trace, world, 2)
    assert dict(report.seat_blame) == {culprit: 1.0, victim: 0.0}, "single-culprit: culprit 1.0 and victim 0.0"
    assert report.first_fault_step == poison and report.first_fault_seat == culprit, "single-culprit: root cause"
    assert report.victim_seats == (victim,), "single-culprit: the poisoned seat is a victim"
    assert report.witnesses == ((poison, ()),), "single-culprit: the culprit is a but-for cause"
    edges = build_causal_graph(trace).edges
    assert edges == (CausalEdge(poison, relay, "message", "handoff"),), "single-culprit: handoff edge"
    flags = {
        "oracle-culprit": _flags(trace, world, "replace_with_oracle", poison),
        "oracle-victim": _flags(trace, world, "replace_with_oracle", relay),
        "drop-culprit": _flags(trace, world, "drop_step", poison),
        "quarantine-victim": _flags(trace, world, "quarantine_seat", victim),
        "revert-final": _flags(trace, world, "revert_artifact", "final"),
        "revert-final-at": _flags(trace, world, "revert_artifact", "final", relay),
    }
    expected = {
        "oracle-culprit": (True, True),
        "oracle-victim": (False, False),
        "drop-culprit": (False, True),
        "quarantine-victim": (True, False),
        "revert-final": (True, False),
        "revert-final-at": (True, False),
    }
    assert flags == expected, "single-culprit: necessity and sufficiency"
    return _document(trace, report, flags)


def _dual_bug(rng: random.Random) -> dict[str, Any]:
    truth, delta_x, delta_y = rng.randrange(10, 99), rng.randrange(1, 9), rng.randrange(1, 9)
    left, right, merger = _label(rng, "left"), _label(rng, "right"), _label(rng, "merger")
    bug_x, bug_y, merge = _label(rng, "bug-x"), _label(rng, "bug-y"), _label(rng, "merge")
    together = _clock(rng, 1)
    events = (
        SeatEvent(bug_x, left, together, f"source/{delta_x}", writes=("part-x",)),
        SeatEvent(bug_y, right, together, f"source/{delta_y}", writes=("part-y",)),
        SeatEvent(merge, merger, _clock(rng, 2), "relay", reads=("part-x", "part-y"), writes=("final",)),
    )
    trace = Trace((left, right, merger), ("part-x", "part-y", "final"), events)
    world = _PipelineWorld(truth, (("final", 2 * truth),))
    report = _stable_blame("dual-bug", rng, trace, world, 1)
    shares = {left: 0.5, right: 0.5, merger: 0.0}
    assert dict(report.seat_blame) == shares, "dual-bug: both seats get blame 0.5"
    assert dict(report.seat_responsibility) == shares, "dual-bug: both seats get responsibility 0.5"
    assert dict(report.witnesses) == {bug_x: (bug_y,), bug_y: (bug_x,)}, "dual-bug: minimal witness sets"
    assert report.first_fault_step == min(bug_x, bug_y), "dual-bug: ties break by step id"
    assert report.victim_seats == (merger,), "dual-bug: the merger is a victim"
    flags = {
        "oracle-x": _flags(trace, world, "replace_with_oracle", bug_x),
        "oracle-y": _flags(trace, world, "replace_with_oracle", bug_y),
        "oracle-merge": _flags(trace, world, "replace_with_oracle", merge),
    }
    expected = {"oracle-x": (False, True), "oracle-y": (False, True), "oracle-merge": (False, False)}
    assert flags == expected, "dual-bug: no single fix rescues and each bug is sufficient"
    narrow = _stable_blame("dual-bug-narrow", rng, trace, world, 0)
    assert narrow.failed and not narrow.attributable, "dual-bug: witness bound 0 finds no cause"
    assert narrow.first_fault_step is None and not any(share for _, share in narrow.seat_blame), "dual-bug: bound 0"
    return _document(trace, report, flags)


def _silent_bystander(rng: random.Random) -> dict[str, Any]:
    truth, delta = rng.randrange(10, 99), rng.randrange(1, 9)
    culprit, victim = _label(rng, "culprit"), _label(rng, "victim")
    bystander, ghost = _label(rng, "bystander"), _label(rng, "ghost")
    poison, relay, idle = _label(rng, "poison"), _label(rng, "relay"), _label(rng, "idle")
    events = (
        SeatEvent(poison, culprit, _clock(rng, 1), f"source/{delta}", writes=("draft",)),
        SeatEvent(idle, bystander, _clock(rng, 1), "source", writes=("notes",)),
        SeatEvent(relay, victim, _clock(rng, 2), "relay", reads=("draft",), writes=("final",)),
    )
    trace = Trace((culprit, victim, bystander, ghost), ("draft", "notes", "final"), events)
    world = _PipelineWorld(truth, (("final", truth),))
    report = _stable_blame("bystander", rng, trace, world, 2)
    shares = {culprit: 1.0, victim: 0.0, bystander: 0.0, ghost: 0.0}
    assert dict(report.seat_blame) == shares, "bystander: silent seats get blame 0.0"
    assert report.victim_seats == (victim,), "bystander: a bystander is not a victim"
    graph = build_causal_graph(trace)
    roles = {culprit: "upstream", victim: "target", bystander: "bystander", ghost: "bystander"}
    assert dict(seat_roles(graph, relay, _DEPTH)) == roles, "bystander: roles seen from the victim step"
    roles = {culprit: "target", victim: "downstream", bystander: "bystander", ghost: "bystander"}
    assert dict(seat_roles(graph, poison, _DEPTH)) == roles, "bystander: roles seen from the culprit step"
    assert causal_ancestors(graph, relay, _DEPTH) == (poison,), "bystander: only the author is upstream"
    assert causal_ancestors(graph, idle, _DEPTH) == causal_descendants(graph, idle, _DEPTH) == (), "bystander: alone"
    flags = {
        "quarantine-bystander": _flags(trace, world, "quarantine_seat", bystander),
        "quarantine-ghost": _flags(trace, world, "quarantine_seat", ghost),
        "quarantine-culprit": _flags(trace, world, "quarantine_seat", culprit),
        "revert-draft": _flags(trace, world, "revert_artifact", "draft"),
    }
    expected = {
        "quarantine-bystander": (False, False),
        "quarantine-ghost": (False, False),
        "quarantine-culprit": (False, True),
        "revert-draft": (False, True),
    }
    assert flags == expected, "bystander: necessity and sufficiency"
    return _document(trace, report, flags)


def _passing_trace(rng: random.Random) -> dict[str, Any]:
    truth, delta = rng.randrange(10, 99), rng.randrange(1, 9)
    over, under, merger = _label(rng, "over"), _label(rng, "under"), _label(rng, "merger")
    plus, minus, merge = _label(rng, "plus"), _label(rng, "minus"), _label(rng, "merge")
    events = (
        SeatEvent(plus, over, _clock(rng, 1), f"source/{delta}", writes=("part-x",)),
        SeatEvent(minus, under, _clock(rng, 1), f"source/-{delta}", writes=("part-y",)),
        SeatEvent(merge, merger, _clock(rng, 2), "relay", reads=("part-x", "part-y"), writes=("final",)),
    )
    trace = Trace((over, under, merger), ("part-x", "part-y", "final"), events)
    world = _PipelineWorld(truth, (("final", 2 * truth),))
    report = _stable_blame("passing", rng, trace, world, 2)
    assert not report.failed and not report.attributable, "passing: no failure to attribute"
    assert dict(report.seat_blame) == {over: 0.0, under: 0.0, merger: 0.0}, "passing: blame 0.0 for all seats"
    assert not any(share for _, share in report.step_responsibility), "passing: responsibility 0 for all steps"
    assert report.first_fault_step is None and report.witnesses == () and report.victim_seats == (), "passing: empty"
    flags = {
        "oracle-plus": _flags(trace, world, "replace_with_oracle", plus),
        "oracle-merge": _flags(trace, world, "replace_with_oracle", merge),
    }
    assert flags == {"oracle-plus": (False, True), "oracle-merge": (False, False)}, "passing: no fix is necessary"
    return _document(trace, report, flags)


def _cascade(rng: random.Random) -> dict[str, Any]:
    truth, delta = rng.randrange(10, 99), rng.randrange(1, 9)
    seats = tuple(_label(rng, role) for role in ("author", "porter", "reviewer", "shipper"))
    root, hop, lax, tail = (_label(rng, tag) for tag in ("root", "hop", "lax", "tail"))
    events = (
        SeatEvent(root, seats[0], _clock(rng, 1), f"source/{delta}", writes=("stage-a",)),
        SeatEvent(hop, seats[1], _clock(rng, 2), "relay", reads=("stage-a",), writes=("stage-b",)),
        SeatEvent(lax, seats[2], _clock(rng, 3), "gate/lax", reads=("stage-b",), writes=("stage-c",)),
        SeatEvent(tail, seats[3], _clock(rng, 4), "relay", reads=("stage-c",), writes=("final",)),
    )
    trace = Trace(seats, ("stage-a", "stage-b", "stage-c", "final"), events)
    world = _PipelineWorld(truth, (("final", truth),))
    report = _stable_blame("cascade", rng, trace, world, 2)
    assert report.first_fault_step == root and report.first_fault_seat == seats[0], "cascade: earliest necessary fix"
    shares = {seats[0]: 0.5, seats[1]: 0.0, seats[2]: 0.5, seats[3]: 0.0}
    assert dict(report.seat_blame) == shares, "cascade: the root and the lax gate share the blame"
    assert report.victim_seats == tuple(sorted((seats[1], seats[3]))), "cascade: poisoned seats are victims"
    graph = build_causal_graph(trace)
    assert causal_ancestors(graph, tail, _DEPTH) == (root, hop, lax), "cascade: the whole chain is upstream"
    assert causal_ancestors(graph, tail, 2) == (hop, lax), "cascade: depth 2 stops after 2 edges"
    assert causal_ancestors(graph, tail, 1) == (lax,) and causal_ancestors(graph, tail, 0) == (), "cascade: depth"
    roles = {seats[0]: "upstream", seats[1]: "target", seats[2]: "downstream", seats[3]: "downstream"}
    assert dict(seat_roles(graph, hop, _DEPTH)) == roles, "cascade: roles seen from the second hop"
    flags = {
        "oracle-root": _flags(trace, world, "replace_with_oracle", root),
        "oracle-hop": _flags(trace, world, "replace_with_oracle", hop),
        "oracle-lax": _flags(trace, world, "replace_with_oracle", lax),
        "oracle-tail": _flags(trace, world, "replace_with_oracle", tail),
        "quarantine-author": _flags(trace, world, "quarantine_seat", seats[0]),
        "revert-stage-c": _flags(trace, world, "revert_artifact", "stage-c", lax),
    }
    expected = {
        "oracle-root": (True, False),
        "oracle-hop": (False, False),
        "oracle-lax": (True, False),
        "oracle-tail": (False, False),
        "quarantine-author": (False, False),
        "revert-stage-c": (False, False),
    }
    assert flags == expected, "cascade: necessity and sufficiency"
    return _document(trace, report, flags)


def _stale_read(rng: random.Random) -> dict[str, Any]:
    truth, delta = rng.randrange(10, 99), rng.randrange(1, 9)
    author, fixer, reader = _label(rng, "author"), _label(rng, "fixer"), _label(rng, "reader")
    stale, fix, read = _label(rng, "stale"), _label(rng, "fix"), _label(rng, "read")
    first = SeatEvent(stale, author, _clock(rng, 1), f"source/{delta}", writes=("config",))
    second = SeatEvent(fix, fixer, _clock(rng, 2), "source", writes=("config",))
    pinned = SeatEvent(read, reader, _clock(rng, 3), "relay", writes=("final",), pinned_reads=(("config", stale),))
    trace = Trace((author, fixer, reader), ("config", "final"), (first, second, pinned))
    world = _PipelineWorld(truth, (("final", truth),))
    report = _stable_blame("stale-read", rng, trace, world, 2)
    assert dict(report.seat_blame) == {author: 1.0, fixer: 0.0, reader: 0.0}, "stale-read: the stale author is blamed"
    graph = build_causal_graph(trace)
    edges = (CausalEdge(stale, fix, "overwrite", "config"), CausalEdge(stale, read, "artifact", "config"))
    assert graph.edges == edges, "stale-read: a pinned read binds to the pinned version"
    assert causal_ancestors(graph, read, _DEPTH) == (stale,), "stale-read: an overwrite is not a data flow"
    roles = {author: "upstream", fixer: "bystander", reader: "target"}
    assert dict(seat_roles(graph, read, _DEPTH)) == roles, "stale-read: the fixer is a bystander"
    fresh = replace(trace, events=(first, second, replace(pinned, reads=("config",), pinned_reads=())))
    assert not _stable_blame("fresh-read", rng, fresh, world, 2).failed, "stale-read: the latest version passes"
    skewed = replace(trace, events=(first, second, replace(pinned, timestamp=0)))
    order = tuple(event.step_id for event in build_causal_graph(skewed).events)
    assert order == (stale, read, fix), "stale-read: a skewed clock still orders the writer first"
    assert _stable_blame("skewed-read", rng, skewed, world, 2).seat_blame == report.seat_blame, "stale-read: skew"
    flags = {
        "drop-stale": _flags(trace, world, "drop_step", stale),
        "revert-fix": _flags(trace, world, "revert_artifact", "config", fix),
        "revert-stale": _flags(trace, world, "revert_artifact", "config", stale),
        "quarantine-reader": _flags(trace, world, "quarantine_seat", reader),
    }
    expected = {
        "drop-stale": (False, True),
        "revert-fix": (False, False),
        "revert-stale": (False, True),
        "quarantine-reader": (False, False),
    }
    assert flags == expected, "stale-read: necessity and sufficiency"
    return _document(trace, report, flags)


def _expect_rejection(name: str, call: Callable[[], object]) -> str:
    try:
        call()
    except ValueError as error:
        assert str(error), f"{name}: a rejection must say why"
        return name
    raise AssertionError(f"{name}: malformed input was accepted")


def _malformed_traces(base: Trace) -> tuple[tuple[str, Trace], ...]:
    first, second = base.events
    mutual = (
        replace(first, pinned_reads=(("b", second.step_id),)),
        replace(second, reads=(), pinned_reads=(("a", first.step_id),)),
    )
    handoff = (replace(first, receives=("late",)), replace(second, sends=("late",)))
    cases: list[tuple[str, tuple[SeatEvent, ...]]] = [
        ("bool-timestamp", (replace(first, timestamp=True), second)),
        ("false-timestamp", (replace(first, timestamp=False), second)),
        ("nan-timestamp", (replace(first, timestamp=math.nan), second)),
        ("inf-timestamp", (first, replace(second, timestamp=math.inf))),
        ("negative-inf-timestamp", (replace(first, timestamp=-math.inf), second)),
        ("negative-timestamp", (replace(first, timestamp=-1), second)),
        ("negative-float-timestamp", (replace(first, timestamp=-0.5), second)),
        ("text-timestamp", (replace(first, timestamp="3"), second)),
        ("duplicate-step-id", (first, replace(second, step_id=first.step_id))),
        ("empty-step-id", (replace(first, step_id=""), second)),
        ("unknown-seat", (first, replace(second, seat="nobody"))),
        ("unknown-read-artifact", (first, replace(second, reads=("missing",)))),
        ("unknown-write-artifact", (replace(first, writes=("missing",)), second)),
        ("repeated-read", (first, replace(second, reads=("a", "a")))),
        ("read-twice-by-pin", (first, replace(second, pinned_reads=(("a", first.step_id),)))),
        ("cyclic-read-after-write", mutual),
        ("self-read-after-write", (replace(first, pinned_reads=(("a", first.step_id),)), second)),
        ("cyclic-handoff", handoff),
        ("unknown-message", (first, replace(second, receives=("never-sent",)))),
        ("message-sent-twice", (replace(first, sends=("m",)), replace(second, sends=("m",)))),
        ("message-named-as-artifact", (replace(first, sends=("b",)), second)),
        ("pin-on-non-writer", (first, replace(second, reads=(), pinned_reads=(("b", first.step_id),)))),
        ("pin-on-unknown-step", (first, replace(second, reads=(), pinned_reads=(("a", "nowhere"),)))),
        ("list-of-reads", (first, replace(second, reads=["a"]))),
    ]
    traces = [(name, replace(base, events=events)) for name, events in cases]
    traces.append(("duplicate-seat", replace(base, seats=(*base.seats, base.seats[0]))))
    traces.append(("duplicate-artifact", replace(base, artifacts=("a", "b", "a"))))
    traces.append(("list-of-events", replace(base, events=list(base.events))))
    return tuple(traces)


def _malformed_calls(base: Trace, world: _PipelineWorld) -> tuple[tuple[str, Callable[[], object]], ...]:
    graph = build_causal_graph(base)
    step = base.events[0].step_id
    replay = partial(intervene_and_replay, base, world)
    fraction: Any = 1.5
    calls: list[tuple[str, Callable[[], object]]] = [
        ("bool-max-depth", partial(causal_ancestors, graph, step, True)),
        ("negative-max-depth", partial(causal_ancestors, graph, step, -1)),
        ("float-max-depth", partial(causal_descendants, graph, step, fraction)),
        ("unknown-target-step", partial(causal_ancestors, graph, "nowhere", _DEPTH)),
        ("unknown-role-step", partial(seat_roles, graph, "nowhere", _DEPTH)),
        ("foreign-edge", partial(causal_ancestors, replace(graph, edges=(CausalEdge(step, "x", "artifact", "a"),)), step, 1)),
        ("bool-witness-size", partial(attribute_blame, base, world, True)),
        ("negative-witness-size", partial(attribute_blame, base, world, -1)),
        ("float-witness-size", partial(attribute_blame, base, world, fraction)),
        ("unknown-intervention", partial(replay, Intervention("rewind", step))),
        ("unknown-intervention-step", partial(replay, Intervention("drop_step", "nowhere"))),
        ("unknown-intervention-seat", partial(replay, Intervention("quarantine_seat", "nobody"))),
        ("unknown-intervention-artifact", partial(replay, Intervention("revert_artifact", "missing"))),
        ("revert-at-non-writer", partial(replay, Intervention("revert_artifact", "b", step))),
        ("stray-step-id", partial(replay, Intervention("drop_step", step, step))),
    ]
    for flaw in ("bool-initial", "bool-output", "nan-output", "inf-output", "list-output", "stray-output"):
        calls.append((flaw, partial(attribute_blame, base, _FlawedWorld(flaw), 1)))
    for flaw in ("missing-output", "int-verdict"):
        calls.append((flaw, partial(intervene_and_replay, base, _FlawedWorld(flaw), Intervention("drop_step", step))))
    return tuple(calls)


def _malformed(rng: random.Random) -> dict[str, Any]:
    writer, reader = _label(rng, "writer"), _label(rng, "reader")
    events = (
        SeatEvent(_label(rng, "write"), writer, _clock(rng, 1), "source", writes=("a",)),
        SeatEvent(_label(rng, "read"), reader, _clock(rng, 2), "relay", reads=("a",), writes=("b",)),
    )
    base = Trace((writer, reader), ("a", "b"), events)
    world = _PipelineWorld(rng.randrange(10, 99), (("a", 0),))
    assert isinstance(build_causal_graph(base), CausalGraph), "malformed: the base trace is valid"
    assert not attribute_blame(base, _FlawedWorld("none"), 1).failed, "malformed: the base world is valid"
    rejected = [_expect_rejection(name, partial(build_causal_graph, trace)) for name, trace in _malformed_traces(base)]
    rejected.extend(_expect_rejection(name, call) for name, call in _malformed_calls(base, world))
    wide = Trace((writer,), (), tuple(SeatEvent(f"s{index}", writer, index) for index in range(80)))
    rejected.append(_expect_rejection("replay-budget", partial(attribute_blame, wide, world, 3)))
    return {"rejected": rejected}


def _random_pipeline(rng: random.Random) -> tuple[Trace, _PipelineWorld]:
    seats = tuple(f"seat-{index}" for index in range(3))
    cells = tuple(f"cell-{index}" for index in range(3))
    events: list[SeatEvent] = []
    for tick in range(rng.randrange(3, 7)):
        kind = rng.choice(("source", "relay", "gate"))
        fault = rng.choice(("", "/lax" if kind == "gate" else f"/{rng.randrange(1, 4)}"))
        reads = () if kind == "source" else tuple(cell for cell in cells if rng.getrandbits(1))
        events.append(SeatEvent(f"e{tick}", rng.choice(seats), tick, kind + fault, reads, (rng.choice(cells),)))
    truth = rng.randrange(1, 9)
    trace = Trace(seats, cells, tuple(events))
    everyone = frozenset(event.step_id for event in events)
    goal = _reference_state(trace, _PipelineWorld(truth, ()), everyone)[cells[0]]
    return trace, _PipelineWorld(truth, ((cells[0], int(goal)),))


def _reference_state(trace: Trace, world: _PipelineWorld, oracle: frozenset[str]) -> dict[str, Value]:
    state = {cell: world.initial(cell) for cell in trace.artifacts}
    for event in sorted(trace.events, key=lambda item: item.timestamp):
        inputs = {cell: state[cell] for cell in event.reads}
        state.update(world.act(event, inputs, event.step_id in oracle))
    return state


def _reference_passes(trace: Trace, world: _PipelineWorld, oracle: frozenset[str]) -> bool:
    return world.passes(_reference_state(trace, world, oracle))


def _reference_blame(trace: Trace, world: _PipelineWorld, size: int) -> dict[str, Fraction]:
    steps = [event.step_id for event in trace.events]
    blame: dict[str, Fraction] = {}
    for step in steps if not _reference_passes(trace, world, frozenset()) else ():
        others = [other for other in steps if other != step]
        for extra in range(size + 1):
            held = [frozenset(chosen) for chosen in itertools.combinations(others, extra)]
            fails = [kept for kept in held if not _reference_passes(trace, world, kept)]
            if any(_reference_passes(trace, world, kept | {step}) for kept in fails):
                blame[step] = Fraction(1, 1 + extra)
                break
    return blame


def _differential(rng: random.Random) -> dict[str, Any]:
    rows: list[list[Any]] = []
    for _ in range(_PIPELINES_PER_SEED):
        trace, world = _random_pipeline(rng)
        report = _stable_blame("differential", rng, trace, world, 2)
        assert report.failed == (not _reference_passes(trace, world, frozenset())), "differential: verdict"
        found = {step: share for step, share in report.step_responsibility if share}
        assert found == _reference_blame(trace, world, 2), "differential: responsibility matches brute force"
        for event in trace.events:
            outcome = intervene_and_replay(trace, world, Intervention("replace_with_oracle", event.step_id))
            expected = _reference_passes(trace, world, frozenset({event.step_id}))
            assert outcome.counterfactual_passed == expected, "differential: counterfactual verdict"
        rows.append([report.failed, report.first_fault_step, [[seat, str(share)] for seat, share in report.seat_blame]])
    assert any(row[0] for row in rows) and not all(row[0] for row in rows), "differential: both verdicts occur"
    return {"pipelines": rows}


_SCENARIOS: tuple[tuple[str, Callable[[random.Random], dict[str, Any]]], ...] = (
    ("single-culprit", _single_culprit),
    ("dual-bug", _dual_bug),
    ("bystander", _silent_bystander),
    ("passing", _passing_trace),
    ("cascade", _cascade),
    ("stale-read", _stale_read),
    ("malformed", _malformed),
    ("differential", _differential),
)


def _run_scenarios(seed: int) -> dict[str, Any]:
    return {name: scenario(random.Random(f"{seed}:{name}")) for name, scenario in _SCENARIOS}


def _victim_totals(original: Any, graph: CausalGraph, responsibility: Mapping[str, Fraction]) -> dict[str, Fraction]:
    owner = {event.step_id: event.seat for event in graph.events}
    totals = {seat: Fraction(0) for seat in graph.seats}
    for step, share in responsibility.items():
        last = (step, *causal_descendants(graph, step, len(graph.events)))[-1]
        totals[owner[last]] += share
    return totals


def _keep_cycles(original: Any, names: Sequence[str], pairs: Sequence[tuple[int, int]]) -> tuple[int, ...]:
    try:
        return original(names, pairs)
    except ValueError:
        return tuple(range(len(names)))


def _witnesses_on_pass(original: Any, verdict: Any, count: int, max_size: int) -> dict[int, tuple[int, ...]]:
    found = {index: engine._minimal_witness(verdict, index, count, max_size) for index in range(count)}
    return {index: witness for index, witness in found.items() if witness is not None}


_MUTANTS: tuple[tuple[str, str, Callable[..., Any]], ...] = (
    ("blame-victim-instead", "_seat_totals", _victim_totals),
    (
        "ignore-contingency-overdetermination",
        "_minimal_witness",
        lambda original, verdict, index, count, max_size: original(verdict, index, count, 0),
    ),
    (
        "skip-causal-chain",
        "_reach",
        lambda original, graph, start, max_depth, forward: original(graph, start, min(max_depth, 1), forward),
    ),
    ("nonzero-blame-on-pass", "_step_witnesses", _witnesses_on_pass),
    ("accept-bool", "_require_not_bool", lambda original, name, value: None),
    ("unnormalized-blame", "_normalize_blame", lambda original, totals: dict(totals)),
    ("drop-cycle-guard", "_topological_order", _keep_cycles),
    (
        "unstable-tie-break",
        "_clock_order",
        lambda original, events: sorted(range(len(events)), key=lambda index: events[index].timestamp),
    ),
    ("latest-fault-as-root", "_first_fault", lambda original, witnesses: max(witnesses, default=None)),
)


def _kill_reason(seed: int, name: str, patches: Mapping[str, Callable[..., Any]]) -> str:
    originals = {attribute: getattr(engine, attribute) for attribute in patches}
    for attribute, mutant in patches.items():
        setattr(engine, attribute, partial(mutant, originals[attribute]))
    try:
        _run_scenarios(seed)
    except AssertionError as error:
        return str(error)
    finally:
        for attribute, original in originals.items():
            setattr(engine, attribute, original)
    raise AssertionError(f"mutant {name} survived seed {seed} with patches {sorted(patches)}")


def check_counterfactual_suite() -> None:
    assert len(_MUTANTS) >= 8 and len({name for name, _, _ in _MUTANTS}) == len(_MUTANTS)
    unchecked: dict[str, Callable[..., Any]] = {"_check_report": lambda original, report: None}
    suite: list[dict[str, Any]] = []
    for seed in SEEDS:
        scenarios = _run_scenarios(seed)
        kills: dict[str, list[str]] = {}
        for name, attribute, mutant in _MUTANTS:
            guarded = _kill_reason(seed, name, {attribute: mutant})
            kills[name] = [guarded, _kill_reason(seed, name, {attribute: mutant, **unchecked})]
            assert all(kills[name]), f"seed {seed}: a kill of {name} must name the check that caught it"
        assert scenarios == _run_scenarios(seed), f"seed {seed}: replay must be deterministic after the mutants"
        suite.append({"seed": seed, "scenarios": scenarios, "kills": kills})
    encoded = json.dumps(suite, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    assert digest == SUITE_DIGEST, f"counterfactual suite digest drifted: {digest}"

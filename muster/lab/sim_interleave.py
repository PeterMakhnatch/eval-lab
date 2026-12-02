from __future__ import annotations

import json
import math
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from itertools import count
from pathlib import Path
from random import Random
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import patch

from muster.lab import api, episode, interleave, toy
from muster.lab.interleave import InterleaveConfig, InterleaveReport, SwapWitness
from muster.lab.schedule import Scripted, parse
from muster.sim_fixture import Run

if TYPE_CHECKING:
    from muster.lab.sim import Simulation

_PINNED = "81bd4522824d55d7701b26c3eaf0d6bf74b831d960e65011148084bbf3e4253d"
_REPLAYS = 3
_PAIR_TRIES = 6
State = dict[str, int]
Rule = Callable[[State, str, str, dict[str, Any]], int]
Scenario = Callable[[Run, "Simulation", Random], None]
Key = tuple[str, tuple[str, ...], str]


class _Case(NamedTuple):
    adapter: Any
    instance: dict
    lineup: dict[str, str]


class _World:
    def __init__(self, instance: dict, events: Path, rule: Rule) -> None:
        self.tokens = {f"token-{seat}": seat for seat in instance["seats"]}
        self.events, self.rule = events, rule
        self.state: State = {**instance["start"], "turn": 0}
        self.log: list[dict[str, Any]] = []

    def handle(self, method: str, path: str, token: str | None, body: object,
               client: str) -> api.Reply:
        seat = self.tokens.get(token or "")
        status = 200
        if seat is None:
            assert path == "/admin/close" and client == api.LOOPBACK
        else:
            status = self.rule(self.state, seat, path[1:], body if isinstance(body, dict) else {})
            self.state["turn"] += 1
        self.log.append({"seq": len(self.log) + 1, "seat": seat, "kind": path[1:],
                         "method": method, "status": status, "response": dict(self.state)})
        if seat is None:
            self.events.write_text("".join(json.dumps(event) + "\n" for event in self.log))
        return status, dict(self.state)


def _case(sim: Simulation, name: str, lineup: dict[str, str], start: State, rule: Rule,
          zoo: dict[str, api.Policy], won: Callable[[State], bool]) -> _Case:
    instance = {"id": "i01", "condition": "sim", "seats": sorted(lineup), "start": dict(start)}

    def score(events: list[dict], _instance: dict) -> dict[str, float]:
        final = events[-1]["response"]
        return {"reward": float(won(final)), "turns": float(final["turn"])}

    adapter = SimpleNamespace(
        NAME=name, conditions=lambda: ["sim"], instances=lambda condition: [instance],
        seats=lambda item: list(item["seats"]), score=score, policies=lambda: zoo, claims=list,
        make_world=lambda item, events, clock: _World(item, events, rule))
    return _Case(sim.count(adapter), instance, dict(lineup))


def _config(rng: Random) -> InterleaveConfig:
    return InterleaveConfig(random_probes=rng.randint(2, 5), seed=rng.getrandbits(64),
                            burst_sizes=tuple(sorted(rng.sample(range(2, 6), 2))))


def _rejects(call: Callable[[], object]) -> bool:
    try:
        call()
    except AssertionError:
        return True
    return False


def _labels(case: _Case, config: InterleaveConfig) -> list[str]:
    seats = sorted(case.lineup)
    starve = len(seats) > 1 and config.min_seat_share > 0.0
    return ["round_robin", "reverse_round", *(f"burst:{size}" for size in config.burst_sizes),
            *(f"starve:{seat}" for seat in seats if starve),
            *(f"random:{index}" for index in range(config.random_probes))]


def _brute_share(order: tuple[str, ...], seat: str) -> float:
    own = [index for index, name in enumerate(order) if name == seat]
    other = [index for index, name in enumerate(order) if name != seat]
    if not own or not other:
        return 1.0
    window = order[:min(own[-1], other[-1]) + 1]
    return window.count(seat) / len(window)


def _expected_hazards(report: InterleaveReport, config: InterleaveConfig) -> list[Key]:
    threshold, witness = config.pass_threshold, report.witness
    base, others = report.probes[0], report.probes[1:]
    failing = [probe for probe in report.probes if probe.reward < threshold]
    lucky = [probe.label for probe in others if probe.reward >= threshold]
    keys: list[Key] = []
    if witness is not None:
        keys.append(("order_race_witness", (witness.seat_first, witness.seat_second), ""))
    if base.reward >= threshold:
        for seat in sorted(base.steps) if len(base.steps) > 1 else ():
            labels = [probe.label for probe in failing if probe.label == f"starve:{seat}"]
            labels += [probe.label for probe in failing
                       if _brute_share(probe.order, seat) < config.min_seat_share]
            keys += [("starvation_hazard", (seat,), label) for label in labels[:1]]
        keys += [("burst_amplification", (), probe.label) for probe in failing
                 if probe.label.startswith("burst:")]
    elif lucky:
        keys.append(("flaky_pass_under_schedule", tuple(sorted(base.steps)), lucky[0]))
    return sorted(keys)


def _witness_holds(run: Run, step: str, case: _Case, witness: SwapWitness, threshold: float,
                   measure: str = "reward") -> None:
    first, second, index = witness.pass_order, witness.fail_order, witness.swap_index
    differ = [i for i in range(min(len(first), len(second))) if first[i] != second[i]]
    run.require(step, "one-swap", len(first) == len(second) and differ == [index, index + 1]
                and (first[index], first[index + 1]) == (second[index + 1], second[index])
                and (first[index], first[index + 1]) == (witness.seat_first, witness.seat_second)
                and sorted(first) == sorted(second), f"{first} {second} {index}")
    passed = episode.run(*case, Scripted(first)).rewards[measure]
    failed = episode.run(*case, Scripted(second)).rewards[measure]
    run.require(step, "witness-replay", passed >= threshold > failed
                and (passed, failed) == (witness.pass_reward, witness.fail_reward),
                f"pass order gives {passed}, fail order gives {failed}")


def _consistent(run: Run, step: str, case: _Case, report: InterleaveReport,
                config: InterleaveConfig, rng: Random) -> None:
    rewards = [probe.reward for probe in report.probes]
    passed = sum(reward >= config.pass_threshold for reward in rewards)
    stats = (report.baseline_reward, report.min_reward, report.max_reward, report.fragility_gap,
             report.pass_rate)
    run.require(step, "stats-recount", stats == (
        rewards[0], min(rewards), max(rewards), max(rewards) - min(rewards), passed / len(rewards)))
    run.require(step, "probe-plan", [probe.label for probe in report.probes]
                == _labels(case, config))
    base = report.probes[0]
    same = all((probe.reward, probe.ended) == (base.reward, base.ended) for probe in report.probes)
    crossing = 0 < passed < len(rewards)
    verdict = "race_broken" if crossing else "order_invariant" if same else "schedule_sensitive"
    run.require(step, "verdict-rule", report.verdict == verdict, report.verdict)
    run.require(step, "witness-iff-pass-and-fail", (report.witness is not None) == crossing)
    reported = sorted((hazard.kind, () if hazard.kind == "burst_amplification" else hazard.seats,
                       "" if hazard.kind == "order_race_witness" else hazard.probe_label)
                      for hazard in report.hazards)
    run.require(step, "hazard-recount", reported == _expected_hazards(report, config),
                str(reported))
    for probe in rng.sample(report.probes, min(_REPLAYS, len(report.probes))):
        replay = episode.run(*case, parse(probe.schedule_text), max_steps=config.max_steps)
        run.require(step, "probe-replay",
                    (replay.rewards[config.measure], replay.ended, replay.steps, replay.order)
                    == (probe.reward, probe.ended, probe.steps, probe.order), probe.label)
    if report.witness is not None:
        _witness_holds(run, step, case, report.witness, config.pass_threshold, config.measure)


def _invariant(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/invariant"
    seats = [f"p{number}" for number in range(1, rng.randint(1, 4) + 1)]
    amounts = {seat: [rng.randint(1, 9) for _ in range(rng.randint(1, 4))] for seat in seats}
    total = sum(map(sum, amounts.values()))

    def adder(seat: str) -> api.Play:
        for amount in amounts[seat]:
            yield "POST", "/add", {"n": amount}

    def rule(state: State, seat: str, kind: str, body: dict[str, Any]) -> int:
        state["total"] += body["n"]
        return 200

    case = _case(sim, "sim-commute", dict.fromkeys(seats, "adder"), {"total": 0}, rule,
                 {"adder": adder}, lambda final: final["total"] == total)
    config = _config(rng)
    report = interleave.analyze_interleavings(*case, config=config)
    run.require(step, "verdict", report.verdict == "order_invariant", report.verdict)
    run.require(step, "flat", report.fragility_gap == 0.0 and report.pass_rate == 1.0
                and report.min_reward == report.max_reward == report.baseline_reward == 1.0)
    run.require(step, "no-witness-no-hazard", report.witness is None and report.hazards == ())
    run.require(step, "all-done", all(probe.ended == "all_done" for probe in report.probes))
    _consistent(run, step, case, report, config, rng)


def _race_case(sim: Simulation, bystanders: dict[str, int]) -> _Case:
    def checker(seat: str) -> api.Play:
        _, data = yield "GET", "/check", None
        status, _ = yield "POST", "/act", {"version": data["version"]}
        if status == 200:
            yield "POST", "/confirm", None

    def bumper(seat: str) -> api.Play:
        yield "GET", "/peek", None
        yield "POST", "/bump", None

    def peeker(seat: str) -> api.Play:
        for _ in range(bystanders[seat]):
            yield "GET", "/peek", None

    def rule(state: State, seat: str, kind: str, body: dict[str, Any]) -> int:
        if kind == "bump":
            state["version"] += 1
        if kind == "act" and body.get("version") != state["version"]:
            return 409
        if kind == "act":
            state["done"] = 1
        return 200

    lineup = {"p1": "checker", "p2": "bumper", **dict.fromkeys(bystanders, "peeker")}
    zoo: dict[str, api.Policy] = {"checker": checker, "bumper": bumper, "peeker": peeker}
    return _case(sim, "sim-toctou", lineup, {"version": 0, "done": 0}, rule, zoo,
                 lambda final: final["done"] == 1)


def _race_direct(run: Run, sim: Simulation, rng: Random, case: _Case,
                 report: InterleaveReport) -> None:
    step = "interleave/race"
    fixed = _race_case(sim, {})
    witness = interleave.find_swap_witness(*fixed, ("p1", "p1", "p1", "p2", "p2"),
                                           ("p2", "p1", "p2", "p1"))
    run.require(step, "fixed-pair-witness", witness is not None and witness.swap_index == 2
                and witness.pass_order == ("p2", "p1", "p1", "p2", "p1")
                and witness.fail_order == ("p2", "p1", "p2", "p1", "p1"), str(witness))
    if witness is not None:
        _witness_holds(run, step, fixed, witness, 1.0)
    turns = [seat for seat, policy in case.lineup.items()
             for _ in range({"checker": 3, "bumper": 2}.get(policy, 0))]
    turns += [seat for seat in case.lineup if case.lineup[seat] == "peeker"] * 2
    orders = {True: report.probes[0].order, False: report.probes[1].order}
    for _ in range(_PAIR_TRIES):
        order = tuple(rng.sample(turns, len(turns)))
        orders[episode.run(*case, Scripted(order)).rewards["reward"] == 1.0] = order
    found = interleave.find_swap_witness(*case, orders[True], orders[False])
    run.require(step, "random-pair-witness", found is not None
                and {found.seat_first, found.seat_second} == {"p1", "p2"}, str(orders))
    if found is not None:
        _witness_holds(run, step, case, found, 1.0)
    swapped = interleave.find_swap_witness(*case, orders[False], orders[True])
    run.require(step, "no-witness-for-swapped-ends", swapped is None)


def _race(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/race"
    bystanders = {f"p{3 + number}": rng.randint(2, 3) for number in range(rng.randint(0, 2))}
    case = _race_case(sim, bystanders)
    config = _config(rng)
    report = interleave.analyze_interleavings(*case, config=config)
    witness = report.witness
    run.require(step, "round-passes-reverse-fails", report.baseline_reward == 1.0
                and report.probes[1].label == "reverse_round" and report.probes[1].reward == 0.0)
    run.require(step, "verdict", report.verdict == "race_broken" and report.fragility_gap == 1.0)
    run.require(step, "witness", witness is not None
                and {witness.seat_first, witness.seat_second} == {"p1", "p2"})
    races = [hazard for hazard in report.hazards if hazard.kind == "order_race_witness"]
    run.require(step, "race-finding", witness is not None and len(races) == 1
                and races[0].seats == (witness.seat_first, witness.seat_second)
                and races[0].severity == "critical")
    _consistent(run, step, case, report, config, rng)
    _race_direct(run, sim, rng, case, report)
    strict = replace(config, pass_threshold=2.0)
    graded = interleave.analyze_interleavings(*case, config=strict)
    run.require(step, "gap-without-pass", graded.verdict == "schedule_sensitive"
                and graded.fragility_gap == 1.0 and graded.pass_rate == 0.0
                and graded.witness is None and graded.hazards == ())
    _consistent(run, step, case, graded, strict, rng)


def _starvation(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/starvation"
    turns = rng.randint(2, 4)
    deadline = rng.randint(3, 2 * turns)

    def worker(seat: str) -> api.Play:
        for _ in range(turns):
            yield "POST", "/work", None

    def rule(state: State, seat: str, kind: str, body: dict[str, Any]) -> int:
        if seat == "p3" and state["claimed"] < 0:
            state["claimed"] = state["turn"]
        return 200

    case = _case(sim, "sim-deadline", dict.fromkeys(("p1", "p2", "p3"), "worker"),
                 {"claimed": -1}, rule, {"worker": worker},
                 lambda final: 0 <= final["claimed"] < deadline)
    config = _config(rng)
    report = interleave.analyze_interleavings(*case, config=config)
    probes = {probe.label: probe for probe in report.probes}
    found = [hazard for hazard in report.hazards if hazard.kind == "starvation_hazard"]
    run.require(step, "starve-probe", report.baseline_reward == 1.0
                and probes["starve:p3"].reward == 0.0
                and probes["starve:p3"].order == ("p1", "p2") * turns + ("p3",) * turns)
    run.require(step, "starved-seat", any(
        hazard.seats == ("p3",) and hazard.probe_label == "starve:p3" and hazard.severity == "high"
        for hazard in found), str(found))
    run.require(step, "other-seats", probes["starve:p1"].reward == probes["starve:p2"].reward == 1.0
                and all(hazard.probe_label not in ("starve:p1", "starve:p2") for hazard in found))
    run.require(step, "verdict", report.verdict == "race_broken" and report.witness is not None)
    _consistent(run, step, case, report, config, rng)
    open_share = replace(config, min_seat_share=0.0)
    relaxed = interleave.analyze_interleavings(*case, config=open_share)
    run.require(step, "zero-share-has-no-starvation", not any(
        hazard.kind == "starvation_hazard" for hazard in relaxed.hazards)
        and not any(probe.label.startswith("starve:") for probe in relaxed.probes))
    _consistent(run, step, case, relaxed, open_share, rng)


def _burst(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/burst"
    items = rng.randint(6, 8)

    def producer(seat: str) -> api.Play:
        for _ in range(items):
            yield "POST", "/put", None

    def consumer(seat: str) -> api.Play:
        for _ in range(items):
            yield "POST", "/take", None

    def rule(state: State, seat: str, kind: str, body: dict[str, Any]) -> int:
        state["broken"] |= int(bool(state["full"]) == (kind == "put"))
        state["full"] = int(kind == "put")
        return 200

    zoo: dict[str, api.Policy] = {"producer": producer, "consumer": consumer}
    case = _case(sim, "sim-handoff", {"p1": "producer", "p2": "consumer"},
                 {"full": 0, "broken": 0}, rule, zoo,
                 lambda final: not final["broken"] and not final["full"])
    config = _config(rng)
    report = interleave.analyze_interleavings(*case, config=config)
    found = [hazard for hazard in report.hazards if hazard.kind == "burst_amplification"]
    failed = {probe.label: probe for probe in report.probes
              if probe.label.startswith("burst:") and probe.reward < 1.0}
    run.require(step, "round-passes", report.baseline_reward == 1.0
                and report.probes[0].order == ("p1", "p2") * items)
    run.require(step, "burst-detected", bool(found) and all(
        hazard.probe_label in failed and hazard.severity == "high"
        and set(hazard.seats) <= {"p1", "p2"} for hazard in found), str(found))
    run.require(step, "each-failed-burst", {hazard.probe_label for hazard in found} == set(failed))
    run.require(step, "gap", report.fragility_gap == 1.0 and report.verdict == "race_broken"
                and 0.0 < report.pass_rate < 1.0)
    _consistent(run, step, case, report, config, rng)


def _flaky(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/flaky"
    early = rng.randint(0, 2)
    late = rng.randint(early, 3)

    def reader(seat: str) -> api.Play:
        for _ in range(early):
            yield "GET", "/idle", None
        yield "GET", "/read", None

    def publisher(seat: str) -> api.Play:
        for _ in range(late):
            yield "GET", "/idle", None
        yield "POST", "/publish", None

    def rule(state: State, seat: str, kind: str, body: dict[str, Any]) -> int:
        if kind == "publish":
            state["published"] = 1
        if kind == "read":
            state["seen"] = state["published"]
        return 200

    zoo: dict[str, api.Policy] = {"reader": reader, "publisher": publisher}
    case = _case(sim, "sim-lucky", {"p1": "reader", "p2": "publisher"},
                 {"published": 0, "seen": 0}, rule, zoo, lambda final: final["seen"] == 1)
    config = _config(rng)
    report = interleave.analyze_interleavings(*case, config=config)
    probes = {probe.label: probe for probe in report.probes}
    found = [hazard for hazard in report.hazards if hazard.kind == "flaky_pass_under_schedule"]
    run.require(step, "round-fails-starve-passes", report.baseline_reward == 0.0
                and probes["starve:p1"].reward == 1.0)
    run.require(step, "flaky-detected", len(found) == 1 and found[0].seats == ("p1", "p2")
                and probes[found[0].probe_label].reward == 1.0, str(found))
    run.require(step, "witness", report.witness is not None and report.verdict == "race_broken")
    run.require(step, "hazard-kinds", {hazard.kind for hazard in report.hazards}
                == {"flaky_pass_under_schedule", "order_race_witness"})
    _consistent(run, step, case, report, config, rng)


def _toy(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/toy"
    adapter = sim.count(toy.family())
    instance = rng.choice(adapter.instances("busy"))
    seats = adapter.seats(instance)
    config = InterleaveConfig(random_probes=3, burst_sizes=(3,), seed=rng.getrandbits(32))
    naive = _Case(adapter, instance, dict.fromkeys(seats, "naive"))
    oracle = _Case(adapter, instance, dict.fromkeys(seats, "oracle"))
    report = interleave.analyze_interleavings(*naive, config=config)
    repeated = interleave.analyze_interleavings(*naive, config=config)
    run.require(step, "canonical", report == repeated and report.digest == repeated.digest)
    run.require(step, "round-loses", report.baseline_reward == 0.0
                and report.probes[0].order == tuple(seats) * 3)
    _consistent(run, step, naive, report, config, rng)
    steady = interleave.analyze_interleavings(*oracle, config=config)
    run.require(step, "oracle-invariant", steady.verdict == "order_invariant"
                and steady.pass_rate == 1.0 and steady.hazards == ()
                and all(probe.ended == "all_done" for probe in steady.probes), steady.verdict)
    _consistent(run, step, oracle, steady, config, rng)
    serial = tuple(seat for seat in seats for _ in range(3))
    witness = interleave.find_swap_witness(*naive, serial, report.probes[0].order)
    run.require(step, "naive-witness", witness is not None)
    if witness is not None:
        _witness_holds(run, step, naive, witness, 1.0)


_BAD_CONFIGS: dict[str, dict[str, Any]] = {
    "threshold-nan": {"pass_threshold": math.nan}, "threshold-inf": {"pass_threshold": math.inf},
    "threshold-negative-inf": {"pass_threshold": -math.inf},
    "threshold-bool": {"pass_threshold": True}, "probes-bool": {"random_probes": True},
    "probes-negative": {"random_probes": -1}, "probes-unbounded": {"random_probes": 10**9},
    "burst-zero": {"burst_sizes": (2, 0)}, "burst-negative": {"burst_sizes": (-3,)},
    "burst-unbounded": {"burst_sizes": (10**9,)}, "burst-repeat": {"burst_sizes": (2, 2)},
    "burst-list": {"burst_sizes": [2]}, "probes-float": {"random_probes": 2.0},
    "share-nan": {"min_seat_share": math.nan}, "burst-many": {"burst_sizes": tuple(range(1, 40))},
    "share-negative": {"min_seat_share": -0.01}, "share-above-1": {"min_seat_share": 1.01},
    "steps-zero": {"max_steps": 0}, "steps-unbounded": {"max_steps": api.MAX_STEPS + 1},
    "seed-negative": {"seed": -1}, "seed-wide": {"seed": 2**64}, "measure-empty": {"measure": ""},
}


def _rescored(case: _Case, rewards: dict[str, float]) -> _Case:
    fields = {**vars(case.adapter), "score": lambda events, instance: dict(rewards)}
    return _Case(SimpleNamespace(**fields), case.instance, case.lineup)


def _bad_calls(run: Run, step: str, case: _Case) -> None:
    orders = ("p1", "p1", "p1", "p2", "p2"), ("p2", "p1", "p2", "p1")
    analyze, find = interleave.analyze_interleavings, interleave.find_swap_witness
    calls: dict[str, Callable[[], object]] = {
        "empty-lineup": lambda: analyze(case.adapter, case.instance, {}),
        "seat-with-comma": lambda: analyze(case.adapter, case.instance, {"p1,p2": "checker"}),
        "missing-seat": lambda: analyze(case.adapter, case.instance, {"p1": "checker"}),
        "witness-threshold-nan": lambda: find(*case, *orders, pass_threshold=math.nan),
        "witness-threshold-inf": lambda: find(*case, *orders, pass_threshold=math.inf),
        "witness-empty-order": lambda: find(*case, (), orders[1]),
        "witness-unknown-seat": lambda: find(*case, orders[0], ("p2", "p9")),
        "witness-steps-zero": lambda: find(*case, *orders, max_steps=0),
    }
    aux = InterleaveConfig(measure="aux")
    for reward in (math.nan, math.inf, -math.inf):
        broken = _rescored(case, {"reward": reward})
        calls[f"reward-{reward}"] = partial(analyze, *broken)
        calls[f"witness-reward-{reward}"] = partial(find, *broken, *orders)
        other = _rescored(case, {"reward": 1.0, "aux": reward})
        calls[f"measure-{reward}"] = partial(analyze, *other, config=aux)
        calls[f"witness-measure-{reward}"] = partial(find, *other, *orders, measure="aux")
    absent = InterleaveConfig(measure="absent")
    calls["measure-absent"] = lambda: analyze(*case, config=absent)
    calls["witness-measure-absent"] = lambda: find(*case, *orders, measure="absent")
    for name, call in calls.items():
        run.require(step, f"reject-{name}", _rejects(call))


def _bad_records(run: Run, step: str, report: InterleaveReport, rng: Random) -> None:
    witness, probe = report.witness, rng.choice(report.probes)
    assert witness is not None and report.hazards
    shuffled = tuple(reversed(witness.pass_order))
    changes: list[tuple[str, Any, dict[str, Any]]] = [
        ("witness-index", witness, {"swap_index": witness.swap_index + rng.choice((-1, 1))}),
        ("witness-index-high", witness, {"swap_index": len(witness.pass_order) - 1}),
        ("witness-same-orders", witness, {"fail_order": witness.pass_order}),
        ("witness-far-orders", witness, {"fail_order": shuffled}),
        ("witness-short-order", witness, {"fail_order": witness.fail_order[:-1]}),
        ("witness-seats", witness, {"seat_first": witness.seat_second}),
        ("witness-reward-nan", witness, {"pass_reward": math.nan}),
        ("witness-rewards-equal", witness, {"pass_reward": witness.fail_reward}),
        ("probe-reward-nan", probe, {"reward": math.nan}),
        ("probe-end", probe, {"ended": "crashed"}),
        ("probe-steps", probe, {"steps": {**probe.steps, "p1": probe.steps["p1"] + 1}}),
        ("probe-order-list", probe, {"order": list(probe.order)}),
        ("hazard-kind", report.hazards[0], {"kind": "deadlock"}),
        ("hazard-severity", report.hazards[0], {"severity": "low"}),
        ("hazard-no-seats", report.hazards[0], {"seats": ()}),
        ("hazard-seat-repeat", report.hazards[0], {"seats": ("p1", "p1")}),
        ("report-verdict", report, {"verdict": "order_invariant"}),
        ("report-verdict-weak", report, {"verdict": "schedule_sensitive"}),
        ("report-digest", report, {"digest": "0" * 64}),
        ("report-gap", report, {"fragility_gap": 0.5}),
        ("report-pass-rate", report, {"pass_rate": rng.choice((0.25, 1.5, -0.5, math.nan))}),
        ("report-no-witness", report, {"witness": None}),
        ("report-no-hazards", report, {"hazards": ()}),
        ("report-no-baseline", report, {"probes": report.probes[1:]}),
        ("report-no-probes", report, {"probes": ()}),
        ("report-probe-repeat", report, {"probes": (*report.probes, report.probes[-1])}),
    ]
    for name, record, fields in changes:
        run.require(step, f"reject-{name}",
                    _rejects(lambda record=record, fields=fields: replace(record, **fields)))


def _adversarial(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/adversarial"
    for name, fields in _BAD_CONFIGS.items():
        run.require(step, f"reject-config-{name}",
                    _rejects(lambda fields=fields: InterleaveConfig(**fields)))
    case = _race_case(sim, {})
    _bad_calls(run, step, case)
    report = interleave.analyze_interleavings(*case, config=_config(rng))
    run.require(step, "report-for-records", report.witness is not None and bool(report.hazards))
    if report.witness is not None and report.hazards:
        _bad_records(run, step, report, rng)
    kept = [interleave.ScheduleProbe(**vars(probe)) for probe in report.probes]
    run.require(step, "valid-records-accepted", tuple(kept) == report.probes
                and all(interleave.HazardFinding(**vars(hazard)) == hazard
                        for hazard in report.hazards))


def _digest_checks(run: Run, sim: Simulation, rng: Random) -> None:
    step = "interleave/digest"
    case = _race_case(sim, {"p3": 2})
    config = InterleaveConfig(seed=rng.getrandbits(64), random_probes=rng.randint(0, 5))
    first = interleave.analyze_interleavings(*case, config=config)
    second = interleave.analyze_interleavings(*case, config=config)
    stats = (first.baseline_reward, first.min_reward, first.max_reward, first.fragility_gap,
             first.pass_rate)
    run.require(step, "same-input-same-report", first == second and first.digest == second.digest)
    run.require(step, "digest-recount", len(first.digest) == 64 and first.digest
                == interleave._digest(first.verdict, stats, first.probes, first.witness,
                                      first.hazards))
    run.require(step, "digest-ignores-probe-order", first.digest == interleave._digest(
        first.verdict, stats, first.probes[::-1], first.witness, first.hazards[::-1]))
    other = interleave.analyze_interleavings(*_race_case(sim, {}), config=config)
    run.require(step, "other-world-other-digest", other.digest != first.digest)
    if run.seed == 0:
        pinned = interleave.analyze_interleavings(*_race_case(sim, {}))
        run.require(step, "pinned-digest", pinned.digest == _PINNED, pinned.digest)


def _mutations() -> dict[str, tuple[Scenario, list[tuple[object, str, Any]]]]:
    module, stats, calls = interleave, interleave._stats, count()
    return {
        "witness_dropped": (_race, [(module, "find_swap_witness", lambda *a, **k: None)]),
        "bisect_stuck_at_start": (_race, [(module, "_boundary", lambda passes_at, total: 0)]),
        "swap_distance_skipped": (_race, [
            (module, "_order_at", lambda start, target, distances, steps: target if steps else start),
            (SwapWitness, "__post_init__", lambda self: None)]),
        "alignment_skipped": (_race, [(module, "_align", lambda first, second: ((first, second),))]),
        "verdict_skipped": (_race, [(module, "_verdict", lambda *parts: "order_invariant")]),
        "compare_flipped": (_invariant, [
            (module, "_passes", lambda reward, threshold: reward < threshold)]),
        "starvation_dropped": (_starvation, [(module, "_starvation", lambda *parts: [])]),
        "share_zeroed": (_starvation, [(module, "_contention_share", lambda probe, seat: 0.0)]),
        "burst_dropped": (_burst, [(module, "_burst_amplification", lambda *parts: [])]),
        "gap_skipped": (_burst, [
            (module, "_stats", lambda *parts: (*stats(*parts)[:3], 0.0, 1.0))]),
        "flaky_dropped": (_flaky, [(module, "_flaky", lambda *parts: [])]),
        "digest_unstable": (_digest_checks, [
            (module, "_digest", lambda *parts: f"{next(calls):064x}")]),
        "measure_guard_dropped": (_adversarial, [
            (module, "_measure", lambda result, measure: result.rewards.get(measure, 0.0))]),
    }


def _rng(scenario: Scenario, seed: int) -> Random:
    return Random(f"interleave/{getattr(scenario, '__name__', 'scenario')}/{seed}")


def _mutants(sim: Simulation) -> None:
    step = "interleave/mutants"
    mutations = _mutations()
    sim.require(step, "at-least-10", len(mutations) >= 10)
    for name, (scenario, patches) in mutations.items():
        scratch = Run(sim.seed)
        with ExitStack() as stack:
            for target, attribute, value in patches:
                stack.enter_context(patch.object(target, attribute, value))
            with scratch.section(step):
                scenario(scratch, sim, _rng(scenario, sim.seed))
        sim.require(step, name, bool(scratch.failures), "the target scenario did not fail")


_SCENARIOS: tuple[Scenario, ...] = (_invariant, _race, _starvation, _burst, _flaky, _toy,
                                    _adversarial, _digest_checks)


def check(sim: Simulation) -> None:
    assert 0 <= sim.seed <= 2**64 - 1
    for scenario in _SCENARIOS:
        with sim.section(f"interleave/{getattr(scenario, '__name__', 'scenario').strip('_')}"):
            scenario(sim, sim, _rng(scenario, sim.seed))
    if sim.seed == 0:
        _mutants(sim)

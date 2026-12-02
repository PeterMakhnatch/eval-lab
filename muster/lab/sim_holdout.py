from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import dataclass, replace
from fractions import Fraction
from io import StringIO
from itertools import product
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Protocol
from unittest.mock import patch

from muster.commands import holdout as holdout_command
from muster.lab import api, holdout, toy

_CONDITIONS = ("calm", "busy")
_COUNT = 10
_CUED = 8
_VALUES = tuple(range(20, 84, 4))
_GUESS = 48
_CHANCE = Fraction(1, len(_VALUES))
_TAIL_MAX_N = 10
_SKILLS = {"id": "skills", "type": "skills", "measure": "reward",
           "policies": {"oracle": ["sum"], "cue": [], "guess": []},
           "conditions": {"calm": [], "busy": ["sum"]}}


class Measured(Protocol):
    seed: int

    def measure(self, step: str) -> AbstractContextManager[None]: ...

    def require(self, step: str, invariant: str, holds: bool, detail: str = "") -> None: ...


def _cue(seat: str) -> api.Play:
    if seat != "p1":
        yield "GET", "/rules", None
        return
    status, data = yield "GET", "/orders", None
    assert status == 200
    own = data["orders"]
    yield "POST", "/set", {"value": sum(own) + 4 * own[0]}


def _guess(seat: str) -> api.Play:
    if seat != "p1":
        yield "GET", "/rules", None
        return
    status, data = yield "GET", "/orders", None
    assert status == 200
    yield "POST", "/set", {"value": sum(data["orders"]) + _GUESS}


def _instances(seed: str, condition: str, cued: int, broken: bool) -> list[dict]:
    assert condition in _CONDITIONS and 0 <= cued <= _COUNT
    rng = Random(f"{seed}/{condition}")
    hidden = rng.sample(_VALUES, _COUNT)
    marked = set(rng.sample(range(_COUNT), cued))
    rows = []
    for index, others in enumerate(hidden):
        firsts = [value // 4 for value in _VALUES if value != others]
        own = [others // 4 if index in marked else rng.choice(firsts),
               rng.randint(1, 20), rng.randint(1, 20)]
        split = rng.randint(1, others - 1)
        orders = ({"p1": own, "p2": [], "p3": []} if condition == "calm"
                  else {"p1": own, "p2": [split], "p3": [others - split]})
        total = sum(sum(values) for values in orders.values()) + int(broken and index == 0)
        rows.append({"id": f"i{index + 1:02d}", "condition": condition, "orders": orders,
                     "secret": f"{rng.getrandbits(64):016x}", "total": total})
    return rows


def _adapter(rows: dict[str, list[dict]]) -> SimpleNamespace:
    base = toy.family()

    def instances(condition: str) -> list[dict]:
        return deepcopy(rows[condition])

    def policies() -> dict[str, api.Policy]:
        return {"oracle": base.policies()["oracle"], "cue": _cue, "guess": _guess}

    return SimpleNamespace(**{**vars(base), "NAME": "toy-cue", "conditions": lambda: list(_CONDITIONS),
                              "instances": instances, "policies": policies,
                              "claims": lambda: [deepcopy(_SKILLS)]})


@dataclass
class ToySource:
    family: str
    seed: str
    mode: str

    def provenance(self) -> dict[str, Any]:
        return {"version": None, "source_digest": None, "muster_revision": None, "mode": self.mode}

    def rejects(self, seed: str) -> bool:
        if seed == self.seed:
            return False
        return self.mode == "exhausted" or hashlib.sha256(seed.encode()).digest()[0] < 64

    def rows(self, seed: str) -> dict[str, list[dict]]:
        cued = 0 if self.mode == "plain" else _CUED
        broken = self.mode == "broken" and seed != self.seed
        return {condition: _instances(seed, condition, cued, broken) for condition in _CONDITIONS}

    @contextmanager
    def open(self, seed: str) -> Iterator[holdout.Cohort]:
        if self.rejects(seed):
            raise holdout.Rejected(f"AssertionError: planted rejection of {seed}")
        rows = self.rows(seed)
        yield holdout.Cohort(seed, _adapter(rows), rows)


@dataclass
class ScriptedSource(ToySource):
    outcomes: dict[str, str]
    attempted: list[str]

    def provenance(self) -> dict[str, Any]:
        return {"version": f"{self.mode}-v2", "source_digest": hashlib.sha256(self.seed.encode()).hexdigest(),
                "muster_revision": {"commit": "b" * 40, "tracked_changes": False}, "mode": self.mode}

    def rejects(self, seed: str) -> bool:
        return self.outcomes[seed] == "rejected"

    def rows(self, seed: str) -> dict[str, list[dict]]:
        cued = 0 if self.mode == "plain" else _CUED - tuple(self.outcomes).index(seed)
        broken = self.outcomes[seed] == "invalid"
        return {condition: _instances(seed, condition, cued, broken) for condition in _CONDITIONS}

    @contextmanager
    def open(self, seed: str) -> Iterator[holdout.Cohort]:
        self.attempted.append(seed)
        with super().open(seed) as cohort:
            yield cohort


def _scripted(seed: str, mode: str, options: holdout.Options, outcomes: tuple[str, ...]) -> ScriptedSource:
    assert 1 <= len(outcomes) <= _CUED and set(outcomes) <= {"rejected", "accepted", "invalid"}
    names = [seed, *(f"{seed}-{options.suffix}{options.first + i}" for i in range(len(outcomes)))]
    return ScriptedSource("toy-cue", seed, mode, dict(zip(names, ("built", *outcomes), strict=True)), [])


def _passes(policy: str, row: dict) -> bool:
    own = row["orders"]["p1"]
    return sum(own) + (4 * own[0] if policy == "cue" else _GUESS) == row["total"]


def _expected(source: ToySource, seed: str) -> dict[tuple[str, str], int]:
    return {(policy, condition): sum(_passes(policy, row) for row in rows)
            for condition, rows in source.rows(seed).items() for policy in ("cue", "guess")}


def _seeds(sim: Measured, step: str, source: ToySource, report: dict, options: holdout.Options) -> list[str]:
    built, *held = report["seeds"]
    sim.require(step, "built-first", built["seed"] == source.seed and built["status"] == "built")
    names = [f"{source.seed}-{options.suffix}{n}"
             for n in range(options.first, options.first + len(held))]
    sim.require(step, "seed-names", [row["seed"] for row in held] == names, str(names))
    for row in held:
        rejected = source.rejects(row["seed"])
        sim.require(step, "rejected-iff-generator-rejects",
                    (row["status"] == "rejected") == rejected, row["seed"])
        sim.require(step, "rejection-reason", not rejected or "planted rejection" in row["reason"])
    accepted = [row["seed"] for row in held if row["status"] == "accepted"]
    sim.require(step, "cohort-count", len(accepted) == options.cohorts, str(accepted))
    sim.require(step, "bounded-tries", len(held) <= options.max_tries)
    return accepted


def _cells(sim: Measured, step: str, source: ToySource, report: dict, played: list[str]) -> None:
    built = _expected(source, source.seed)
    by_seed = [_expected(source, seed) for seed in played]
    cells = {(cell["policy"], cell["condition"]): cell for cell in report["cells"]}
    sim.require(step, "cell-grid", cells.keys() == built.keys() and len(report["cells"]) == len(built),
                str(list(cells)))
    for key, cell in cells.items():
        sim.require(step, "built-count", cell["built"]["passes"] == built[key]
                    and cell["built"]["total"] == _COUNT, f"{key} {cell['built']}")
        counts = [row[key] for row in by_seed]
        sim.require(step, "heldout-count", cell["heldout"]["passes"] == sum(counts)
                    and cell["heldout"]["total"] == _COUNT * len(played), f"{key} {cell['heldout']}")
        sim.require(step, "by-seed-counts", cell["heldout_by_seed"] == counts,
                    f"{key}: {cell['heldout_by_seed']} != {counts}")
        sim.require(step, "no-errors", cell["built"]["errors"] == cell["heldout"]["errors"] == 0)
        sim.require(step, "calm-control", (cell["decision"] == "control") == (key[1] == "calm"))
        sim.require(step, "guess-at-most-1-per-cohort",
                    key[0] != "guess" or cell["heldout"]["passes"] <= len(played))


def _cued(sim: Measured, rng: Random, options: holdout.Options) -> None:
    step = "holdout/cue"
    source = ToySource("toy-cue", f"toy-{rng.getrandbits(32):08x}", "cue")
    report = holdout.study(source, options)
    sim.require(step, "valid", report["valid"], str(report["reason"]))
    if not report["valid"]:
        return
    sim.require(step, "exit-replicated", holdout.exit_code(report) == 1)
    accepted = _seeds(sim, step, source, report, options)
    _cells(sim, step, source, report, accepted)
    decisions = {(cell["policy"], cell["condition"]): cell["decision"] for cell in report["cells"]}
    sim.require(step, "cue-replicated", decisions.get(("cue", "busy")) == "replicated")
    sim.require(step, "guess-at-chance", decisions.get(("guess", "busy")) == "not replicated")
    oracle = report["oracle"]
    sim.require(step, "oracle-full", oracle["heldout"]["passes"] == oracle["heldout"]["total"]
                == 2 * _COUNT * options.cohorts and oracle["built"]["passes"] == 2 * _COUNT)


def _plain(sim: Measured, rng: Random, options: holdout.Options) -> None:
    step = "holdout/plain"
    source = ToySource("toy-cue", f"toy-{rng.getrandbits(32):08x}", "plain")
    report = holdout.study(source, options)
    sim.require(step, "valid", report["valid"], str(report["reason"]))
    if report["valid"]:
        accepted = _seeds(sim, step, source, report, options)
        _cells(sim, step, source, report, accepted)
        sim.require(step, "exit-none", holdout.exit_code(report) == 0)
        sim.require(step, "no-replication", report["summary"]["replicated"] == 0)


def _invalid(sim: Measured, rng: Random, options: holdout.Options) -> None:
    for mode, needle in (("broken", "oracle is below 1.0"), ("exhausted", "held-out cohorts pass")):
        step = f"holdout/{mode}"
        source = ToySource("toy-cue", f"toy-{rng.getrandbits(32):08x}", mode)
        report = holdout.study(source, options)
        sim.require(step, "invalid", not report["valid"] and holdout.exit_code(report) == 2)
        sim.require(step, "reason", needle in (report["reason"] or ""), str(report["reason"]))
        held = report["seeds"][1:]
        if mode == "exhausted":
            sim.require(step, "all-tries-rejected", len(held) == options.max_tries
                        and all(row["status"] == "rejected" for row in held))
        else:
            sim.require(step, "first-cohort-invalid", [row["status"] for row in held
                                                       if row["status"] != "rejected"] == ["invalid"])


def _boundary_report(sim: Measured, step: str, source: ScriptedSource, report: dict,
                     expected: list[tuple[str, str]]) -> None:
    sim.require(step, "exact-attempts", source.attempted == [seed for seed, _ in expected],
                str(source.attempted))
    trace = [(row["seed"], row["status"]) for row in report["seeds"]]
    sim.require(step, "exact-seed-report", trace == expected, str(trace))
    provenance = source.provenance()
    sim.require(step, "provenance", all(report.get(k) == v for k, v in provenance.items())
                and (report["family"], report["seed"]) == (source.family, source.seed), str(provenance))
    played = [seed for seed, status in expected[1:] if status != "rejected"]
    missing = 0
    for row, (seed, status) in zip(report["seeds"], expected, strict=False):
        oracle = row["oracle"]
        if status == "rejected":
            sim.require(step, "rejected-unplayed", oracle is None
                        and row["reason"] == f"AssertionError: planted rejection of {seed}", str(row))
            continue
        errors = len(_CONDITIONS) if status == "invalid" else 0
        total = _COUNT * len(_CONDITIONS)
        sim.require(step, "cohort-oracle", oracle is not None and oracle["total"] == total
                    and oracle["passes"] == total - errors and oracle["errors"] == errors, str(row))
        if errors:
            missing += errors
            sim.require(step, "oracle-failure-location", "calm/i01" in (row["reason"] or "")
                        and row["reason"] == oracle["first_error"], str(row))
    tally = report["oracle"]["heldout"]
    total = _COUNT * len(_CONDITIONS) * len(played)
    sim.require(step, "aggregate-oracle", (tally["total"], tally["passes"], tally["errors"])
                == (total, total - missing, missing), str(tally))
    _cells(sim, step, source, report, played)


def _boundaries(sim: Measured, rng: Random, options: holdout.Options) -> None:
    cases = (
        ("late-oracle", 3, 4, 3, ("accepted", "rejected", "invalid", "accepted")),
        ("early-stop", 2, 4, 3, ("accepted", "rejected", "accepted", "accepted")),
        ("partial-exhaustion", 2, 4, 4, ("rejected", "accepted", "rejected", "rejected", "accepted")),
        ("at-bound", 2, 4, 4, ("rejected", "accepted", "rejected", "accepted", "accepted")),
    )
    for mode, cohorts, limit, tries, outcomes in cases:
        step = f"holdout/{mode}"
        request = replace(options, cohorts=cohorts, max_tries=limit)
        source = _scripted(f"toy-{rng.getrandbits(32):08x}", mode, request, outcomes)
        expected = list(source.outcomes.items())[:tries + 1]
        reason = None
        if mode == "late-oracle":
            reason = (f"held-out cohort {expected[-1][0]} is invalid: the oracle is below 1.0 on "
                      f"{len(_CONDITIONS)} of {_COUNT * len(_CONDITIONS)} instances")
        elif mode == "partial-exhaustion":
            reason = f"only 1 of {cohorts} held-out cohorts pass the generator's checks in {limit} seeds"
        report = holdout.study(source, request)
        sim.require(step, "stop-reason", report["valid"] == (reason is None) and report["reason"] == reason,
                    f"expected={reason!r}, got={report['reason']!r}")
        sim.require(step, "trial-limits", report["request"]["max_tries"] == limit
                    and report["request"]["cohorts"] == cohorts, str(report["request"]))
        _boundary_report(sim, step, source, report, expected)


def _report_bytes(report: dict) -> bytes:
    return json.dumps(report, sort_keys=True, allow_nan=False).encode()


def _policy_replay(sim: Measured, rng: Random, options: holdout.Options) -> None:
    step = "holdout/policies"
    source = _scripted(f"toy-{rng.getrandbits(32):08x}", "ordered", options, ("accepted",))
    missing = f"missing-{rng.getrandbits(16):04x}*"
    try:
        holdout.study(source, replace(options, policies=("cue", missing)))
    except holdout.UsageError as error:
        sim.require(step, "unmatched-pattern-identified", missing in str(error), str(error))
    else:
        sim.require(step, "unmatched-pattern-rejected", False, missing)

    seats = ["p1", "p2", "p3"]
    rng.shuffle(seats)
    first = "order:" + ",".join(seats)
    shuffled = "order:" + ",".join(reversed(seats))
    patterns, exact = ("or?cle", "*e", "or*", "oracle"), ("oracle", "cue")
    options = replace(options, policies=patterns, cohorts=1, max_tries=1, schedule=first)
    report = holdout.study(source, options)
    sim.require(step, "valid", report["valid"], str(report["reason"]))
    sim.require(step, "requested-selectors", report["request"]["policies"] == list(patterns)
                and report["request"]["schedule"] == first, str(report["request"]))
    names = [row["name"] for row in report["policies"]]
    sim.require(step, "first-match-policy-order", names == list(exact), str(names))
    grid = [(row["policy"], row["condition"]) for row in report["cells"]]
    sim.require(step, "no-duplicate-cells", grid == list(product(exact, _CONDITIONS)), str(grid))
    calm = [row for row in report["cells"] if row["condition"] == "calm"]
    sim.require(step, "qualifying-calm-is-control", any(row["meets_rule"] for row in calm)
                and all(not row["applies"] and row["decision"] == "control" for row in calm), str(calm))
    sim.require(step, "controls-excluded", report["summary"] == {
        "cells": 4, "applicable": 1, "controls": 3, "replicated": 1,
        "replicated_cells": ["cue@busy"]}, str(report["summary"]))

    for invariant, selections, schedule in (("shuffled-seats", patterns, shuffled),
                                           ("exact-vs-wildcard", exact, first),
                                           ("byte-identical-replay", patterns, first)):
        other = holdout.study(source, replace(options, policies=selections, schedule=schedule))
        request = {**report["request"], "policies": list(selections), "schedule": schedule}
        expected = {**report, "request": request}
        sim.require(step, invariant, _report_bytes(other) == _report_bytes(expected),
                    f"policies={selections} schedule={schedule}")


def _command_text(sim: Measured, step: str, report: dict, text: str) -> None:
    lines = text.splitlines()
    seeds = []
    for seed in report["seeds"]:
        oracle = seed["oracle"]
        line = f"seed {seed['seed']}: {seed['status']}"
        if oracle is not None:
            line += f" oracle {oracle['passes']}/{oracle['total']}"
        if seed["reason"]:
            line += f": {seed['reason']}"
        seeds.append(line)
    sim.require(step, "text-seeds", [line for line in lines if line.startswith("seed ")] == seeds,
                str(seeds))
    rows = ["policy condition lacks built held-out by seed P(X>=h) decision"]
    for cell in report["cells"]:
        counts = [f"{t['passes']}/{t['total']}" for t in (cell["built"], cell["heldout"])]
        lacks = ",".join(cell["lacks"]) or "-"
        tail = "-" if cell["heldout_tail"] is None else f"{cell['heldout_tail']:.3g}"
        rows.append(" ".join((cell["policy"], cell["condition"], lacks, *counts,
                              "+".join(map(str, cell["heldout_by_seed"])), tail, cell["decision"])))
    table = [" ".join(line.split()) for line in lines[3 + len(seeds):-2]]
    sim.require(step, "text-table", table == rows, str(table))
    summary = report["summary"]
    verdict = (f"{summary['replicated']} of {summary['applicable']} applicable cells replicated "
               f"({summary['controls']} controls)" if report["valid"] else f"INVALID: {report['reason']}")
    wall = report["time"]["wall_seconds"]
    sim.require(step, "text-summary", lines[-2:] == [f"result: {verdict}", f"wall: {wall:.2f} s"],
                str(lines[-2:]))
    rule = report["rule"]
    sim.require(step, "text-header", lines[:3] == [
        f"holdout {report['family']} {report['version']} (seed {report['seed']})",
        f"rule: {rule['text']}; chance {rule['chance'] or 'not given'}",
        f"measure: {report['measure']} ({report['measure_basis']})"], str(lines[:3]))


def _command_run(source: ScriptedSource, args: argparse.Namespace) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    timer = SimpleNamespace(monotonic=iter((10.0, 11.25)).__next__)
    with (patch.object(holdout, "FamilySource", return_value=source),
          patch.object(holdout_command, "time", timer),
          patch.object(holdout_command, "now", return_value="2030-01-02T03:04:05Z"),
          redirect_stdout(stdout), redirect_stderr(stderr)):
        status = holdout_command.run(args)
    return status, stdout.getvalue(), stderr.getvalue()


def _command_contract(sim: Measured, rng: Random, options: holdout.Options) -> None:
    parser = argparse.ArgumentParser()
    holdout_command.configure(parser)
    with TemporaryDirectory(prefix="muster-holdout-sim-") as folder:
        for mode, expected, last in (("cue", 1, "accepted"), ("plain", 0, "accepted"),
                                     ("late-oracle", 2, "invalid")):
            step = f"holdout/command/{mode}"
            source = _scripted(f"cli-{rng.getrandbits(32):08x}", mode, options,
                               ("rejected", "accepted", last))
            out = Path(folder) / mode
            args = parser.parse_args([source.family, "--policy", "cue, gu*", "--cohorts", "2",
                                      "--max-tries", "3", "--first-seed", str(options.first),
                                      "--seed-suffix", options.suffix, "--out", str(out),
                                      *([] if mode == "plain" else ["--chance", str(_CHANCE)])])
            code, text, error = _command_run(source, args)
            sim.require(step, "command-exit", code == expected and not error, f"exit={code} {error}")
            encoded = (out / "holdout.json").read_bytes()
            report = json.loads(encoded)
            sim.require(step, "reported-verdict", report["valid"] == (expected != 2)
                        and report["summary"]["replicated"] == int(mode != "plain"), str(report["summary"]))
            sim.require(step, "frozen-time", report["time"] ==
                        {"started": "2030-01-02T03:04:05Z", "wall_seconds": 1.25}, str(report["time"]))
            _command_text(sim, step, report, text)
            if mode == "cue":
                args.json = True
                code, replay, error = _command_run(source, args)
                sim.require(step, "json-replay-bytes", code == expected and not error and replay.encode() == encoded,
                            f"exit={code} {error}")


def _brute_tail(n: int, k: int, p: Fraction) -> Fraction:
    total = Fraction(0)
    for outcome in product((0, 1), repeat=n):
        if sum(outcome) >= k:
            weight = Fraction(1)
            for bit in outcome:
                weight *= p if bit else 1 - p
            total += weight
    return total


def _tails(sim: Measured, rng: Random) -> None:
    step = "holdout/tail"
    for _ in range(4):
        n = rng.randint(2, _TAIL_MAX_N)
        k = rng.randint(1, n - 1)
        p = Fraction(rng.randint(1, 15), 16)
        sim.require(step, "exact-binomial",
                    holdout.binomial_tail(n, k, p) == _brute_tail(n, k, p), f"n={n} k={k} p={p}")
    n = rng.randint(2, _TAIL_MAX_N)
    probs = (Fraction(0), Fraction(rng.randint(1, 7), 16),
             Fraction(rng.randint(8, 15), 16), Fraction(1))
    rows = [[holdout.binomial_tail(n, k, p) for k in range(n + 2)] for p in probs]
    for p, tails in zip(probs, rows, strict=True):
        detail = f"n={n} p={p}"
        sim.require(step, "empty-trials", holdout.binomial_tail(0, 0, p) == 1
                    and holdout.binomial_tail(0, 1, p) == 0, f"n=0 p={p}")
        sim.require(step, "zero-threshold", tails[0] == 1, detail)
        sim.require(step, "impossible-threshold", tails[n + 1] == 0, detail)
        sim.require(step, "all-successes", tails[n] == p**n, detail)
        if p in (0, 1):
            sim.require(step, "chance-endpoint", all(tail == p for tail in tails[1:-1]), detail)
        sim.require(step, "monotone-k", all(tails[k] >= tails[k + 1] for k in range(n + 1)), detail)
    for i in range(len(probs) - 1):
        sim.require(step, "monotone-p", all(low <= high for low, high in zip(rows[i], rows[i + 1], strict=True)),
                    f"n={n} p={probs[i]}..{probs[i + 1]}")


def check(sim: Measured) -> None:
    rng = Random(sim.seed ^ 0x401D)
    cohorts = rng.randint(1, 3)
    options = holdout.Options(policies=("cue", "gu*"), cohorts=cohorts,
                              suffix=rng.choice(("h", "k", "q")), chance=_CHANCE,
                              schedule=rng.choice(("round", f"seed:{rng.getrandbits(32)}")),
                              max_tries=32 * cohorts, first=rng.randint(1, 20))
    with sim.measure("holdout"):
        _cued(sim, rng, options)
        _plain(sim, rng, options)
        _invalid(sim, rng, options)
        _tails(sim, rng)
        _boundaries(sim, rng, options)
        _policy_replay(sim, rng, options)
        _command_contract(sim, rng, options)

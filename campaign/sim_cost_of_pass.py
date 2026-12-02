from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields
from fractions import Fraction
from random import Random
from typing import Any
from unittest.mock import patch

from campaign import cost_of_pass
from campaign.sim_spend import Checks

MUTATIONS = {mutation: f"cost-of-pass-{invariant}" for mutation, invariant in (
    ("cost-sign-flip", "assert-cost-of-pass-non-negative"), ("none-cost-to-zero", "missing-cost-fail-closed"),
    ("drop-human-grounding", "frontier-exact"), ("inverted-tie-break", "frontier-exact"),
    ("max-frontier", "frontier-union-monotone"), ("wrong-gain-direction", "assert-gain-non-negative"),
    ("non-cumulative-waves", "assert-wave-frontier-monotone"), ("accept-bool", "rejects-malformed"),
    ("accept-nan", "rejects-malformed"), ("verdict-ignores-incomplete", "verdict-exact"),
    ("inverted-compare", "class-exact"), ("leave-class-out-keeps-all", "counterfactual-exact"),
    ("mean-total-skips-unsolved", "class-exact"), ("unbounded-gain-zero", "wave-exact"))}
_HOSTILE_MUTATIONS = frozenset({"accept-bool", "accept-nan"})
_KILL_SEEDS = tuple(range(1, 13))
_MICRO, _MAX_MICRO, _MAX_HUMAN_MICRO = 1_000_000, 3_000_000, 4_000_000
_MAX_SIM_TASKS, _MAX_SIM_ARMS, _MAX_SIM_WAVES, _MAX_SIM_TRIALS = 5, 6, 3, 6
_ORDER_CASES, _SHUFFLES, _MIN_HOSTILE, _MIN_MUTATIONS, _MISSING_STYLES = 4, 4, 40, 12, 3
_FAIL_CLOSED_RATE = 0.35
_SOLO, _CUSTOM, _DOMINATED_ARM = "solo", "custom-mix", "arm-99"
_CLASSES = (_SOLO, "solo-x3", "indep-3", "silent", "team")
_SCALES, _TIE_SCALES, _TOLERANCES = (2.0, 4.0, 0.5), (1, 2, 4), (1e-9, 1e-9, 0.0, 0.05)
_SCHEMA = "campaign.cost_of_pass/1"
_REQUIRED = ("task_id", "arm_id", "arm_class", "trials", "passes")
_FLIP = {"win": "loss", "loss": "win", "tie": "tie"}
_MONEY = frozenset({
    "cost_usd", "mean_cost_usd", "cost_of_pass_usd", "lm_cost_of_pass_usd", "human_cost_usd",
    "grounded_cost_of_pass_usd", "human_savings_usd", "frontier_usd", "gain_usd", "mean_frontier_usd",
    "mean_gain_usd", "penalty_usd", "mean_counterfactual_penalty_usd", "mean_cost_of_pass_usd",
    "mean_grounded_cost_of_pass_usd", "mean_gain_over_solo_usd", "mean_lm_cost_of_pass_usd"})
_SCALED_SECTIONS = ("cells", "frontier", "waves", "counterfactuals", "classes")
_FRONTIER_KEYS = ("lm_cost_of_pass_usd", "winner_arm_id", "winner_class", "grounded_cost_of_pass_usd",
                  "beats_human", "human_savings_usd")
_HEADER, _VERDICT = "cost-of-pass-report-header", "cost-of-pass-verdict-exact"
_SECTIONS = (
    ("schema", _HEADER), ("solo_class", _HEADER), ("tolerance", _HEADER), ("verdict", _VERDICT),
    ("reasons", _VERDICT), ("gain_classes", _VERDICT), ("incomplete_cost_coverage", _VERDICT),
    ("counts", "cost-of-pass-counts-exact"), ("cells", "cost-of-pass-cell-exact"),
    ("frontier", "cost-of-pass-frontier-exact"), ("summary", "cost-of-pass-summary-exact"),
    ("waves", "cost-of-pass-wave-exact"), ("counterfactuals", "cost-of-pass-counterfactual-exact"),
    ("classes", "cost-of-pass-class-exact"))
_HOSTILE_ERRORS = (AssertionError, ArithmeticError, AttributeError, LookupError, TypeError, ValueError)
_BASE: tuple[dict[Any, Any], dict[Any, Any]] = (
    {"task_id": "task-a", "arm_id": "arm-10", "arm_class": _SOLO, "wave": 0, "trials": 3, "passes": 1,
     "cost_usd": 0.25, "cost_complete": True},
    {"task_id": "task-a", "arm_id": "arm-11", "arm_class": "team", "wave": 1, "trials": 3, "passes": 2,
     "cost_usd": 0.75, "cost_complete": True})
_BAD_FIELDS: tuple[tuple[str, tuple[Any, ...]], ...] = (
    ("trials", (True, 0, -1, 1.5, "3", None, cost_of_pass.MAX_TRIALS + 1)),
    ("passes", (True, -1, 4, 1.0, "1", None)), ("wave", (True, -1, 0.0, "0", cost_of_pass.MAX_WAVE + 1)),
    ("cost_usd", (True, math.nan, math.inf, -math.inf, -0.5, "0.5", cost_of_pass.MAX_COST_USD * 2)),
    ("task_id", ("", " task-a", "task-a ", 7, None, "t" * (cost_of_pass.MAX_ID_CHARS + 1))),
    ("cost_complete", (1, None, "yes")), ("arm_id", ("", " arm-10", 3)), ("arm_class", ("", "solo ", False)))
_BAD_HUMAN: tuple[Any, ...] = (
    {"task-zz": 1.0}, {"task-a": None}, {"task-a": math.nan}, {"task-a": -1.0}, {"task-a": True},
    {"task-a": math.inf}, {"task-a": "1"}, [("task-a", 1.0)], {1: 1.0}, {"task-a": cost_of_pass.MAX_COST_USD * 2})
_BAD_OPTIONS: tuple[tuple[str, Any], ...] = (
    *(("tolerance", value) for value in (-0.1, 1.0, math.nan, math.inf, True, "0", None)),
    *(("solo_class", value) for value in ("", " solo", 5, None)))
_BAD_SELECTIONS: tuple[tuple[str, Any], ...] = (
    ("waves", []), ("waves", [[]]), ("waves", [["arm-99"]]), ("waves", [["arm-10"], ["arm-10"]]),
    ("waves", "arm-10"), ("waves", [["arm-10"], "arm-11"]), ("waves", [[1]]), ("waves", [{"arm-10"}]),
    ("waves", [None]), ("arm_ids", ["arm-99"]), ("arm_ids", [7]), ("arm_ids", [None]))
Row = dict[str, Any]

@dataclass(frozen=True)
class _Case:
    records: list[Row]
    human: dict[str, float]
    solo: str
    tolerance: float

@dataclass(frozen=True)
class _Ref:
    cells: list[Row]
    tasks: list[str]
    arms: list[str]
    by_task: dict[str, list[Row]]
    arm_class: dict[str, str]
    arm_wave: dict[str, int]
    human: dict[str, float]
    records: int

class _Collector:
    def __init__(self) -> None:
        self.step = "cost-of-pass"
        self.fired: set[str] = set()

    def check(self, ok: bool, invariant: str, detail: str) -> None:
        assert invariant.startswith("cost-of-pass-") and isinstance(detail, str)
        if not ok:
            self.fired.add(invariant)

def _div(numerator: float, denominator: float) -> float:
    assert denominator != 0
    return float(Fraction(numerator) / Fraction(denominator))

def _sub(left: float, right: float) -> float:
    return float(Fraction(left) - Fraction(right))

def _mean_finite(values: Sequence[float | None]) -> float | None:
    finite = [Fraction(value) for value in values if value is not None]
    return _div(float(sum(finite, Fraction(0))), len(finite)) if finite else None

def _mean_total(values: Sequence[float | None]) -> float | None:
    return None if not values or any(value is None for value in values) else _mean_finite(values)

def _known_min(left: float | None, right: float | None) -> float | None:
    return min(left, right) if left is not None and right is not None else right if left is None else left

def _gain(previous: float | None, new: float | None) -> float | None:
    if previous is None:
        return 0.0 if new is None else None
    assert new is not None and new <= previous
    return _sub(previous, new)

def _compare(candidate: float | None, baseline: float | None, tolerance: float) -> str:
    if candidate is None or baseline is None:
        return "tie" if candidate is None and baseline is None else "loss" if candidate is None else "win"
    if abs(_sub(candidate, baseline)) <= float(Fraction(tolerance) * Fraction(max(candidate, baseline))):
        return "tie"
    return "win" if candidate < baseline else "loss"

def _ref_load(records: Sequence[Row], human: dict[str, float]) -> _Ref:
    assert 1 <= len(records) <= _MAX_SIM_TASKS * (_MAX_SIM_ARMS + 1)
    by_task: dict[str, list[Row]] = {}
    for record in sorted(records, key=lambda record: (record["task_id"], record["arm_id"])):
        cost, complete, trials, passes = (record.get("cost_usd"), record.get("cost_complete", True),
                                          record["trials"], record["passes"])
        priced = cost is not None and complete
        by_task.setdefault(record["task_id"], []).append({
            "task_id": record["task_id"], "arm_id": record["arm_id"], "arm_class": record["arm_class"],
            "wave": record.get("wave", 0), "trials": trials, "passes": passes,
            "cost_usd": None if cost is None else float(cost), "cost_complete": complete,
            "pass_rate": _div(passes, trials), "mean_cost_usd": _div(cost, trials) if priced else None,
            "cost_of_pass_usd": _div(cost, passes) if priced and passes > 0 else None,
            "infeasible": passes == 0, "unpriced": not priced})
    cells = [cell for task in sorted(by_task) for cell in by_task[task]]
    return _Ref(cells, sorted(by_task), sorted({cell["arm_id"] for cell in cells}), by_task,
                {cell["arm_id"]: cell["arm_class"] for cell in cells}, {cell["arm_id"]: cell["wave"] for cell in cells},
                {task: float(cost) for task, cost in human.items()}, len(records))

def _ref_best(ref: _Ref, task: str, arms: frozenset[str]) -> Row | None:
    best: Row | None = None
    for cell in ref.by_task[task]:
        value = cell["cost_of_pass_usd"]
        if cell["arm_id"] in arms and value is not None and (
                best is None or (value, cell["arm_id"]) < (best["cost_of_pass_usd"], best["arm_id"])):
            best = cell
    return best

def _ref_values(ref: _Ref, arms: frozenset[str], grounded: bool) -> list[float | None]:
    bests = [_ref_best(ref, task, arms) for task in ref.tasks]
    values = [None if best is None else best["cost_of_pass_usd"] for best in bests]
    return [_known_min(value, ref.human.get(task)) for task, value in zip(ref.tasks, values, strict=True)
            ] if grounded else values

def _ref_frontier(ref: _Ref, arms: frozenset[str]) -> list[Row]:
    rows = []
    for task in ref.tasks:
        best, human = _ref_best(ref, task, arms), ref.human.get(task)
        lm = None if best is None else best["cost_of_pass_usd"]
        chosen = [cell for cell in ref.by_task[task] if cell["arm_id"] in arms]
        rows.append({
            "task_id": task, "lm_cost_of_pass_usd": lm, "winner_arm_id": None if best is None else best["arm_id"],
            "winner_class": None if best is None else best["arm_class"], "human_cost_usd": human,
            "grounded_cost_of_pass_usd": _known_min(lm, human),
            "beats_human": lm is not None and human is not None and lm < human,
            "human_savings_usd": max(0.0, _sub(human, lm)) if lm is not None and human is not None else 0.0,
            "unpriced_cells": sum(cell["unpriced"] for cell in chosen),
            "infeasible_cells": sum(cell["infeasible"] for cell in chosen)})
    return rows

def _ref_waves(ref: _Ref, groups: Sequence[tuple[int, Sequence[str]]]) -> list[Row]:
    previous: list[float | None] = [ref.human.get(task) for task in ref.tasks]
    seen: set[str] = set()
    steps = []
    for label, group in groups:
        seen.update(group)
        frontier = _ref_values(ref, frozenset(seen), True)
        gains = [_gain(before, after) for before, after in zip(previous, frontier, strict=True)]
        steps.append({"wave": label, "arm_ids": sorted(group), "frontier_usd": frontier, "gain_usd": gains,
                      "mean_frontier_usd": _mean_total(frontier), "mean_gain_usd": _mean_finite(gains),
                      "newly_solved_tasks": sum(gain is None for gain in gains)})
        previous = frontier
    return steps

def _ref_class_rows(ref: _Ref, frontier: list[Row], solo: str, tolerance: float) -> tuple[list[Row], list[Row]]:
    full, humans = [row["grounded_cost_of_pass_usd"] for row in frontier], [ref.human.get(task) for task in ref.tasks]
    solved_full = sum(row["lm_cost_of_pass_usd"] is not None for row in frontier)
    solo_arms = frozenset(arm for arm in ref.arms if ref.arm_class[arm] == solo)
    baseline, baseline_grounded = _ref_values(ref, solo_arms, False), _ref_values(ref, solo_arms, True)
    solo_mean = _mean_total(baseline_grounded)
    counterfactuals, classes = [], []
    for arm_class in sorted(set(ref.arm_class.values())):
        members = frozenset(arm for arm in ref.arms if ref.arm_class[arm] == arm_class)
        without = _ref_values(ref, frozenset(ref.arms) - members, True)
        penalty = [_gain(before, after) for before, after in zip(without, full, strict=True)]
        wins = sum(row["winner_class"] == arm_class for row in frontier)
        total_penalty, total_full = _mean_total(penalty), _mean_total(full)
        counterfactuals.append({
            "arm_class": arm_class, "arm_ids": sorted(members), "frontier_wins": wins,
            "frontier_win_share": _div(wins, solved_full) if solved_full else 0.0, "penalty_usd": penalty,
            "mean_counterfactual_penalty_usd": _mean_finite(penalty),
            "essential_tasks": sum(value is None for value in penalty),
            "relative_gain": (_div(total_penalty, total_full) if total_penalty is not None
                              and total_full is not None and total_full > 0 else None)})
        values = _ref_values(ref, members, False)
        outcomes = [_compare(value, base, tolerance) for value, base in zip(values, baseline, strict=True)]
        union = _ref_values(ref, members | solo_arms, True)
        gains = [_gain(base, best) for base, best in zip(baseline_grounded, union, strict=True)]
        solved, mean = sum(value is not None for value in values), _mean_total(_ref_values(ref, members, True))
        reduces = (mean is not None and solo_mean is not None and solved >= 1
                   and _sub(solo_mean, mean) > float(Fraction(tolerance) * Fraction(solo_mean)))
        wins, losses = outcomes.count("win"), outcomes.count("loss")
        classes.append({
            "arm_class": arm_class, "arm_ids": sorted(members),
            "relation": ("BASELINE" if arm_class == solo else "GAIN" if reduces or (wins > 0 and losses == 0)
                         else "PARITY" if losses == 0 else "NO_GAIN"),
            "solved_tasks": solved, "wins_vs_solo": wins, "losses_vs_solo": losses,
            "ties_vs_solo": outcomes.count("tie"), "mean_cost_of_pass_usd": _mean_finite(values),
            "mean_grounded_cost_of_pass_usd": mean,
            "beats_human_tasks": sum(value is not None and human is not None and value < human
                                     for value, human in zip(values, humans, strict=True)),
            "mean_gain_over_solo_usd": _mean_finite(gains), "newly_solved_tasks": sum(gain is None for gain in gains)})
    return counterfactuals, classes

def _ref_report(ref: _Ref, solo: str, tolerance: float) -> Row:
    frontier = _ref_frontier(ref, frozenset(ref.arms))
    counterfactuals, classes = _ref_class_rows(ref, frontier, solo, tolerance)
    unpriced = sum(cell["unpriced"] for cell in ref.cells)
    missing, kinds = len(ref.tasks) * len(ref.arms) - len(ref.cells), set(ref.arm_class.values())
    reasons = sorted(name for name, active in (
        ("unpriced-cells", unpriced > 0), ("missing-cells", missing > 0),
        ("no-solo-class", solo not in kinds), ("no-candidate-class", not kinds - {solo})) if active)
    relations = [row["relation"] for row in classes if row["arm_class"] != solo]
    lm = [row["lm_cost_of_pass_usd"] for row in frontier]
    waves = sorted(set(ref.arm_wave.values()))
    return {
        "schema": _SCHEMA, "reasons": reasons,
        "verdict": ("INCOMPLETE_EVIDENCE" if reasons else "FRONTIER_GAIN" if "GAIN" in relations
                    else "PARITY" if "PARITY" in relations else "NO_ECONOMIC_GAIN"),
        "gain_classes": [row["arm_class"] for row in classes if row["relation"] == "GAIN"],
        "solo_class": solo, "tolerance": tolerance, "incomplete_cost_coverage": unpriced > 0,
        "counts": {"tasks": len(ref.tasks), "arms": len(ref.arms), "records": ref.records, "unpriced_cells": unpriced,
                   "infeasible_cells": sum(cell["infeasible"] for cell in ref.cells), "missing_cells": missing},
        "summary": {
            "solved_tasks": sum(value is not None for value in lm), "mean_lm_cost_of_pass_usd": _mean_finite(lm),
            "mean_grounded_cost_of_pass_usd": _mean_total([row["grounded_cost_of_pass_usd"] for row in frontier]),
            "human_savings_usd": float(sum((Fraction(row["human_savings_usd"]) for row in frontier), Fraction(0))),
            "beats_human_tasks": sum(row["beats_human"] for row in frontier)},
        "cells": ref.cells, "frontier": frontier, "counterfactuals": counterfactuals, "classes": classes,
        "waves": _ref_waves(ref, [(wave, [arm for arm in ref.arms if ref.arm_wave[arm] == wave]) for wave in waves])}

def _cell_numbers(rng: Random, priors: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    if priors and rng.random() < 0.3:
        (trials, passes, micro), scale = rng.choice(priors), rng.choice(_TIE_SCALES)
        return trials * scale + rng.randint(0, 2), passes * scale, micro * scale
    trials = rng.randint(1, _MAX_SIM_TRIALS)
    passes = 0 if rng.random() < 0.2 else rng.randint(1, trials)
    return trials, passes, 0 if rng.random() < 0.04 else rng.randrange(1, _MAX_MICRO)

def _portfolio(rng: Random) -> _Case:
    tasks = [f"task-{index:02d}" for index in rng.sample(range(10, 99), rng.randint(2, _MAX_SIM_TASKS))]
    arms = [f"arm-{index:02d}" for index in rng.sample(range(10, 99), rng.randint(3, _MAX_SIM_ARMS))]
    pool, mode = (*_CLASSES, _CUSTOM) if rng.random() < 0.3 else _CLASSES, rng.random()
    classes = {arm: _SOLO if mode < 0.06 or (mode >= 0.14 and arm == arms[0]) else rng.choice(pool) for arm in arms}
    if 0.06 <= mode < 0.14:
        classes = {arm: "team" if kind == _SOLO else kind for arm, kind in classes.items()}
    used = rng.sample(range(5), rng.randint(1, _MAX_SIM_WAVES))
    waves = {arm: rng.choice(used) for arm in arms}
    holes, hard = rng.random() < 0.15, rng.choice(tasks) if rng.random() < 0.3 else ""
    records: list[Row] = []
    for task in tasks:
        priors: list[tuple[int, int, int]] = []
        for arm in arms:
            if holes and arm != arms[0] and rng.random() < 0.25:
                continue
            trials, passes, micro = _cell_numbers(rng, priors)
            priors.append((trials, 0 if task == hard else passes, micro))
            record: Row = {"task_id": task, "arm_id": arm, "arm_class": classes[arm], "trials": trials,
                           "passes": priors[-1][1], "cost_usd": micro / _MICRO}
            record.update({"wave": waves[arm]} if waves[arm] or rng.random() < 0.5 else {})
            record.update({"cost_complete": True} if rng.random() < 0.5 else {})
            records.append(record)
    rate = rng.choice((0.0, 0.5, 1.0))
    human = {task: rng.randrange(1, _MAX_HUMAN_MICRO) / _MICRO for task in tasks if rng.random() < rate}
    return _Case(records, human, "solo-x3" if rng.random() < 0.08 else _SOLO, rng.choice(_TOLERANCES))

def _guarded[T](run: Checks, call: Callable[[], T]) -> T | None:
    try:
        return call()
    except AssertionError as error:
        run.check(False, f"cost-of-pass-assert-{error}", "internal assertion")
    except cost_of_pass.CostOfPassInputError as error:
        run.check(False, "cost-of-pass-accepts-valid", str(error))
    return None

def _same(run: Checks, invariant: str, got: object, want: object) -> bool:
    ok, detail = got == want, ""
    if not ok and isinstance(got, list) and isinstance(want, list):
        detail = next((f"[{index}] got {left!r:.600} want {right!r:.600}"
                       for index, (left, right) in enumerate(zip(got, want, strict=False)) if left != right), "")
    run.check(ok, invariant, detail or ("" if ok else f"got {got!r:.600} want {want!r:.600}"))
    return ok

def _plain(item: Any) -> Row:
    values = {field.name: getattr(item, field.name) for field in fields(item)}
    return {name: list(value) if isinstance(value, tuple) else value for name, value in values.items()}

def _evaluate(run: Checks, case: _Case, records: Sequence[Row], human: dict[str, float]) -> Row | None:
    return _guarded(run, lambda: cost_of_pass.evaluate_pace_economics(
        records, human, solo_class=case.solo, tolerance=case.tolerance))

def _check_report(run: Checks, report: Row, expected: Row) -> bool:
    if not _same(run, "cost-of-pass-report-keys", sorted(report), sorted([*expected, "report_sha256"])):
        return False
    for section, invariant in _SECTIONS:
        _same(run, invariant, report[section], expected[section])
    body = {key: value for key, value in report.items() if key != "report_sha256"}
    texts = [json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
             for value in (body, report)]
    _same(run, "cost-of-pass-report-sha256", report["report_sha256"], hashlib.sha256(texts[0].encode()).hexdigest())
    _same(run, "cost-of-pass-report-json", cost_of_pass.report_json(report), texts[1])
    return True

def _check_wave_shape(run: Checks, steps: list[Row], previous: list[float | None]) -> None:
    for step in steps:
        gains, frontier = step["gain_usd"], step["frontier_usd"]
        run.check(all(gain is None or gain >= 0.0 for gain in gains), "cost-of-pass-wave-gain-non-negative",
                  f"wave {step['wave']}: {gains}")
        run.check(all(_known_min(after, before) == after for before, after in zip(previous, frontier, strict=True)),
                  "cost-of-pass-wave-cumulative-monotone", f"wave {step['wave']}: {previous} then {frontier}")
        previous = frontier

def _frontier_keys(rows: list[Row]) -> list[list[Any]]:
    return [[row[key] for key in _FRONTIER_KEYS] for row in rows]

def _check_scaling(run: Checks, rng: Random, case: _Case, report: Row) -> None:
    factor = rng.choice(_SCALES)
    def scaled_row(row: Row) -> Row:
        lists = {key: value for key, value in row.items() if key in _MONEY and isinstance(value, list)}
        return {**row, **{key: None if value is None else value * factor for key, value in row.items()
                          if key in _MONEY and key not in lists},
                **{key: [None if item is None else item * factor for item in value] for key, value in lists.items()}}
    records = [dict(record, cost_usd=record["cost_usd"] * factor) for record in case.records]
    scaled = _evaluate(run, case, records, {task: cost * factor for task, cost in case.human.items()})
    if scaled is None:
        return
    want = {key: value for key, value in report.items() if key != "report_sha256"}
    want.update({section: [scaled_row(row) for row in report[section]] for section in _SCALED_SECTIONS})
    want["summary"] = scaled_row(report["summary"])
    for key in sorted(want):
        _same(run, "cost-of-pass-cost-scaling", scaled.get(key), want[key])

def _check_dominated(run: Checks, rng: Random, case: _Case, ref: _Ref, report: Row) -> None:
    others = sorted({kind for kind in ref.arm_class.values() if kind != case.solo}) or ["team"]
    arm_class, wave = rng.choice(others), max(ref.arm_wave.values())
    extra: list[Row] = []
    for task in ref.tasks:
        best = _ref_best(ref, task, frozenset(ref.arms))
        passes = 0 if best is None else rng.randint(1, best["passes"])
        cost = rng.randrange(_MAX_MICRO) / _MICRO if best is None else best["cost_usd"] + rng.randrange(1, 999) / _MICRO
        extra.append({"task_id": task, "arm_id": _DOMINATED_ARM, "arm_class": arm_class, "wave": wave,
                      "trials": max(passes, rng.randint(1, _MAX_SIM_TRIALS)), "passes": passes, "cost_usd": cost})
    widened = _evaluate(run, case, [*case.records, *extra], case.human)
    if widened is not None:
        _same(run, "cost-of-pass-dominated-arm-invariance", _frontier_keys(widened["frontier"]),
              _frontier_keys(report["frontier"]))

def _check_fail_closed(run: Checks, case: _Case, ref: _Ref, index: int, style: int) -> None:
    record = {key: value for key, value in case.records[index].items() if style or key != "cost_usd"}
    record.update({"cost_usd": None} if style == 1 else {"cost_complete": False} if style == 2 else {})
    records = [*case.records[:index], record, *case.records[index + 1:]]
    expected = _ref_report(_ref_load(records, case.human), case.solo, case.tolerance)
    report = _evaluate(run, case, records, case.human)
    if report is None or not _check_report(run, report, expected):
        return
    task, arm = record["task_id"], record["arm_id"]
    cell = next(cell for cell in report["cells"] if (cell["task_id"], cell["arm_id"]) == (task, arm))
    position = ref.tasks.index(task)
    want = _frontier_keys([_ref_frontier(ref, frozenset(ref.arms) - {arm})[position]])
    got = _frontier_keys([report["frontier"][position]])
    ok = (report["incomplete_cost_coverage"] is True and report["verdict"] == "INCOMPLETE_EVIDENCE"
          and report["counts"]["unpriced_cells"] == expected["counts"]["unpriced_cells"]
          and cell["cost_of_pass_usd"] is None and cell["mean_cost_usd"] is None and got == want)
    run.check(ok, "cost-of-pass-missing-cost-fail-closed",
              f"{task}/{arm} style {style}: cell {cell}, frontier {got} want {want}, verdict {report['verdict']}")

def _frontier_api(run: Checks, portfolio: Any, arms: frozenset[str] | None) -> list[Row] | None:
    rows = _guarded(run, lambda: cost_of_pass.compute_frontier(
        portfolio, arm_ids=None if arms is None else sorted(arms)))
    return None if rows is None else [_plain(row) for row in rows]

def _check_union(run: Checks, rng: Random, portfolio: Any, ref: _Ref) -> list[Row] | None:
    first = frozenset(arm for arm in ref.arms if rng.random() < 0.5)
    fronts = [_frontier_api(run, portfolio, arms) for arms in (first, frozenset(ref.arms) - first, None)]
    for arms, rows in zip((first, frozenset(ref.arms) - first, frozenset(ref.arms)), fronts, strict=True):
        if rows is not None:
            _same(run, "cost-of-pass-frontier-exact", rows, _ref_frontier(ref, arms))
    left, right, union = fronts
    if left is not None and right is not None and union is not None:
        _same(run, "cost-of-pass-frontier-union-monotone", [row["lm_cost_of_pass_usd"] for row in union],
              [_known_min(one["lm_cost_of_pass_usd"], two["lm_cost_of_pass_usd"])
               for one, two in zip(left, right, strict=True)])
    return union

def _check_explicit_waves(run: Checks, rng: Random, portfolio: Any, ref: _Ref) -> None:
    chosen = [arm for arm in ref.arms if rng.random() < 0.8] or ref.arms[:1]
    rng.shuffle(chosen)
    cuts = sorted(rng.sample(range(1, len(chosen)), min(len(chosen) - 1, rng.randint(0, 2))))
    groups = [chosen[start:end] for start, end in zip([0, *cuts], [*cuts, len(chosen)], strict=True)]
    waves = [tuple(group) if index % 2 else list(group) for index, group in enumerate(groups)]
    steps = _guarded(run, lambda: cost_of_pass.compute_wave_gains(portfolio, waves=waves))
    if steps is not None:
        rows = [_plain(step) for step in steps]
        _same(run, "cost-of-pass-wave-exact", rows, _ref_waves(ref, list(enumerate(groups))))
        _check_wave_shape(run, rows, [ref.human.get(task) for task in ref.tasks])

def _check_api(run: Checks, rng: Random, case: _Case, ref: _Ref, expected: Row) -> None:
    portfolio = _guarded(run, lambda: cost_of_pass.load_portfolio(case.records, case.human))
    if portfolio is None:
        return
    _same(run, "cost-of-pass-portfolio-exact", [list(portfolio.task_ids), list(portfolio.arm_ids),
          portfolio.missing_cells], [ref.tasks, ref.arms, expected["counts"]["missing_cells"]])
    full = _check_union(run, rng, portfolio, ref)
    _check_explicit_waves(run, rng, portfolio, ref)
    rows = _guarded(run, lambda: cost_of_pass.compute_counterfactuals(portfolio))
    if full is None or rows is None:
        return
    plain = [_plain(row) for row in rows]
    _same(run, "cost-of-pass-counterfactual-exact", plain, expected["counterfactuals"])
    grounded = [row["grounded_cost_of_pass_usd"] for row in full]
    for row in plain:
        without = _frontier_api(run, portfolio, frozenset(ref.arms) - frozenset(row["arm_ids"]))
        values = None if without is None else [other["grounded_cost_of_pass_usd"] for other in without]
        ok = values is None or (all(_known_min(have, lose) == have for have, lose in zip(grounded, values, strict=True))
                                and all(value is None or value >= 0.0 for value in row["penalty_usd"]))
        run.check(ok, "cost-of-pass-counterfactual-dominance",
                  f"{row['arm_class']}: full {grounded} without {values} penalty {row['penalty_usd']}")

def _part_portfolio(run: Checks, rng: Random) -> None:
    case = _portfolio(rng)
    ref = _ref_load(case.records, case.human)
    expected = _ref_report(ref, case.solo, case.tolerance)
    report = _evaluate(run, case, case.records, case.human)
    if report is not None and _check_report(run, report, expected):
        _check_wave_shape(run, report["waves"], [ref.human.get(task) for task in ref.tasks])
        _check_scaling(run, rng, case, report)
        _check_dominated(run, rng, case, ref, report)
    _check_api(run, rng, case, ref, expected)
    if rng.random() < _FAIL_CLOSED_RATE:
        _check_fail_closed(run, case, ref, rng.randrange(len(case.records)), rng.randrange(_MISSING_STYLES))

def _bad_records() -> Iterator[tuple[str, Any]]:
    first, second = _BASE
    for name, values in _BAD_FIELDS:
        yield from ((f"{name}={value!r}", [dict(first, **{name: value}), second]) for value in values)
    for key in _REQUIRED:
        yield f"missing {key}", [{name: value for name, value in first.items() if name != key}, second]
    yield from (
        ("unknown key", [dict(first, extra=1), second]), ("int key", [{**first, 1: 2}, second]),
        ("duplicate cell", [first, second, dict(first)]),
        ("conflicting class", [first, second, dict(first, task_id="task-b", arm_class="team")]),
        ("conflicting wave", [first, second, dict(first, task_id="task-b", wave=3)]),
        ("empty list", []), ("empty tuple", ()), ("str records", "records"), ("dict records", {"r": first}),
        ("none records", None), ("int records", 7), ("generator records", (record for record in _BASE)),
        ("int record", [5, second]), ("none record", [None]), ("list record", [list(first)]),
        ("too many records", [dict(first, task_id=f"t{index % 200}", arm_id=f"a{index // 200}")
                              for index in range(cost_of_pass.MAX_RECORDS + 1)]),
        ("too many tasks", [dict(first, task_id=f"t{index}") for index in range(cost_of_pass.MAX_TASKS + 1)]),
        ("too many arms", [dict(first, arm_id=f"a{index}") for index in range(cost_of_pass.MAX_ARMS + 1)]))

def _hostile_calls() -> Iterator[tuple[str, Callable[[], object]]]:
    base, evaluate = list(_BASE), cost_of_pass.evaluate_pace_economics
    for label, records in _bad_records():
        yield label, lambda records=records: evaluate(records)
    for human in _BAD_HUMAN:
        yield f"human_costs={human!r}", lambda human=human: evaluate(base, human)
    for name, value in _BAD_OPTIONS:
        yield f"{name}={value!r}", lambda name=name, value=value: evaluate(base, **{name: value})
    portfolio = cost_of_pass.load_portfolio(base)
    for name, value in _BAD_SELECTIONS:
        yield f"{name}={value!r}", lambda name=name, value=value: (
            cost_of_pass.compute_wave_gains(portfolio, waves=value) if name == "waves"
            else cost_of_pass.compute_frontier(portfolio, arm_ids=value))

def _part_hostile(run: Checks, rng: Random) -> None:
    calls = list(_hostile_calls())
    for label, call in calls:
        try:
            call()
        except cost_of_pass.CostOfPassInputError:
            run.check(True, "cost-of-pass-rejects-malformed", label)
        except _HOSTILE_ERRORS as error:
            run.check(False, "cost-of-pass-rejects-malformed", f"{label}: {type(error).__name__}")
        else:
            run.check(False, "cost-of-pass-rejects-malformed", f"{label}: accepted")
    run.check(len(calls) >= _MIN_HOSTILE, "cost-of-pass-hostile-count", f"{len(calls)} hostile inputs")
    case = _portfolio(rng)
    ref = _ref_load(case.records, case.human)
    for style in range(_MISSING_STYLES):
        _check_fail_closed(run, case, ref, rng.randrange(len(case.records)), style)

def _part_order(run: Checks, rng: Random) -> None:
    for _ in range(_ORDER_CASES):
        case = _portfolio(rng)
        first = _evaluate(run, case, case.records, case.human)
        for _ in range(_SHUFFLES if first is not None else 0):
            records = [dict(reversed(record.items())) if rng.random() < 0.5 else dict(record)
                       for record in rng.sample(case.records, len(case.records))]
            items = rng.sample(list(case.human.items()), len(case.human))
            again = _evaluate(run, case, tuple(records) if rng.random() < 0.5 else records, dict(items))
            run.check(first is not None and again is not None and again["report_sha256"] == first["report_sha256"]
                      and cost_of_pass.report_json(again) == cost_of_pass.report_json(first),
                      "cost-of-pass-order-invariant", f"{len(records)} records, {len(items)} human costs")

@contextmanager
def _inject(mutation: str) -> Iterator[None]:
    compare, verdict, mean_finite = cost_of_pass._compare, cost_of_pass._verdict, cost_of_pass._mean_finite
    patches: dict[str, dict[str, Any]] = {
        "cost-sign-flip": {"_cost_of_pass": lambda cost, passes: -cost / passes if passes else None},
        "none-cost-to-zero": {"_priced_cost": lambda cost, complete: cost if cost is not None and complete else 0.0},
        "drop-human-grounding": {"_ground": lambda lm, human: lm},
        "inverted-tie-break": {"_frontier_rank": lambda value, arm: (
            value, "".join(chr(0x10FFFF - ord(char)) for char in arm))},
        "max-frontier": {"_frontier_rank": lambda value, arm: (-value, arm)},
        "wrong-gain-direction": {"_gain": lambda previous, new: (
            (0.0 if new is None else None) if previous is None else None if new is None else new - previous)},
        "non-cumulative-waves": {"_cumulative": lambda groups, index: tuple(groups[index])},
        "accept-bool": {"_REAL_TYPES": (int, float, bool), "_COUNT_TYPES": (int, bool)},
        "accept-nan": {"_finite": lambda value: True},
        "verdict-ignores-incomplete": {"_verdict": lambda reasons, relations: verdict((), relations)},
        "inverted-compare": {"_compare": lambda candidate, baseline, tol: _FLIP[compare(candidate, baseline, tol)]},
        "leave-class-out-keeps-all": {"_without_class": lambda portfolio, arm_class: tuple(portfolio.arm_ids)},
        "mean-total-skips-unsolved": {"_mean_total": lambda values: mean_finite(values)},
        "unbounded-gain-zero": {"_gain": lambda previous, new: (
            0.0 if previous is None else None if new is None else previous - new)}}
    with patch.multiple(cost_of_pass, **patches[mutation]):
        yield

_PARTS: dict[str, Callable[[Checks, Random], None]] = {
    "portfolio": _part_portfolio, "hostile": _part_hostile, "order": _part_order}

def _scenario(run: Checks, seed: int, parts: Sequence[str]) -> None:
    for name in parts:
        run.step = f"cost-of-pass/{name}"
        _PARTS[name](run, Random(f"cost-of-pass:{seed}:{name}"))

def caught(seed: int, mutation: str) -> bool:
    assert seed >= 0 and mutation in MUTATIONS
    part, collector = "hostile" if mutation in _HOSTILE_MUTATIONS else "portfolio", _Collector()
    with _inject(mutation):
        for kill_seed in (seed, *_KILL_SEEDS):
            _scenario(collector, kill_seed, (part,))
            if MUTATIONS[mutation] in collector.fired:
                return True
    return False

def replay(run: Checks, seed: int) -> None:
    assert seed >= 0 and len(MUTATIONS) >= _MIN_MUTATIONS and _HOSTILE_MUTATIONS.issubset(MUTATIONS)
    before = run.step
    _scenario(run, seed, tuple(_PARTS) if seed == 0 else ("portfolio",))
    if seed == 0:
        run.step = "cost-of-pass/seeded-bugs"
        for mutation in sorted(MUTATIONS):
            run.check(caught(seed, mutation), "cost-of-pass-seeded-bug-caught",
                      f"{mutation} escaped {MUTATIONS[mutation]}")
    run.step = before

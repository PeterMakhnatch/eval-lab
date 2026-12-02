from __future__ import annotations

import hashlib
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from seatcore.chain import canonical_json

MAX_TASKS = 256
MAX_ARMS = 32
MAX_RECORDS = 4096
MAX_TRIALS = 1_000_000
MAX_WAVE = 10_000
MAX_ID_CHARS = 128
MAX_COST_USD = 1e12
SOLO_CLASS = "solo"
DEFAULT_TOLERANCE = 1e-9
SCHEMA = "campaign.cost_of_pass/1"
VERDICTS = ("INCOMPLETE_EVIDENCE", "FRONTIER_GAIN", "PARITY", "NO_ECONOMIC_GAIN")
_MAX_JSON_NODES = 200_000
_REQUIRED_KEYS = ("task_id", "arm_id", "arm_class", "trials", "passes")
_RECORD_KEYS = frozenset((*_REQUIRED_KEYS, "wave", "cost_usd", "cost_complete"))
_REAL_TYPES: tuple[type, ...] = (int, float)
_COUNT_TYPES: tuple[type, ...] = (int,)


class CostOfPassInputError(ValueError):
    pass


@dataclass(frozen=True)
class Cell:
    task_id: str
    arm_id: str
    arm_class: str
    wave: int
    trials: int
    passes: int
    cost_usd: float | None
    cost_complete: bool
    pass_rate: float
    mean_cost_usd: float | None
    cost_of_pass_usd: float | None
    infeasible: bool
    unpriced: bool


@dataclass(frozen=True)
class Portfolio:
    cells: tuple[Cell, ...]
    task_ids: tuple[str, ...]
    arm_ids: tuple[str, ...]
    arm_class: Mapping[str, str]
    arm_wave: Mapping[str, int]
    human_costs: Mapping[str, float]
    unpriced_cells: int
    infeasible_cells: int
    missing_cells: int
    incomplete_cost_coverage: bool
    _task_cells: dict[str, list[Cell]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        index: dict[str, list[Cell]] = {task: [] for task in self.task_ids}
        for cell in self.cells:
            index[cell.task_id].append(cell)
        object.__setattr__(self, "_task_cells", index)


@dataclass(frozen=True)
class TaskFrontier:
    task_id: str
    lm_cost_of_pass_usd: float | None
    winner_arm_id: str | None
    winner_class: str | None
    human_cost_usd: float | None
    grounded_cost_of_pass_usd: float | None
    beats_human: bool
    human_savings_usd: float
    unpriced_cells: int
    infeasible_cells: int


@dataclass(frozen=True)
class WaveStep:
    wave: int
    arm_ids: tuple[str, ...]
    frontier_usd: tuple[float | None, ...]
    gain_usd: tuple[float | None, ...]
    mean_frontier_usd: float | None
    mean_gain_usd: float | None
    newly_solved_tasks: int


@dataclass(frozen=True)
class ClassCounterfactual:
    arm_class: str
    arm_ids: tuple[str, ...]
    frontier_wins: int
    frontier_win_share: float
    penalty_usd: tuple[float | None, ...]
    mean_counterfactual_penalty_usd: float | None
    essential_tasks: int
    relative_gain: float | None


def _finite(value: float) -> bool:
    return math.isfinite(value)


def _priced_cost(cost_usd: float | None, cost_complete: bool) -> float | None:
    return cost_usd if cost_complete else None


def _cost_of_pass(cost_usd: float, passes: int) -> float | None:
    return cost_usd / passes if passes else None


def _frontier_rank(cost_of_pass_usd: float, arm_id: str) -> tuple[float, str]:
    return cost_of_pass_usd, arm_id


def _ground(lm: float | None, human: float | None) -> float | None:
    if human is None:
        return lm
    return human if lm is None else min(lm, human)


def _human_savings(lm: float | None, human: float | None) -> float:
    return max(0.0, human - lm) if lm is not None and human is not None else 0.0


def _gain(previous: float | None, new: float | None) -> float | None:
    if previous is None:
        return 0.0 if new is None else None
    return None if new is None else previous - new


def _cumulative(groups: Sequence[tuple[str, ...]], index: int) -> tuple[str, ...]:
    return tuple(arm for group in groups[:index + 1] for arm in group)


def _without_class(portfolio: Portfolio, arm_class: str) -> tuple[str, ...]:
    return tuple(arm for arm in portfolio.arm_ids if portfolio.arm_class[arm] != arm_class)


def _compare(candidate: float | None, baseline: float | None, tolerance: float) -> str:
    if candidate is None:
        return "tie" if baseline is None else "loss"
    if baseline is None:
        return "win"
    if abs(candidate - baseline) <= tolerance * max(candidate, baseline):
        return "tie"
    return "win" if candidate < baseline else "loss"


def _relation(wins: int, losses: int, reduces_mean: bool) -> str:
    if reduces_mean or (wins > 0 and losses == 0):
        return "GAIN"
    return "PARITY" if losses == 0 else "NO_GAIN"


def _verdict(reasons: Sequence[str], relations: Sequence[str]) -> str:
    if reasons:
        return "INCOMPLETE_EVIDENCE"
    if "GAIN" in relations:
        return "FRONTIER_GAIN"
    return "PARITY" if "PARITY" in relations else "NO_ECONOMIC_GAIN"


def _mean_finite(values: Sequence[float | None]) -> float | None:
    finite = [v for v in values if v is not None]
    return math.fsum(finite) / len(finite) if finite else None


def _mean_total(values: Sequence[float | None]) -> float | None:
    if not values or None in values:
        return None
    return math.fsum(v for v in values if v is not None) / len(values)


def _label(name: str, value: object) -> str:
    if type(value) is not str or not value or value != value.strip() or len(value) > MAX_ID_CHARS:
        raise CostOfPassInputError(f"invalid {name}")
    return value


def _count(name: str, value: object, least: int, most: int) -> int:
    if type(value) not in _COUNT_TYPES or not isinstance(value, int) or not least <= value <= most:
        raise CostOfPassInputError(f"invalid {name}")
    return int(value)


def _real(name: str, value: object, upper: float) -> float:
    if type(value) not in _REAL_TYPES or not isinstance(value, (int, float)):
        raise CostOfPassInputError(f"invalid {name}")
    if value < 0 or value > upper or not _finite(value):
        raise CostOfPassInputError(f"invalid {name}")
    return float(value)


def _load_cell(record: object) -> Cell:
    if not isinstance(record, Mapping):
        raise CostOfPassInputError("invalid record")
    if len(record) > len(_RECORD_KEYS):
        raise CostOfPassInputError("unknown record keys")
    for key in record:
        if not isinstance(key, str):
            raise CostOfPassInputError("non-str record key")
        if key not in _RECORD_KEYS:
            raise CostOfPassInputError(f"unknown record key: {key}")
    for key in _REQUIRED_KEYS:
        if key not in record:
            raise CostOfPassInputError(f"missing {key}")
    task = _label("task_id", record["task_id"])
    arm = _label("arm_id", record["arm_id"])
    cls = _label("arm_class", record["arm_class"])
    trials = _count("trials", record["trials"], 1, MAX_TRIALS)
    passes = _count("passes", record["passes"], 0, trials)
    wave = _count("wave", record.get("wave", 0), 0, MAX_WAVE)
    raw_cost = record.get("cost_usd")
    cost = None if raw_cost is None else _real("cost_usd", raw_cost, MAX_COST_USD)
    complete = record.get("cost_complete", True)
    if type(complete) is not bool:
        raise CostOfPassInputError("invalid cost_complete")
    priced = _priced_cost(cost, complete)
    cop = None if priced is None else _cost_of_pass(priced, passes)
    assert cop is None or cop >= 0.0, "cost-of-pass-non-negative"
    return Cell(task, arm, cls, wave, trials, passes, cost, complete, passes / trials,
                None if priced is None else priced / trials, cop, passes == 0, priced is None)


def _load_human(human_costs: object, tasks: set[str]) -> dict[str, float]:
    if human_costs is None:
        return {}
    if not isinstance(human_costs, Mapping) or len(human_costs) > len(tasks):
        raise CostOfPassInputError("invalid human_costs")
    result: dict[str, float] = {}
    for task, cost in human_costs.items():
        if type(task) is not str or task not in tasks:
            raise CostOfPassInputError("unknown task_id in human_costs")
        result[task] = _real("human_costs", cost, MAX_COST_USD)
    return result


def load_portfolio(records: object, human_costs: object = None) -> Portfolio:
    if not isinstance(records, (list, tuple)) or not 1 <= len(records) <= MAX_RECORDS:
        raise CostOfPassInputError("invalid records")
    tasks: set[str] = set()
    classes: dict[str, str] = {}
    waves: dict[str, int] = {}
    cells: dict[tuple[str, str], Cell] = {}
    for record in records:
        cell = _load_cell(record)
        key = (cell.task_id, cell.arm_id)
        if key in cells:
            raise CostOfPassInputError("duplicate task_id and arm_id")
        if classes.setdefault(cell.arm_id, cell.arm_class) != cell.arm_class:
            raise CostOfPassInputError("conflicting arm_class for arm_id")
        if waves.setdefault(cell.arm_id, cell.wave) != cell.wave:
            raise CostOfPassInputError("conflicting wave for arm_id")
        tasks.add(cell.task_id)
        if len(tasks) > MAX_TASKS:
            raise CostOfPassInputError("too many task_ids")
        if len(classes) > MAX_ARMS:
            raise CostOfPassInputError("too many arm_ids")
        cells[key] = cell
    human = _load_human(human_costs, tasks)
    ordered = tuple(cells[key] for key in sorted(cells))
    unpriced = sum(cell.unpriced for cell in ordered)
    arm_ids = tuple(sorted(classes))
    return Portfolio(ordered, tuple(sorted(tasks)), arm_ids,
                     {arm: classes[arm] for arm in arm_ids},
                     {arm: waves[arm] for arm in arm_ids},
                     dict(sorted(human.items())), unpriced, sum(cell.infeasible for cell in ordered),
                     len(tasks) * len(classes) - len(ordered), unpriced > 0)


def _select_arms(portfolio: Portfolio, arm_ids: object, field_name: str) -> set[str]:
    if arm_ids is None and field_name == "arm_ids":
        return set(portfolio.arm_ids)
    if (not isinstance(arm_ids, Collection) or isinstance(arm_ids, (str, bytes))
            or len(arm_ids) > MAX_RECORDS):
        raise CostOfPassInputError(f"invalid {field_name}")
    selected: set[str] = set()
    for arm in arm_ids:
        if type(arm) is not str or arm not in portfolio.arm_class:
            raise CostOfPassInputError(f"unknown arm_id in {field_name}")
        selected.add(arm)
    return selected


def _task_frontier(portfolio: Portfolio, task: str, selected: set[str]) -> TaskFrontier:
    winner: Cell | None = None
    best: tuple[float, str] | None = None
    unpriced = infeasible = 0
    for cell in portfolio._task_cells[task]:
        if cell.arm_id not in selected:
            continue
        unpriced += cell.unpriced
        infeasible += cell.infeasible
        cop = cell.cost_of_pass_usd
        if cop is not None:
            rank = _frontier_rank(cop, cell.arm_id)
            if best is None or rank < best:
                winner, best = cell, rank
    lm = None if winner is None else winner.cost_of_pass_usd
    human = portfolio.human_costs.get(task)
    return TaskFrontier(task, lm, None if winner is None else winner.arm_id,
                        None if winner is None else winner.arm_class, human, _ground(lm, human),
                        lm is not None and human is not None and lm < human,
                        _human_savings(lm, human), unpriced, infeasible)


def compute_frontier(portfolio: Portfolio, arm_ids: object = None) -> tuple[TaskFrontier, ...]:
    selected = _select_arms(portfolio, arm_ids, "arm_ids")
    return tuple(_task_frontier(portfolio, task, selected) for task in portfolio.task_ids)


def _wave_groups(portfolio: Portfolio, waves: object) -> dict[int, tuple[str, ...]]:
    if waves is None:
        return {wave: tuple(arm for arm in portfolio.arm_ids if portfolio.arm_wave[arm] == wave)
                for wave in sorted(set(portfolio.arm_wave.values()))}
    if not isinstance(waves, (tuple, list)) or not 1 <= len(waves) <= MAX_ARMS:
        raise CostOfPassInputError("invalid waves")
    groups: dict[int, tuple[str, ...]] = {}
    seen: set[str] = set()
    for index, group in enumerate(waves):
        if not isinstance(group, (list, tuple)) or not group:
            raise CostOfPassInputError("invalid waves group")
        selected = _select_arms(portfolio, group, "waves")
        if selected & seen:
            raise CostOfPassInputError("duplicate arm_id in waves")
        seen.update(selected)
        groups[index] = tuple(sorted(selected))
    return groups


def _grounded(frontier: Sequence[TaskFrontier]) -> tuple[float | None, ...]:
    return tuple(row.grounded_cost_of_pass_usd for row in frontier)


def compute_wave_gains(portfolio: Portfolio, waves: object = None) -> tuple[WaveStep, ...]:
    grouped = _wave_groups(portfolio, waves)
    groups = tuple(grouped.values())
    previous = tuple(portfolio.human_costs.get(task) for task in portfolio.task_ids)
    steps: list[WaveStep] = []
    for index, (wave, arms) in enumerate(grouped.items()):
        current = _grounded(compute_frontier(portfolio, _cumulative(groups, index)))
        gains = tuple(_gain(prev, new) for prev, new in zip(previous, current, strict=True))
        assert all(p is None or (n is not None and n <= p)
                   for p, n in zip(previous, current, strict=True)), "wave-frontier-monotone"
        assert all(g is None or g >= 0.0 for g in gains), "gain-non-negative"
        steps.append(WaveStep(wave, arms, current, gains, _mean_total(current),
                              _mean_finite(gains), gains.count(None)))
        previous = current
    return tuple(steps)


def _class_arms(portfolio: Portfolio) -> dict[str, tuple[str, ...]]:
    groups: dict[str, list[str]] = {}
    for arm in portfolio.arm_ids:
        groups.setdefault(portfolio.arm_class[arm], []).append(arm)
    return {cls: tuple(groups[cls]) for cls in sorted(groups)}


def _counterfactuals(
    portfolio: Portfolio, full: tuple[TaskFrontier, ...], groups: Mapping[str, tuple[str, ...]],
) -> tuple[ClassCounterfactual, ...]:
    grounded = _grounded(full)
    mean_full = _mean_total(grounded)
    solved = sum(row.winner_arm_id is not None for row in full)
    results: list[ClassCounterfactual] = []
    for cls, arms in groups.items():
        without = _grounded(compute_frontier(portfolio, _without_class(portfolio, cls)))
        penalties = tuple(_gain(w, f) for w, f in zip(without, grounded, strict=True))
        assert all(p is None or p >= 0.0 for p in penalties), "penalty-non-negative"
        wins = sum(row.winner_class == cls for row in full)
        total_penalty = _mean_total(penalties)
        relative = (total_penalty / mean_full if total_penalty is not None
                    and mean_full is not None and mean_full > 0 else None)
        if relative is not None and not _finite(relative):
            relative = None
        results.append(ClassCounterfactual(cls, arms, wins, wins / solved if solved else 0.0,
                                          penalties, _mean_finite(penalties),
                                          penalties.count(None), relative))
    return tuple(results)


def compute_counterfactuals(portfolio: Portfolio) -> tuple[ClassCounterfactual, ...]:
    return _counterfactuals(portfolio, compute_frontier(portfolio), _class_arms(portfolio))


def _class_report(
    cls: str, arms: tuple[str, ...], frontier: tuple[TaskFrontier, ...],
    solo: tuple[TaskFrontier, ...], solo_class: str, solo_mean: float | None, tolerance: float,
) -> dict[str, Any]:
    lm = tuple(row.lm_cost_of_pass_usd for row in frontier)
    comparison = tuple(_compare(c, row.lm_cost_of_pass_usd, tolerance)
                       for c, row in zip(lm, solo, strict=True))
    wins, losses = comparison.count("win"), comparison.count("loss")
    grounded = _grounded(frontier)
    gains = tuple(_gain(s.grounded_cost_of_pass_usd, _ground(c, s.grounded_cost_of_pass_usd))
                  for c, s in zip(grounded, solo, strict=True))
    assert all(g is None or g >= 0.0 for g in gains), "gain-non-negative"
    mean = _mean_total(grounded)
    solved = len(lm) - lm.count(None)
    reduces_mean = (mean is not None and solo_mean is not None and solved >= 1
                    and (solo_mean - mean) > tolerance * solo_mean)
    return {
        "arm_class": cls,
        "arm_ids": list(arms),
        "relation": "BASELINE" if cls == solo_class else _relation(wins, losses, reduces_mean),
        "solved_tasks": solved,
        "wins_vs_solo": wins,
        "losses_vs_solo": losses,
        "ties_vs_solo": comparison.count("tie"),
        "mean_cost_of_pass_usd": _mean_finite(lm),
        "mean_grounded_cost_of_pass_usd": mean,
        "beats_human_tasks": sum(row.beats_human for row in frontier),
        "mean_gain_over_solo_usd": _mean_finite(gains),
        "newly_solved_tasks": gains.count(None),
    }


def _reasons(portfolio: Portfolio, groups: Mapping[str, tuple[str, ...]], solo: str) -> list[str]:
    reasons = []
    if portfolio.unpriced_cells:
        reasons.append("unpriced-cells")
    if portfolio.missing_cells:
        reasons.append("missing-cells")
    if solo not in groups:
        reasons.append("no-solo-class")
    if not any(cls != solo for cls in groups):
        reasons.append("no-candidate-class")
    return sorted(reasons)


def _summary(frontier: Sequence[TaskFrontier]) -> dict[str, Any]:
    lm = tuple(row.lm_cost_of_pass_usd for row in frontier)
    return {
        "solved_tasks": len(lm) - lm.count(None),
        "mean_lm_cost_of_pass_usd": _mean_finite(lm),
        "mean_grounded_cost_of_pass_usd": _mean_total(_grounded(frontier)),
        "human_savings_usd": math.fsum(row.human_savings_usd for row in frontier),
        "beats_human_tasks": sum(row.beats_human for row in frontier),
    }


def _report_row(row: WaveStep | ClassCounterfactual) -> dict[str, Any]:
    return {key: list(value) if isinstance(value, tuple) else value
            for key, value in vars(row).items()}


def evaluate_pace_economics(
    records: object, human_costs: object = None, *, solo_class: str = SOLO_CLASS,
    tolerance: float = DEFAULT_TOLERANCE,
) -> dict[str, Any]:
    solo_class = _label("solo_class", solo_class)
    tolerance = _real("tolerance", tolerance, 1.0)
    if tolerance >= 1.0:
        raise CostOfPassInputError("invalid tolerance")
    portfolio = load_portfolio(records, human_costs)
    groups = _class_arms(portfolio)
    frontiers = {cls: compute_frontier(portfolio, arms) for cls, arms in groups.items()}
    solo = frontiers[solo_class] if solo_class in frontiers else compute_frontier(portfolio, ())
    solo_mean = _mean_total(_grounded(solo))
    classes = [_class_report(cls, arms, frontiers[cls], solo, solo_class, solo_mean, tolerance)
               for cls, arms in groups.items()]
    reasons = _reasons(portfolio, groups, solo_class)
    verdict = _verdict(reasons, [row["relation"] for row in classes if row["arm_class"] != solo_class])
    assert verdict in VERDICTS, "verdict-known"
    full = compute_frontier(portfolio)
    report = {
        "schema": SCHEMA,
        "verdict": verdict,
        "reasons": reasons,
        "gain_classes": [row["arm_class"] for row in classes if row["relation"] == "GAIN"],
        "solo_class": solo_class,
        "tolerance": tolerance,
        "incomplete_cost_coverage": portfolio.incomplete_cost_coverage,
        "counts": {
            "tasks": len(portfolio.task_ids), "arms": len(portfolio.arm_ids),
            "records": len(portfolio.cells), "unpriced_cells": portfolio.unpriced_cells,
            "infeasible_cells": portfolio.infeasible_cells, "missing_cells": portfolio.missing_cells,
        },
        "summary": _summary(full),
        "cells": [dict(vars(cell)) for cell in portfolio.cells],
        "frontier": [dict(vars(row)) for row in full],
        "waves": [_report_row(step) for step in compute_wave_gains(portfolio)],
        "counterfactuals": [_report_row(row) for row in _counterfactuals(portfolio, full, groups)],
        "classes": classes,
    }
    report["report_sha256"] = hashlib.sha256(report_json(report).encode("utf-8")).hexdigest()
    return report


def report_json(report: object) -> str:
    return canonical_json(report, max_nodes=_MAX_JSON_NODES)

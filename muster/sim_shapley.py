from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from fractions import Fraction
from itertools import permutations
from math import factorial
from pathlib import Path
from random import Random
from typing import Any

from muster import attribution, render
from muster.model import SeatRun, SeatTrial
from muster.roster import NOP, ORACLE, roster_key
from muster.shapley import MAX_SHAPLEY_SEATS, compute_shapley
from muster.sim_fixture import Run

REWARD = "reward"
EPS = 1e-9
KINDS = ("additive", "and", "or", "interference", "mixed")
Assignment = tuple[tuple[str, str], ...]


class _UnreadableMeans(Mapping[Assignment, Mapping[str, Any]]):
    def __getitem__(self, key: Assignment) -> Mapping[str, Any]:
        raise AssertionError(f"lattice read at {key}")

    def __iter__(self) -> Iterator[Assignment]:
        raise AssertionError("lattice iteration")

    def __len__(self) -> int:
        raise AssertionError("lattice length read")


def _names(seed: int, count: int, rng: Random) -> list[str]:
    assert 1 <= count <= 64
    result = [f"seat-{seed}-{count}-{index}-{rng.getrandbits(24)}" for index in range(count)]
    assert len(set(result)) == count
    return result


def _lattice(names: Sequence[str]) -> list[Assignment]:
    assert 1 <= len(names) <= MAX_SHAPLEY_SEATS
    return [
        tuple((seat, ORACLE if mask >> index & 1 else NOP) for index, seat in enumerate(names))
        for mask in range(1 << len(names))
    ]


def _means(names: Sequence[str], cells: Sequence[float]) -> dict[Assignment, dict[str, Any]]:
    assert len(cells) == 1 << len(names)
    return {assignment: {REWARD: cells[mask]} for mask, assignment in enumerate(_lattice(names))}


def _compute(names: Sequence[str], cells: Sequence[float]) -> dict[str, Any]:
    return compute_shapley([(name, True) for name in names], _means(names, cells), [REWARD], NOP)


def _games(count: int, rng: Random) -> dict[str, list[float]]:
    assert 1 <= count <= 5
    size, full = 1 << count, (1 << count) - 1
    weights = [rng.uniform(-2.0, 2.0) for _ in range(count)]
    additive = [sum(weights[index] for index in range(count) if mask >> index & 1) for mask in range(size)]
    peak = count // 2
    interference = [1.0, 0.0] if count == 1 else [
        float(min(mask.bit_count(), 2 * peak - mask.bit_count())) for mask in range(size)
    ]
    return {
        "additive": additive,
        "and": [float(mask == full) for mask in range(size)],
        "or": [float(mask != 0) for mask in range(size)],
        "interference": interference,
        "mixed": [rng.uniform(-1.0, 1.0) for _ in range(size)],
    }


def _detail(holds: bool, value: Any) -> str:
    return "" if holds else str(value)


def _values_close(values: dict[str, Any], names: Sequence[str], expected: Sequence[float]) -> bool:
    assert len(names) == len(expected)
    return set(values) == set(names) and all(
        abs(values[name] - expected[index]) <= EPS for index, name in enumerate(names)
    )


def _check_efficiency(
    run: Run, kind: str, count: int, cells: Sequence[float], report: dict[str, Any]
) -> None:
    entry = report["values"][REWARD]
    values = entry["values"]
    baseline, grand = cells[0], cells[-1]
    gain = grand - baseline
    solo_sum = sum(cells[1 << index] - baseline for index in range(count))
    holds = (
        report["status"] == "ok"
        and entry["status"] == "ok"
        and abs(sum(values.values()) - gain) <= EPS
        and abs(entry["total_gain"] - gain) <= EPS
        and abs(entry["baseline"] - baseline) <= EPS
        and abs(entry["grand"] - grand) <= EPS
        and abs(entry["solo_sum"] - solo_sum) <= EPS
        and abs(entry["synergy"] - (gain - solo_sum)) <= EPS
    )
    run.require("shapley/axioms", "efficiency-and-totals", holds, _detail(holds, (kind, count, entry)))


def _check_closed_form(
    run: Run, kind: str, names: Sequence[str], cells: Sequence[float], entry: dict[str, Any]
) -> None:
    count = len(names)
    if kind == "interference":
        best_mask = max(range(len(cells)), key=lambda mask: (cells[mask], -mask.bit_count(), -mask))
        best_roster = roster_key(_lattice(names)[best_mask])
        tax = cells[best_mask] - cells[-1]
        holds = (
            entry["coordination_tax"] == tax > 0
            and entry["harmful_joins"] > 0
            and entry["best"] == cells[best_mask]
            and entry["best_roster"] == best_roster
        )
        run.require("shapley/closed-forms", "interference-tax-and-best", holds, _detail(holds, entry))
        return
    assert kind in ("additive", "and", "or")
    if kind == "additive":
        expected = [cells[1 << index] - cells[0] for index in range(count)]
        synergy = 0.0
    elif kind == "and":
        expected, synergy = [1.0 / count] * count, float(count >= 2)
    else:
        expected, synergy = [1.0 / count] * count, float(1 - count)
    holds = _values_close(entry["values"], names, expected) and abs(entry["synergy"] - synergy) <= EPS
    run.require("shapley/closed-forms", f"{kind}-values", holds, _detail(holds, (count, entry)))


def _check_full_symmetry(run: Run, kind: str, names: Sequence[str], entry: dict[str, Any]) -> None:
    values = [entry["values"][name] for name in names]
    holds = all(abs(value - values[0]) <= EPS for value in values)
    run.require("shapley/axioms", "symmetry", holds, _detail(holds, (kind, names, values)))


def _old_mask(mask: int, order: Sequence[int]) -> int:
    assert len(order) <= 5
    old = 0
    for new_index, old_index in enumerate(order):
        old |= ((mask >> new_index) & 1) << old_index
    return old


def _check_relabeling(
    run: Run, names: list[str], cells: list[float], report: dict[str, Any], rng: Random
) -> None:
    count = len(names)
    order = list(range(count))
    rng.shuffle(order)
    shuffled_names = [names[index] for index in order]
    shuffled_cells = [cells[_old_mask(mask, order)] for mask in range(len(cells))]
    shuffled = _compute(shuffled_names, shuffled_cells)["values"][REWARD]
    original = report["values"][REWARD]["values"]
    expected = [original[names[old_index]] for old_index in order]
    holds = _values_close(shuffled["values"], shuffled_names, expected)
    run.require("shapley/axioms", "relabeling-permutes-values", holds, _detail(holds, shuffled))
    if count >= 2:
        symmetric = []
        for mask in range(len(cells)):
            swapped = (mask & ~3) | ((mask & 1) << 1) | ((mask & 2) >> 1)
            symmetric.append((cells[mask] + cells[swapped]) / 2.0)
        entry = _compute(names, symmetric)["values"][REWARD]
        holds = abs(entry["values"][names[0]] - entry["values"][names[1]]) <= EPS
        run.require("shapley/axioms", "symmetrized-seats-match", holds, _detail(holds, entry))


def _check_null_player(run: Run, names: list[str], rng: Random) -> None:
    count = len(names)
    assert 1 <= count <= 5
    idle = rng.randrange(count)
    low = (1 << idle) - 1
    base = [rng.uniform(-1.0, 1.0) for _ in range(1 << (count - 1))]
    cells = [base[(mask & low) | ((mask >> (idle + 1)) << idle)] for mask in range(1 << count)]
    values = _compute(names, cells)["values"][REWARD]["values"]
    others = [name for index, name in enumerate(names) if index != idle]
    kept = _compute(others, base)["values"][REWARD]["values"] if others else {}
    holds = abs(values[names[idle]]) <= EPS and all(abs(values[name] - kept[name]) <= EPS for name in others)
    run.require("shapley/axioms", "null-player-and-preservation", holds, _detail(holds, (idle, values)))


def _check_linearity(
    run: Run, names: list[str], cells: list[float], report: dict[str, Any], rng: Random
) -> None:
    other = [rng.uniform(-1.0, 1.0) for _ in cells]
    first, second = rng.uniform(-2.0, 2.0), rng.uniform(-2.0, 2.0)
    combined = [first * left + second * right for left, right in zip(cells, other, strict=True)]
    other_report = _compute(names, other)
    combined_entry = _compute(names, combined)["values"][REWARD]
    left, right = report["values"][REWARD]["values"], other_report["values"][REWARD]["values"]
    expected = [first * left[name] + second * right[name] for name in names]
    holds = _values_close(combined_entry["values"], names, expected)
    run.require("shapley/axioms", "linearity", holds, _detail(holds, combined_entry))


def _reference(cells: Sequence[float]) -> list[Fraction]:
    count, size = (len(cells)).bit_length() - 1, len(cells)
    assert 1 <= count <= 5 and size == 1 << count
    ratios = [cell.as_integer_ratio() for cell in cells]
    scale = max(denominator for _, denominator in ratios)
    exact = [numerator * (scale // denominator) for numerator, denominator in ratios]
    totals = [0] * count
    for order in permutations(range(count)):
        mask = 0
        for index in order:
            joined = mask | (1 << index)
            totals[index] += exact[joined] - exact[mask]
            mask = joined
    return [Fraction(total, factorial(count) * scale) for total in totals]


def _check_reference(run: Run, names: list[str], cells: list[float], report: dict[str, Any]) -> None:
    entry = report["values"][REWARD]
    expected = [float(value) for value in _reference(cells)]
    holds = _values_close(entry["values"], names, expected)
    run.require("shapley/reference", "all-permutations-fraction", holds, _detail(holds, entry))
    if len(names) == 2:
        interaction = cells[3] - cells[1] - cells[2] + cells[0]
        rows = entry["interactions"]
        holds = (
            len(rows) == 1
            and rows[0]["seats"] == names
            and abs(rows[0]["index"] - interaction) <= EPS
        )
        run.require("shapley/reference", "pairwise-interaction", holds, f"N=2: {rows}")


def _check_missing(
    run: Run, names: list[str], cells: list[float], means: dict[Assignment, dict[str, Any]],
    removed: Sequence[int], label: str
) -> None:
    report = compute_shapley([(name, True) for name in names], means, [REWARD], NOP)
    lattice = _lattice(names)
    missing = sorted(roster_key(lattice[mask]) for mask in removed)
    expected = {
        "status": "incomplete", "present": len(cells) - len(removed), "required": len(cells),
        "missing_rosters": missing, "values": {},
    }
    entry = report["values"][REWARD]
    holds = report["status"] == "incomplete" and entry == expected
    run.require("shapley/incomplete", label, holds, _detail(holds, (removed, report)))


def _check_incomplete(run: Run, rng: Random) -> None:
    names = _names(run.seed, 3, rng)
    cells = [rng.uniform(-1.0, 1.0) for _ in range(8)]
    removed = sorted(rng.sample(range(8), rng.randint(1, 8)))
    means = _means(names, cells)
    for mask in removed:
        del means[_lattice(names)[mask]]
    _check_missing(run, names, cells, means, removed, "deleted-rosters")
    mask = rng.randrange(8)
    none_means = _means(names, cells)
    none_means[_lattice(names)[mask]][REWARD] = None
    _check_missing(run, names, cells, none_means, [mask], "none-mean")
    key_means = _means(names, cells)
    del key_means[_lattice(names)[mask]][REWARD]
    _check_missing(run, names, cells, key_means, [mask], "deleted-reward-key")
    two_keys = _means(names, cells)
    for values in two_keys.values():
        values["bonus"] = 1.0
    del two_keys[_lattice(names)[mask]]["bonus"]
    report = compute_shapley([(name, True) for name in names], two_keys, [REWARD, "bonus"], NOP)
    holds = (
        report["status"] == "ok" and report["values"][REWARD]["status"] == "ok"
        and report["values"]["bonus"]["status"] == "incomplete"
        and report["values"]["bonus"]["missing_rosters"] == [roster_key(_lattice(names)[mask])]
    )
    run.require("shapley/incomplete", "one-complete-key-keeps-ok", holds, _detail(holds, report))


def _check_limits(run: Run) -> None:
    for count in (11, 64):
        names = [f"seat-{index}" for index in range(count)]
        seats = [(name, True) for name in names]
        report = compute_shapley(seats, _UnreadableMeans(), [REWARD], NOP)
        expected = {"status": "too_many_seats", "max_seats": 10, "seat_count": count, "values": {}}
        run.require("shapley/limits", "too-many-seats-short-circuit", report == expected, str(report))
    if run.seed % 8 == 0:
        names = [f"seat-{index}" for index in range(10)]
        report = compute_shapley([(name, True) for name in names], {}, [REWARD], NOP)
        entry = report["values"][REWARD]
        holds = (
            report["status"] == "incomplete" and entry["status"] == "incomplete"
            and entry["required"] == 1024 and entry["present"] == 0
            and len(entry["missing_rosters"]) == 1024 and entry["values"] == {}
        )
        run.require("shapley/limits", "ten-seats-empty-lattice", holds, _detail(holds, entry))


def _check_hostile(run: Run, rng: Random) -> None:
    names = _names(run.seed, 3, rng)
    cells = [rng.uniform(-1.0, 1.0) for _ in range(8)]
    base = _means(names, cells)
    lattice = _lattice(names)
    hostile_values: tuple[Any, ...] = (True, False, float("nan"), float("inf"), float("-inf"), "1.0", 1e301)
    for hostile in hostile_values:
        mask = rng.randrange(8)
        means = dict(base)
        means[lattice[mask]] = {REWARD: hostile}
        report = compute_shapley([(name, True) for name in names], means, [REWARD], NOP)
        expected = {
            "status": "invalid", "present": 7, "required": 8, "missing_rosters": [],
            "values": {}, "invalid_rosters": [roster_key(lattice[mask])],
        }
        entry = report["values"][REWARD]
        holds = entry == expected
        run.require("shapley/hostile", "invalid-mean", holds, _detail(holds, (hostile, entry)))
    mask = rng.randrange(8)
    integer_cells = list(cells)
    integer_cells[mask] = 1.0
    integer_means = _means(names, integer_cells)
    integer_means[lattice[mask]][REWARD] = 1
    integer = compute_shapley([(name, True) for name in names], integer_means, [REWARD], NOP)
    floating = _compute(names, integer_cells)
    holds = integer["status"] == "ok" and integer == floating
    run.require("shapley/hostile", "integer-mean-matches-float", holds, _detail(holds, integer))


def _seat_run(seat: str, policy: str) -> SeatRun:
    return SeatRun(
        seat=seat, under_test=True, agent=policy, model=None, policy=policy, exception=None,
        started_at=None, finished_at=None, tokens_in=None, tokens_cache=None, tokens_out=None,
        cost_usd=None, trajectory=None, logs=Path("logs"),
    )


def _trials(names: Sequence[str], cells: Sequence[float]) -> list[SeatTrial]:
    trials = []
    for mask, assignment in enumerate(_lattice(names)):
        trials.append(SeatTrial(
            path=Path(f"roster-{mask}"), trial_name=f"roster-{mask}", task="shapley-sim",
            task_checksum="sim-checksum", rewards={REWARD: cells[mask]}, reward_valid=True,
            exception=None, seats=tuple(_seat_run(seat, policy) for seat, policy in assignment),
            artifacts=Path("artifacts"), started_at=None, finished_at=None,
        ))
    return trials


def _check_attribution(run: Run, rng: Random) -> None:
    names = _names(run.seed, 3, rng)[:rng.randint(1, 3)]
    cells = [rng.uniform(-1.0, 1.0) for _ in range(1 << len(names))]
    trials = _trials(names, cells)
    report = attribution.analyze(trials)
    direct = _compute(names, cells)
    values = report["shapley"]["values"][REWARD]["values"]
    direct_values = direct["values"][REWARD]["values"]
    text = attribution.text(report)
    holds = report["shapley"]["status"] == "ok" and values == direct_values
    run.require("shapley/attribution", "analyze-matches-direct", holds, _detail(holds, report["shapley"]))
    run.require("shapley/attribution", "text-section-present", "Shapley attribution" in text, text)
    shuffled = list(trials)
    rng.shuffle(shuffled)
    reordered = attribution.analyze(shuffled)
    encoded = render.to_json(report)
    holds = render.to_json(reordered) == encoded and attribution.text(reordered) == text
    run.require("shapley/attribution", "trial-order-is-deterministic", holds, "shuffled trials differ")
    restored = json.loads(encoded)
    holds = attribution.text(restored) == text
    run.require("shapley/attribution", "json-round-trip-text", holds, "JSON text differs")
    removed = rng.randrange(len(trials))
    incomplete = attribution.analyze([*trials[:removed], *trials[removed + 1:]])
    missing = [roster_key(_lattice(names)[removed])]
    shapley = incomplete["shapley"]
    holds = (
        shapley["status"] == "incomplete" and shapley["values"][REWARD]["missing_rosters"] == missing
        and "Shapley attribution" not in attribution.text(incomplete)
    )
    run.require("shapley/attribution", "missing-trial-suppresses-section", holds, _detail(holds, shapley))


def check_shapley(run: Run, rng: Random) -> None:
    with run.section("shapley"):
        for count in range(1, 6):
            names = _names(run.seed, count, rng)
            games = _games(count, rng)
            reports = {kind: _compute(names, cells) for kind, cells in games.items()}
            for kind in KINDS:
                _check_efficiency(run, kind, count, games[kind], reports[kind])
                if kind != "mixed":
                    _check_closed_form(run, kind, names, games[kind], reports[kind]["values"][REWARD])
                if kind in ("and", "or", "interference"):
                    _check_full_symmetry(run, kind, names, reports[kind]["values"][REWARD])
            _check_relabeling(run, names, games["mixed"], reports["mixed"], rng)
            _check_null_player(run, names, rng)
            _check_linearity(run, names, games["mixed"], reports["mixed"], rng)
            _check_reference(run, names, games["mixed"], reports["mixed"])
        _check_incomplete(run, rng)
        _check_limits(run)
        _check_hostile(run, rng)
        _check_attribution(run, rng)

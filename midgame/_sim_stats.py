import math
import random
from dataclasses import dataclass, field

from midgame._sim_fakes import Result
from midgame.verdict import (
    MOVES,
    ROUNDING,
    Point,
    build_points,
    gain_is_clear,
    interval,
    mean,
    summary,
)

LOST_RATE = 0.05
DRAWS = 1000
Z_MAX = 4.0
SPREAD = 0.30


@dataclass(frozen=True)
class Shape:
    tasks: int
    points: int
    runs: int
    worlds: int

    @property
    def name(self) -> str:
        return f"{self.tasks}x{self.points}x{self.runs}"


SHAPES = (Shape(3, 4, 8, 1000), Shape(8, 8, 8, 400))


@dataclass
class Tally:
    fired: int = 0
    covered: int = 0
    gains: dict[str, list[float]] = field(default_factory=dict)
    spans: list[tuple[float, float]] = field(default_factory=list)
    cells: dict[str, list[float]] = field(default_factory=dict)

    def add(self, key: str, value: float) -> None:
        self.gains.setdefault(key, []).append(value)


def z_score(values: list[float]) -> float:
    centre = mean(values)
    spread = math.sqrt(sum((value - centre) ** 2 for value in values) / (len(values) - 1))
    return centre / (spread / math.sqrt(len(values))) if spread else math.copysign(math.inf, centre)


def plant_odds(rng: random.Random, shape: Shape, equal: bool) -> dict[str, dict[str, float]]:
    odds = {}
    for task in range(shape.tasks):
        base = rng.uniform(0.25, 0.75)
        for point in range(shape.points):
            keep = base if equal else min(1.0, max(0.0, rng.gauss(base, SPREAD)))
            middle = (keep + base) / 2
            clear = base if equal else min(1.0, max(0.0, rng.gauss(middle, SPREAD / 2)))
            name = f"task{task}-run{point}-s{point + 1}"
            odds[name] = {"keep": keep, "clear": clear, "restart": base}
    return odds


def play_runs(
    rng: random.Random, name: str, move: str, odds: float, runs: int
) -> tuple[list[dict], tuple[int, int]]:
    rows, passed, measured = [], 0, 0
    for run in range(runs):
        for turn in ("first", "again"):
            lost = rng.random() < LOST_RATE
            grade = None if lost else rng.random() < odds
            row = {"point": name, "move": move, "measured": not lost, "passed": grade}
            rows.append({**row, "task": name.split("-")[0], "trial": f"{name}__{run}{turn}"})
            measured, passed = measured + (not lost), passed + bool(grade)
            if not lost:
                break
    return rows, (passed, measured)


def play_world(
    rng: random.Random, odds: dict[str, dict[str, float]], runs: int
) -> tuple[list[Point], dict[str, tuple[dict, dict]]]:
    pool, batches, frozen, truth = [], {"a": [], "b": []}, [], {}
    pools, fresh, bases = {}, {}, {}
    for name, chance in odds.items():
        task = name.split("-")[0]
        if task not in pools:
            rows, pools[task] = play_runs(
                rng, f"{task}-pool", "restart", chance["restart"], 2 * runs
            )
            pool += rows
            bases[task] = [row for row in rows if row["measured"]]
            state = f"{task}-run0-s0"
            rows, fresh[task] = play_runs(rng, state, "restart", chance["restart"], 2 * runs)
            batches["b"] += rows
        base = bases[task].pop(rng.randrange(len(bases[task])))
        frozen.append({"point": name, "trial": base["trial"]})
        cells = {}
        for batch, target in batches.items():
            cells[batch] = {}
            for move in ("keep", "clear"):
                rows, cells[batch][move] = play_runs(rng, name, move, chance[move], runs)
                target += rows
        passed, measured = pools[task]
        cells["a"]["restart"] = (passed - base["passed"], measured - 1)
        cells["b"]["restart"] = fresh[task]
        truth[name] = (cells["a"], cells["b"])
    return build_points(frozen, pool, batches["a"], batches["b"]), truth


def add_world(rng: random.Random, shape: Shape, equal: bool, tally: Tally, result: Result) -> None:
    odds = plant_odds(rng, shape, equal)
    points, truth = play_world(rng, odds, shape.runs)
    step = f"{shape.name}.{'equal' if equal else 'planted'}"
    found = {point.name: (point.a, point.b) for point in points}
    result.require(step, "counts_are_the_true_grades", found == truth)
    for point in points:
        for batch, move in (("a", "keep"), ("a", "clear"), ("b", "keep"), ("b", "clear")):
            passed, measured = getattr(point, batch)[move]
            chance = odds[point.name][move]
            cell = tally.cells.setdefault(move, [0.0, 0.0])
            cell[0] += passed - measured * chance
            cell[1] += measured * chance * (1 - chance)
    got = summary(points)
    low, high = interval(points, "over_keep", rng, DRAWS)
    true_gain = mean([odds[p.name][p.chosen()] - odds[p.name]["keep"] for p in points])
    tally.spans.append((low, high))
    tally.fired += gain_is_clear(got["over_keep"], low)
    tally.covered += low - ROUNDING <= true_gain <= high + ROUNDING
    best_fixed = max(mean([chances[move] for chances in odds.values()]) for move in MOVES)
    chosen = mean([odds[point.name][point.chosen()] for point in points])
    tally.add("best_fixed_error", got["over_best_fixed"] - (chosen - best_fixed))
    tally.add("true_gain", true_gain)
    tally.add("error", got["over_keep"] - true_gain)
    for key in ("over_keep", "over_fixed_from_a", "over_best_fixed"):
        tally.add(key, got[key])


def run_shape(seed: int, shape: Shape, equal: bool, result: Result) -> Tally:
    rng, tally = random.Random(f"midgame-stats/{seed}/{shape.name}/{equal}"), Tally()
    for _ in range(shape.worlds):
        add_world(rng, shape, equal, tally, result)
        result.scenarios += 1
    step = f"{shape.name}.{'equal' if equal else 'planted'}"
    for move, (error, variance) in tally.cells.items():
        z = error / math.sqrt(variance)
        result.require(step, "planted_odds_are_recovered", abs(z) <= Z_MAX, f"{move} z={z:.2f}")
    z = z_score(tally.gains["error"])
    result.require(step, "gain_over_keep_is_unbiased", abs(z) <= Z_MAX, f"z={z:.2f}")
    if equal:
        z = z_score(tally.gains["over_fixed_from_a"])
        result.require(step, "no_gain_over_the_fixed_move_of_a", abs(z) <= Z_MAX, f"z={z:.2f}")
        z = z_score(tally.gains["over_best_fixed"])
        result.require(step, "no_leak_from_batch_b", z <= Z_MAX, f"z={z:.2f}")
    assert len(tally.spans) == shape.worlds and set(tally.cells) < set(MOVES)
    return tally


def measure(seed: int, result: Result) -> dict[str, dict[str, float]]:
    table = {}
    for shape in SHAPES:
        null = run_shape(seed, shape, True, result)
        planted = run_shape(seed, shape, False, result)
        typical = mean(planted.gains["true_gain"])
        table[shape.name] = {
            "worlds": shape.worlds,
            "false_alarms": null.fired,
            "covered": planted.covered,
            "covered_mean_gain": sum(low <= typical <= high for low, high in planted.spans),
            "covered_equal_odds": null.covered,
            "best_fixed_error": round(mean(planted.gains["best_fixed_error"]), 4),
            "null_over_fixed_from_a": round(mean(null.gains["over_fixed_from_a"]), 4),
            "null_over_keep": round(mean(null.gains["over_keep"]), 4),
            "null_over_best_fixed": round(mean(null.gains["over_best_fixed"]), 4),
        }
    return table

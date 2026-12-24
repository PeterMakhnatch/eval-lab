import math
import random
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain, combinations, product
from operator import mul
from typing import NamedTuple

from midgame.early_signs import kind_of, signs_of

SIDE_MIN = 4
LEVEL = 0.05
DRAWS_MIN, DRAWS_MAX = 99, 100_000
PLACEMENTS_MAX = 20_000
BOUND_ERROR = 0.01
BOUND_STEPS = 60
HERE, SO_FAR = "at", "by"


@dataclass(frozen=True)
class Run:
    name: str
    task: str
    image: str
    record: bool
    passed: bool | None
    commands: tuple[str, ...]


@dataclass(frozen=True)
class Split:
    index: int
    scope: str
    sign: str
    mask: int
    same: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.sign} ({self.scope} command {self.index})"


@dataclass(frozen=True)
class Table:
    size: int
    rewards: int
    strata: tuple[tuple[str, int], ...]
    cells: tuple[int, ...]
    reach: tuple[int, ...]
    splits: tuple[tuple[Split, ...], ...]


class Strength(NamedTuple):
    value: float
    up: int
    down: int


ZERO = Strength(0.0, 0, 1)


class Best(NamedTuple):
    strength: Strength
    sign: int
    split: Split | None


class Weight(NamedTuple):
    split: Split
    mask: int
    shares: list[int]
    spreads: list[int]


@dataclass(frozen=True)
class Scale:
    cells: list[int]
    whole: int
    square: int
    weights: list[Weight]


@dataclass(frozen=True)
class Choice:
    index: int
    z: float
    split: Split | None
    p_to_index: float | None = None
    p_search: float | None = None
    p_bound: float | None = None


@dataclass(frozen=True)
class Null:
    exact: bool
    count: int
    maxima: list[list[Strength]]


def signs_at(run: Run, index: int) -> dict[str, frozenset[str]]:
    assert 1 <= index <= len(run.commands)
    each = [signs_of(command) for command in run.commands[:index]]
    return {HERE: each[-1], SO_FAR: frozenset().union(*each)}


def stratum_of(run: Run) -> str:
    return f"{run.image}, {'recorded' if run.record else 'not recorded'}"


def cell_of(run: Run, commands_max: int) -> tuple[str, int]:
    return stratum_of(run), min(len(run.commands), commands_max)


def rank(place: tuple[str, str]) -> tuple[int, int, str]:
    assert place[0] in (HERE, SO_FAR)
    return (place[0] == SO_FAR, kind_of(place[1]), place[1])


def splits_at(runs: list[Run], index: int) -> tuple[Split, ...]:
    masks: dict[tuple[str, str], int] = {}
    reached = 0
    for bit, run in enumerate(runs):
        if len(run.commands) >= index:
            reached += 1
            for scope, signs in signs_at(run, index).items():
                for sign in signs:
                    masks[scope, sign] = masks.get((scope, sign), 0) | 1 << bit
    groups: dict[int, list[tuple[str, str]]] = {}
    for place in sorted(masks, key=rank):
        if SIDE_MIN <= masks[place].bit_count() <= reached - SIDE_MIN:
            groups.setdefault(masks[place], []).append(place)
    splits = []
    for mask, places in groups.items():
        scope, sign = places[0]
        others = tuple(dict.fromkeys(name for _, name in places[1:] if name != sign))
        splits.append(Split(index, scope, sign, mask, others))
    return tuple(splits)


def build_table(runs: list[Run], commands_max: int) -> Table:
    assert runs and all(run.passed is not None for run in runs)
    strata: dict[str, int] = {}
    cells: dict[tuple[str, int], int] = {}
    rewards, reach = 0, [0] * commands_max
    for bit, run in enumerate(runs):
        name = stratum_of(run)
        strata[name] = strata.get(name, 0) | 1 << bit
        cell = cell_of(run, commands_max)
        cells[cell] = cells.get(cell, 0) | 1 << bit
        rewards |= bool(run.passed) << bit
        for place in range(min(len(run.commands), commands_max)):
            reach[place] |= 1 << bit
    splits = tuple(splits_at(runs, index) for index in range(1, commands_max + 1))
    for masks in (strata, cells):
        assert sum(mask.bit_count() for mask in masks.values()) == len(runs)
    places = tuple(sorted(strata.items()))
    shuffles = tuple(cells[cell] for cell in sorted(cells))
    return Table(len(runs), rewards, places, shuffles, tuple(reach), splits)


def above(one: Strength, other: Strength) -> bool:
    if one.value != other.value:
        return one.value > other.value
    return one.up * other.down > other.up * one.down


def scale_of(table: Table, index: int, left: int) -> Scale:
    assert 1 <= index <= len(table.reach) and left.bit_count() <= 1
    reach = table.reach[index - 1] & ~left
    cells = [reach & mask for _, mask in table.strata]
    sizes = [cell.bit_count() for cell in cells]
    squares = [size * size * (size - 1) for size in sizes]
    whole = math.lcm(*(size for size in sizes if size))
    square = math.lcm(*(value for value in squares if value))
    parts = [whole // size if size else 0 for size in sizes]
    square_parts = [square // value if value else 0 for value in squares]
    weights = []
    for split in table.splits[index - 1]:
        mask = split.mask & reach
        if SIDE_MIN <= mask.bit_count() <= reach.bit_count() - SIDE_MIN:
            having = [(mask & cell).bit_count() for cell in cells]
            shares = [n * part for n, part in zip(having, parts, strict=True)]
            mixed = [n * (size - n) for n, size in zip(having, sizes, strict=True)]
            spreads = [n * part for n, part in zip(mixed, square_parts, strict=True)]
            weights.append(Weight(split, mask, shares, spreads))
    return Scale(cells, whole, square, weights)


def strongest(scale: Scale, rewards: int) -> Best:
    passed = [(rewards & cell).bit_count() for cell in scale.cells]
    mixed = [n * (c.bit_count() - n) for n, c in zip(passed, scale.cells, strict=True)]
    best, low = Best(ZERO, 0, None), 0.0
    for split, mask, shares, spreads in scale.weights:
        variance = sum(map(mul, spreads, mixed))
        if variance == 0:
            continue
        excess = scale.whole * (mask & rewards).bit_count() - sum(map(mul, shares, passed))
        up, down = excess * excess * scale.square, variance * scale.whole * scale.whole
        value = up / down
        if value >= low and above(strength := Strength(value, up, down), best.strength):
            best, low = Best(strength, 1 if excess > 0 else -1, split), value
    assert (best.split is None) == (best.strength.up == 0)
    return best


def shuffled(table: Table, rng: random.Random) -> int:
    drawn = 0
    for cell in table.cells:
        places = [bit for bit in range(table.size) if cell >> bit & 1]
        for bit in rng.sample(places, (table.rewards & cell).bit_count()):
            drawn |= 1 << bit
    assert drawn.bit_count() == table.rewards.bit_count()
    return drawn


def placements_of(table: Table) -> int:
    counts = [(cell.bit_count(), (table.rewards & cell).bit_count()) for cell in table.cells]
    return math.prod(math.comb(runs, passed) for runs, passed in counts)


def every_placement(table: Table) -> Iterator[int]:
    choices = []
    for cell in table.cells:
        bits = [1 << bit for bit in range(table.size) if cell >> bit & 1]
        choices.append(combinations(bits, (table.rewards & cell).bit_count()))
    for number, chosen in enumerate(product(*choices), 1):
        assert number <= PLACEMENTS_MAX, "the count of placements is out of its bound"
        yield sum(chain.from_iterable(chosen))


def maxima_of(table: Table, placements: Iterable[int]) -> list[list[Strength]]:
    scales = [scale_of(table, index, 0) for index in range(1, len(table.reach) + 1)]
    maxima: list[list[Strength]] = [[] for _ in scales]
    for rewards in placements:
        most = ZERO
        for place, scale in enumerate(scales):
            strength = strongest(scale, rewards).strength
            most = strength if above(strength, most) else most
            maxima[place].append(most)
    assert len({len(values) for values in maxima}) == 1 and maxima[0]
    return maxima


def null_of(table: Table, draws: int, rng: random.Random) -> Null:
    assert DRAWS_MIN <= draws <= DRAWS_MAX
    count = placements_of(table)
    if count <= PLACEMENTS_MAX:
        null = Null(True, count, maxima_of(table, every_placement(table)))
    else:
        drawn = (shuffled(table, rng) for _ in range(draws))
        null = Null(False, draws, maxima_of(table, drawn))
    assert all(len(values) == null.count for values in null.maxima)
    return null


def p_value(reached: int, null: Null) -> float:
    assert int(null.exact) <= reached <= null.count
    return reached / null.count if null.exact else (1 + reached) / (1 + null.count)


def upper_bound(reached: int, draws: int) -> float:
    assert 0 <= reached <= draws and draws > 0
    if reached == draws:
        return 1.0
    whole = math.lgamma(draws + 1)
    ways = [whole - math.lgamma(n + 1) - math.lgamma(draws - n + 1) for n in range(reached + 1)]
    low, high = reached / draws, 1.0
    for _ in range(BOUND_STEPS):
        middle = (low + high) / 2
        if middle in (low, high):
            break
        yes, no = math.log(middle), math.log1p(-middle)
        tail = math.fsum(math.exp(w + n * yes + (draws - n) * no) for n, w in enumerate(ways))
        low, high = (middle, high) if tail > BOUND_ERROR else (low, middle)
    return high


def p_values(strength: Strength, index: int, null: Null) -> tuple[float, float, float | None]:
    assert 1 <= index <= len(null.maxima) and strength.down > 0
    near, whole = (
        sum(not above(strength, value) for value in null.maxima[place]) for place in (index - 1, -1)
    )
    p_search = p_value(whole, null)
    drawn = not null.exact and p_search <= LEVEL
    return p_value(near, null), p_search, upper_bound(whole, null.count) if drawn else None


def has_comparison(table: Table, index: int) -> bool:
    cells = [table.reach[index - 1] & mask for _, mask in table.strata]
    mixed = [cell for cell in cells if 0 < (table.rewards & cell).bit_count() < cell.bit_count()]
    return any(
        0 < (split.mask & cell).bit_count() < cell.bit_count()
        for split in table.splits[index - 1]
        for cell in mixed
    )


def choices_of(table: Table, null: Null) -> list[Choice]:
    choices = []
    for index in range(1, len(table.reach) + 1):
        strength, sign, split = strongest(scale_of(table, index, 0), table.rewards)
        z = sign * math.sqrt(strength.value)
        ready = has_comparison(table, index)
        found = p_values(strength, index, null) if ready else ()
        choices.append(Choice(index, z, split, *found))
    return choices


def is_find(p_search: float | None, p_bound: float | None) -> bool:
    return p_search is not None and max(p_search, p_bound or 0.0) <= LEVEL


def first_find(choices: Iterable[Choice]) -> int | None:
    return min((c.index for c in choices if is_find(c.p_search, c.p_bound)), default=None)


def majority(rewards: int, runs: int, otherwise: bool) -> bool:
    assert runs >= 0
    passed, size = (rewards & runs).bit_count(), runs.bit_count()
    return otherwise if 2 * passed == size else 2 * passed > size


def left_out_right(table: Table, index: int) -> int:
    reach, right = table.reach[index - 1], 0
    for bit in range(table.size):
        left = 1 << bit
        if not reach & left:
            continue
        others = reach & ~left
        guess = majority(table.rewards, others, False)
        split = strongest(scale_of(table, index, left), table.rewards).split
        if split is not None:
            side = split.mask if split.mask & left else ~split.mask
            guess = majority(table.rewards, side & others, guess)
        right += guess == bool(table.rewards & left)
    assert 0 <= right <= reach.bit_count()
    return right

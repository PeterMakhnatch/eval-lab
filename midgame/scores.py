import math
import random
from collections import Counter
from fractions import Fraction

from midgame.bounds import Picks, Span, lead_span, possible_best, score_span
from midgame.criteria import points, share
from midgame.moments import Moment
from midgame.verdict import DRAWS, MOVES, limits

SEED = "midgame-supervisor-test-1/interval"
CELL_RUNS_MAX = 32
UNIT = math.lcm(*range(1, CELL_RUNS_MAX + 1))
PAIRS = [(move, other) for move in MOVES for other in MOVES if move != other]
Sums = tuple[int, ...]


def whole(value: Fraction) -> int:
    scaled = value * UNIT
    assert scaled.denominator == 1, f"a cell has at most {CELL_RUNS_MAX} runs"
    return int(scaled)


def moment_sums(moment: Moment, picks: Picks) -> Sums:
    pick = picks.get(moment.name)
    spans = [score_span([moment], "b", picks)]
    spans += [lead_span(moment, "b", pick, move) for move in MOVES]
    first = [lead_span(moment, "a", move, other)[0] for move, other in PAIRS]
    return (*(whole(value) for span in spans for value in span), *map(whole, first), 1)


def add(sums: list[Sums]) -> Sums:
    assert sums
    return tuple(map(sum, zip(*sums, strict=True)))


def task_sums(moments: list[Moment], picks: Picks) -> list[Sums]:
    return [
        add([moment_sums(moment, picks) for moment in moments if moment.task == task])
        for task in sorted({moment.task for moment in moments})
    ]


def numbers(sums: list[Sums]) -> tuple[Span, Span, Span]:
    *values, size = add(sums)
    spans = [
        (Fraction(values[at], size * UNIT), Fraction(values[at + 1], size * UNIT))
        for at in (0, 2, 4, 6)
    ]
    first, gains = (
        dict(zip(PAIRS, values[8:], strict=True)),
        dict(zip(MOVES, spans[1:], strict=True)),
    )

    def lead(move: str, other: str) -> Span:
        return Fraction(first[move, other]), Fraction(UNIT * size)

    best = [gains[move] for move in possible_best(list(MOVES), lead)]
    over_b = min(low for low, _ in gains.values()), min(high for _, high in gains.values())
    return spans[0], over_b, (min(low for low, _ in best), max(high for _, high in best))


def intervals(sums: list[Sums]) -> list[Span]:
    rng, draws = random.Random(SEED), []
    for _ in range(DRAWS):
        draws.append(numbers(rng.choices(sums, k=len(sums))))
    found = []
    for at in (0, 1, 2):
        low, _ = limits([draw[at][0] for draw in draws])
        _, high = limits([draw[at][1] for draw in draws])
        found.append((Fraction(low), Fraction(high)))
    return found


def first_choice(moment: Moment) -> str | None:
    found = possible_best(list(MOVES), lambda move, other: lead_span(moment, "a", move, other))
    return found[0] if len(found) == 1 else None


def show_row(name: str, moments: list[Moment], picks: Picks) -> None:
    sums = task_sums(moments, picks)
    got, (_, over_b, over_a) = numbers(sums), intervals(sums)
    cells = [f"{points(got[1])} ({points(over_b)})", f"{points(got[2])} ({points(over_a)})"]
    count = dict(Counter(picks.get(moment.name, "no answer") for moment in moments))
    print(f"{name:24} {len(moments):>7} {share(got[0]):>16} {cells[0]:>36} {cells[1]:>36}  {count}")


def show_table(
    moments: list[Moment], supervisors: dict[str, Picks], rules: dict[str, Picks]
) -> None:
    fixed = {f"always {move}": {m.name: move for m in moments} for move in MOVES}
    chosen = {m.name: move for m in moments if (move := first_choice(m)) is not None}
    print(
        f"{'batch B':24} {'moments':>7} {'score':>16} {'over best fixed of B':>36}"
        f" {'over fixed best in A':>36}  picks"
    )
    for name, picks in {**supervisors, **rules, **fixed, "selected by batch A": chosen}.items():
        show_row(name, moments, picks)
    print(
        "In brackets: 90% interval by task. 'x to y' outside brackets: an unmeasured cell can be"
        " 0% to 100% and a missing answer can be each move. No moment is left out."
    )

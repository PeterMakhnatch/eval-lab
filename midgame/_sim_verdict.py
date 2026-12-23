import random
from fractions import Fraction

from midgame._sim_fakes import Result
from midgame.moments import DESIGNS, Design, Moment, rates_of_others
from midgame.rules import RULES
from midgame.runs import ROW_KEYS
from midgame.supervisor_verdict import (
    Criterion,
    clear_wins,
    decide,
    final_line,
    main_gain,
    rule_gap,
    total_cost,
)
from midgame.verdict import MOVES, Counts

WORLDS = 40
STATES = ("not met", "met", "unmeasured")
Rates = dict[str, Fraction | None]


class Planted:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.size = rng.choice((5, 8))
        self.lost = rng.choice((0.0, 0.0, 0.03))
        self.strong = rng.random() < 0.6
        self.design = Design(self.size, {}, {})
        self.moments: list[Moment] = []
        tasks = self.size - (rng.random() < 0.15)
        for number in range(tasks):
            restart = {batch: self.cell(rng.randint(4, 12), 16) for batch in "ab"}
            for part in range(DESIGNS[self.size]):
                self.moments.append(self.moment(f"task{number}", part, restart))
        names = [moment.name for moment in self.moments]
        self.opus = {name: self.good_pick(name) for name in names if rng.random() > self.lost}
        self.rules = {rule: {name: self.rule_pick(name) for name in names} for rule in RULES}
        self.runs = [self.run() for _ in range(rng.randint(300, 700))]
        self.screen_tasks = tuple(f"task{number}" for number in range(12))
        self.band = rng.choice((3, 4, 5, 7))
        self.screen = self.screen_rows()

    def cell(self, passed: int, runs: int) -> tuple[int, int]:
        lost = self.rng.choice((1, 2, 3)) if self.rng.random() < self.lost else 0
        lost = 11 if lost == 3 and runs == 16 else lost
        return min(passed, runs - lost), runs - lost

    def moment(self, task: str, part: int, restart: dict) -> Moment:
        rng, cells = self.rng, {}
        kind = rng.choice(("keep", "clear", "even", "even"))
        for batch in "ab":
            base = {move: rng.randint(3, 5) for move in ("keep", "clear")}
            if kind != "even":
                base[kind] = 8 if self.strong else rng.randint(4, 7)
            found: Counts = {move: self.cell(passed, 8) for move, passed in base.items()}
            cells[batch] = {**found, "restart": restart[batch]}
        return Moment(f"{task}-run{part}-s{part + 1}", task, cells["a"], cells["b"])

    def good_pick(self, name: str) -> str:
        moment = next(moment for moment in self.moments if moment.name == name)
        if self.rng.random() < 0.2:
            return self.rng.choice(MOVES)
        return max(MOVES, key=lambda move: Fraction(moment.b[move][0], moment.b[move][1]))

    def rule_pick(self, name: str) -> str:
        if self.rng.random() < 0.7:
            return self.opus.get(name, "keep")
        return self.rng.choice(MOVES)

    def run(self) -> dict:
        rng = self.rng
        tokens = rng.choice((100_000, 200_000, 250_000))
        values = (tokens, rng.choice((0, tokens // 2)), rng.choice((10_000, 50_000)))
        gone = rng.random() < self.lost
        names = ("input_tokens", "cache_tokens", "output_tokens")
        return dict(zip(names, (None,) * 3 if gone else values, strict=True))

    def screen_rows(self) -> list[dict]:
        rows = []
        for place, task in enumerate(self.screen_tasks):
            for run in range(8):
                row = dict.fromkeys(ROW_KEYS)
                row |= {"wave": place // 4 + 1, "task": task, "attempt": 1, "graded": True}
                row |= {"reward": float(run < (4 if place < self.band else 8)), "commands": 9}
                rows.append(row | {f"{name}_tokens": 0 for name in ("input", "cache", "output")})
        return rows


def rates(moment: Moment, batch: str) -> Rates:
    counts = moment.a if batch == "a" else moment.b
    return {move: Fraction(*counts[move]) if counts[move][1] >= 6 else None for move in MOVES}


def full(moments: list[Moment], batches: str) -> list[Moment]:
    return [m for m in moments if all(None not in rates(m, batch).values() for batch in batches)]


def average(moments: list[Moment], batch: str, picks: dict[str, str]) -> Fraction:
    values = [rates(moment, batch)[picks[moment.name]] or Fraction(0) for moment in moments]
    return sum(values, Fraction(0)) / len(values)


def always(moments: list[Moment], move: str) -> dict[str, str]:
    return {moment.name: move for moment in moments}


def top_fixed(moments: list[Moment], batch: str) -> tuple[Fraction, str]:
    pairs = [(average(moments, batch, always(moments, move)), move) for move in MOVES]
    best = max(value for value, _ in pairs)
    return best, next(move for value, move in pairs if value == best)


def true_first(world: Planted) -> str:
    used = [m for m in full(world.moments, "b") if m.name in world.opus]
    tasks = sorted({m.task for m in used})
    if len(tasks) < 2:
        return "unmeasured"
    top, move = top_fixed(used, "b")
    gains = {}
    for task in tasks:
        mine = [m for m in used if m.task == task]
        gains[task] = average(mine, "b", world.opus) - average(mine, "b", always(mine, move))
    largest = min(tasks, key=lambda task: (-gains[task], task))
    rest = [m for m in used if m.task != largest]
    small = average(used, "b", world.opus) - top < Fraction(5, 100)
    gone = average(rest, "b", world.opus) - top_fixed(rest, "b")[0] <= 0
    return "met" if small or gone else "not met"


def true_second(world: Planted) -> str:
    used = [m for m in full(world.moments, "b") if m.name in world.opus]
    first = full(world.moments, "a")
    if not used or not first:
        return "unmeasured"
    rule = min(world.rules, key=lambda name: (-average(first, "a", world.rules[name]), name))
    gap = average(used, "b", world.opus) - average(used, "b", world.rules[rule])
    return "met" if gap <= Fraction(3, 100) else "not met"


def true_third(world: Planted) -> str:
    used, wins = full(world.moments, "ab"), 0
    for moment in used:
        mine = [m for m in used if m.task == moment.task]
        tops = {batch: top_fixed(mine, batch)[0] for batch in "ab"}
        leads = [
            min((rates(moment, batch)[move] or Fraction(0)) - tops[batch] for batch in "ab")
            for move in MOVES
        ]
        wins += max(leads) >= Fraction(15, 100)
    total, limit = (20, 4) if world.size == 5 else (24, 5)
    if wins >= limit:
        return "not met"
    return "met" if wins + total - len(used) < limit else "unmeasured"


def true_fourth(world: Planted) -> str:
    prices = [
        Fraction(row["input_tokens"] - row["cache_tokens"], 10)
        + Fraction(row["cache_tokens"], 100)
        + Fraction(row["output_tokens"], 2)
        for row in world.runs
        if row["input_tokens"] is not None
    ]
    limit = (15 if world.size == 5 else 21) * 10**6
    unknown = len(world.runs) - len(prices)
    if sum(prices) > limit:
        return "met"
    return "not met" if sum(prices) + unknown * max(prices) <= limit else "unmeasured"


def check_rates(result: Result, world: Planted) -> None:
    for moment in world.moments:
        others = [m for m in world.moments if m.task == moment.task and m.name != moment.name]
        wanted = []
        for move in ("keep", "clear"):
            seen = [rate for m in others if (rate := rates(m, "a")[move]) is not None]
            wanted.append(sum(seen, Fraction(0)) / len(seen) if seen else None)
        wanted.append(rates(moment, "a")["restart"])
        found = rates_of_others(world.moments, moment.name)
        if None in wanted:
            good = found is None
        else:
            pairs = zip(found or (), wanted, strict=True) if found else ()
            good = found is not None and all(abs(a - float(b or 0)) < 1e-9 for a, b in pairs)
        result.require("verdict.rates", "base_rates_come_from_other_moments", good, found)


def check_final(result: Result, states: tuple[str, ...], line: str) -> None:
    met = [str(place) for place, state in enumerate(states, 1) if state == "met"]
    open_ones = [str(place) for place, state in enumerate(states, 1) if state == "unmeasured"]
    wanted = f"VERDICT: stop (criteria {', '.join(met)})" if met else "VERDICT: go"
    wanted = "VERDICT: none" if open_ones and not met else wanted
    result.require("verdict", "the_final_line", line.startswith(wanted), (line, states))


def flat(cells: list[tuple[str, dict[str, int]]]) -> list[Moment]:
    moments = []
    for place, (task, passed) in enumerate(cells):
        counts: Counts = {move: (passed.get(move, 10), 20) for move in MOVES}
        moments.append(Moment(f"m{place}", task, counts, counts))
    return moments


def check_edges(result: Result) -> None:
    def require(invariant: str, found: Criterion, state: str) -> None:
        result.require("verdict.edges", invariant, found.state == state, found.text)

    for passed, state in ((11, "met"), (12, "not met")):
        picks = {f"m{n}": "keep" if n % 2 else "clear" for n in range(4)}
        moments = flat([(f"t{n}", {picks[f"m{n}"]: passed}) for n in range(4)])
        require("a_gain_of_exactly_5_points", main_gain(moments, picks), state)
    for gap, state in ((3, "met"), (4, "not met")):
        opus = {f"m{n}": "clear" for n in range(5)}
        moments = flat([(f"t{n}", {"clear": 10 + (n < gap)}) for n in range(5)])
        rules = {"rule": dict.fromkeys(opus, "keep")}
        require("a_gap_of_exactly_3_points", rule_gap(moments, opus, rules), state)
    for passed, state in ((13, "met"), (14, "not met")):
        cells = [(f"t{n}", {"keep": passed} if n % 4 == 0 else {}) for n in range(20)]
        cells = [(f"t{n // 4}", counts) for n, (_, counts) in enumerate(cells)]
        found = clear_wins(flat(cells), Design(5, {}, {}))
        require("a_win_of_15_points", found, state)
    for size, parts, limit in ((5, 4, 4), (8, 3, 5)):
        for wins, state in ((limit - 1, "met"), (limit, "not met")):
            places = [(task, part) for task in range(size) for part in range(parts)]
            cells = [(f"t{t}", {"keep": 20} if t < wins and p == 0 else {}) for t, p in places]
            require("the_limit_of_wins", clear_wins(flat(cells), Design(size, {}, {})), state)
        for more, state in ((0, "not met"), (100, "met")):
            tokens = (150_000_000 if size == 5 else 210_000_000) + more
            row = {"input_tokens": tokens, "cache_tokens": 0, "output_tokens": 0}
            require("the_limit_of_cost", total_cost([row], size), state)


def verdict_world(result: Result) -> None:
    check_edges(result)
    rng = random.Random(f"midgame-verdict/{result.seed}")
    seen = []
    for _ in range(WORLDS):
        world = Planted(rng)
        fifth = "met" if world.band < 5 else "not met"
        wanted = (true_first(world), true_second(world), true_third(world), true_fourth(world))
        wanted = (*wanted, fifth)
        screen = (world.screen_tasks, world.screen)
        supervisors = {"opus": world.opus}
        found = decide(world.design, world.moments, supervisors, world.rules, screen, world.runs)
        for item, state in zip(found, wanted, strict=True):
            step = f"verdict.criterion{item.number}"
            result.require(step, "the_true_answer", item.state == state, (state, item.text))
        check_final(result, wanted, final_line(found))
        check_rates(result, world)
        seen.append([item.state for item in found])
    for states in ((0, 0, 0, 0, 0), (0, 2, 0, 0, 0), (1, 2, 0, 0, 0)):
        named = [STATES[state] for state in states]
        line = final_line([Criterion(place, name, "") for place, name in enumerate(named, 1)])
        check_final(result, tuple(named), line)
    result.scenarios += WORLDS
    result.events.append(seen)

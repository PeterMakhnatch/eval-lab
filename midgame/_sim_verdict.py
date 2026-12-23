import random
from dataclasses import dataclass
from fractions import Fraction

from midgame._sim_fakes import Result
from midgame.criteria import (
    Criterion,
    clear_wins,
    final_line,
    main_gain,
    rule_gap,
    total_cost,
)
from midgame.moments import DESIGNS, Design, Moment, rates_of_others
from midgame.rules import RULES
from midgame.runs import ROW_KEYS
from midgame.supervisor_verdict import decide, known_gains, task_sums
from midgame.verdict import MOVES, Counts, gains

WORLDS = 40
FILLS = 10
STATES = ("not met", "met", "unmeasured")
Rates = dict[str, Fraction | None]


class Planted:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.size = rng.choice((5, 8))
        self.lost = rng.choice((0.0, 0.01, 0.03, 0.1))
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
        kind = rng.choice(("keep", "clear", "clear", "even"))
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


@dataclass
class Whole:
    size: int
    tasks: dict[str, list[str]]
    cells: dict[tuple[str, str, str], Fraction]
    opus: dict[str, str]
    rules: dict[str, dict[str, str]]


def fill(world: Planted, turn: int) -> Whole:
    rng, shared = world.rng, {}
    values = (
        [Fraction(0)],
        [Fraction(1)],
        [Fraction(0), Fraction(1)],
        [Fraction(n, 8) for n in range(9)],
    )

    def value() -> Fraction:
        return rng.choice(values[min(turn, 2) if turn < 6 else 3])

    whole = Whole(world.size, {}, {}, {}, world.rules)
    for moment in world.moments:
        whole.tasks.setdefault(moment.task, []).append(moment.name)
        whole.opus[moment.name] = world.opus.get(moment.name) or rng.choice(MOVES)
        for batch in "ab":
            for move, rate in rates(moment, batch).items():
                place = (moment.task if move == "restart" else moment.name, batch, move)
                if rate is None and place not in shared:
                    shared[place] = value()
                whole.cells[moment.name, batch, move] = shared[place] if rate is None else rate
    return whole


def total(whole: Whole, names: list[str], batch: str, picks: dict[str, str] | str) -> Fraction:
    moves = [picks if isinstance(picks, str) else picks[name] for name in names]
    cells = [whole.cells[name, batch, move] for name, move in zip(names, moves, strict=True)]
    return sum(cells, Fraction(0)) / len(cells)


def top_move(whole: Whole, names: list[str], batch: str) -> str:
    return max(MOVES, key=lambda move: (total(whole, names, batch, move), -MOVES.index(move)))


def ahead(whole: Whole, names: list[str]) -> Fraction:
    best = max(total(whole, names, "b", move) for move in MOVES)
    return total(whole, names, "b", whole.opus) - best


def plain_first(whole: Whole) -> bool:
    names = [name for mine in whole.tasks.values() for name in mine]
    best = top_move(whole, names, "b")
    gains = {
        task: total(whole, mine, "b", whole.opus) - total(whole, mine, "b", best)
        for task, mine in whole.tasks.items()
    }
    largest = min(gains, key=lambda task: (-gains[task], task))
    rest = [name for name in names if name not in whole.tasks[largest]]
    return ahead(whole, names) < Fraction(1, 20) or ahead(whole, rest) <= 0


def plain_second(whole: Whole) -> bool:
    names = [name for mine in whole.tasks.values() for name in mine]
    ranked = sorted((-total(whole, names, "a", picks), rule) for rule, picks in whole.rules.items())
    rule = whole.rules[ranked[0][1]]
    gap = total(whole, names, "b", whole.opus) - total(whole, names, "b", rule)
    return gap <= Fraction(3, 100)


def plain_wins(whole: Whole) -> int:
    count = 0
    for mine in whole.tasks.values():
        best = {batch: top_move(whole, mine, batch) for batch in "ab"}
        for name in mine:
            won = [
                {
                    move
                    for move in MOVES
                    if move != best[batch]
                    and whole.cells[name, batch, move] - whole.cells[name, batch, best[batch]]
                    >= Fraction(3, 20)
                }
                for batch in "ab"
            ]
            count += bool(won[0] & won[1])
    return count


def check_three(result: Result, world: Planted, found: list[Criterion]) -> None:
    unknown = any(
        None in rates(moment, batch).values() for moment in world.moments for batch in "ab"
    )
    unknown = unknown or len(world.opus) < len(world.moments)
    gone = (20 if world.size == 5 else 24) - len(world.moments)
    limit = 4 if world.size == 5 else 5
    for turn in range(FILLS if unknown else 1):
        whole = fill(world, turn)
        count = plain_wins(whole)
        least, most = count < limit, count + gone < limit
        truths = (plain_first(whole), plain_second(whole), most if most == least else None)
        for item, truth in zip(found, truths, strict=False):
            wanted = {True: "met", False: "not met", None: "unmeasured"}[truth]
            open_one = item.state == "unmeasured" and (unknown or truth is None)
            good = item.state == wanted or open_one
            step = f"verdict.criterion{item.number}"
            result.require(step, "no_possible_value_changes_it", good, (wanted, item.text))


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
    likely = sum(prices) + unknown * max(prices)
    return "not met" if not unknown or likely < Fraction(8, 10) * limit else "unmeasured"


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


def check_table(result: Result, world: Planted) -> None:
    def hide(counts: Counts) -> Counts:
        return {**counts, "clear": (0, 5)}

    moments, picks = world.moments, {m.name: "keep" for m in world.moments} | world.opus
    got = known_gains(task_sums(moments, picks))
    other = [
        Moment(m.name, m.task, hide(m.a) if n % 2 else m.a, m.b) for n, m in enumerate(moments)
    ]
    late = known_gains(task_sums(other, picks))
    good = got is not None and late is not None and got[:2] == late[:2]
    result.require("verdict.table", "batch_a_never_changes_batch_b", good, (got, late))
    cells = [[m.rate(batch, move) for batch in "ba" for move in MOVES] for m in moments]
    chosen = [m.rate("b", picks[m.name]) for m in moments]
    rows = [(*row, pick, 1.0) for row, pick in zip(cells, chosen, strict=True)]
    if not any(None in row for row in rows):
        plain = gains([tuple(float(value or 0) for value in row) for row in rows])
        wanted = [plain[key] for key in ("chosen", "over_best_fixed", "over_fixed_from_a")]
        good = got is not None and all(abs(a - b) < 1e-9 for a, b in zip(got, wanted, strict=True))
        result.require("verdict.table", "whole_data_gives_the_plain_numbers", good, (got, wanted))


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
    for passed, state in ((12, "met"), (13, "not met")):
        cells = [(f"t{n // 4}", {"clear": 0 if n % 4 else passed}) for n in range(20)]
        require("a_win_of_15_points", clear_wins(flat(cells), Design(5, {}, {})), state)
    for size, parts, limit in ((5, 4, 4), (8, 3, 5)):
        for wins, state in ((limit - 1, "met"), (limit, "not met")):
            places = [(task, part) for task in range(size) for part in range(parts)]
            cells = [(f"t{t}", {"clear": 20 if t < wins and p == 0 else 0}) for t, p in places]
            require("the_limit_of_wins", clear_wins(flat(cells), Design(size, {}, {})), state)
        for more, state in ((0, "not met"), (100, "met")):
            tokens = (150_000_000 if size == 5 else 210_000_000) + more
            row = {"input_tokens": tokens, "cache_tokens": 0, "output_tokens": 0}
            require("the_limit_of_cost", total_cost([row], size), state)


def table_of(cells: list[list[list[int]]]) -> list[Moment]:
    moments = []
    for task, (keep_a, clear_a, keep_b, clear_b) in enumerate(cells):
        for part, row in enumerate(zip(keep_a, clear_a, keep_b, clear_b, strict=True)):
            pairs = [(n, 8) if n >= 0 else (-n - 1, 5) for n in row]
            a: Counts = {"keep": pairs[0], "clear": pairs[1], "restart": (0, 16)}
            b: Counts = {"keep": pairs[2], "clear": pairs[3], "restart": (0, 16)}
            moments.append(Moment(f"m{task}-{part}", f"t{task}", a, b))
    return moments


def check_missing(result: Result) -> None:
    def require(invariant: str, found: Criterion, state: str) -> None:
        result.require("verdict.missing", invariant, found.state == state, found.text)

    five = Design(5, {}, {})
    self_win = [[8, 4, 4, 4], [2] * 4, [8, 4, 4, 4], [2] * 4]
    require("a_move_never_beats_itself", clear_wins(table_of([self_win] * 5), five), "met")
    lost = [[6, 3, 3, 8], [4, 5, 5, 0], [6, 2, 2, 1], [4, 4, 4, -2]]
    win = [[4] * 4, [8, 0, 0, 0], [4] * 4, [8, 0, 0, 0]]
    none = [[4] * 4, [4] * 4, [4] * 4, [4] * 4]
    require(
        "batch_b_never_changes_a", clear_wins(table_of([lost, win, win, none, none]), five), "met"
    )
    require("a_sure_limit", clear_wins(table_of([win] * 4 + [none]), five), "not met")
    open_win = [[4] * 4, [-1, 0, 0, 0], [4] * 4, [8, 0, 0, 0]]
    open_table = table_of([win, win, win, open_win, none])
    require("an_open_win_decides", clear_wins(open_table, five), "unmeasured")
    row = [[4] * 4, [6, 2, 2, 2], [4] * 4, [6, 2, 2, 2]]
    last = [[4] * 4, [2] * 4, [4] * 4, [2, 2, 2, -2]]
    moments = table_of([row, row, row, row, last])
    picks = {m.name: "clear" if m.b["clear"] == (6, 8) else "keep" for m in moments}
    picks["m4-3"] = "restart"
    rules = {"rule": {m.name: "keep" for m in moments}}
    require("a_known_pick_stays", main_gain(moments, picks), "met")
    require("a_known_pick_stays_2", rule_gap(moments, picks, rules), "met")
    whole = table_of([row, row, row, row, [last[0], last[1], last[2], [2] * 4]])
    few = {name: move for name, move in picks.items() if name != "m4-3"}
    require("a_missing_answer_decides", main_gain(whole, few), "unmeasured")
    few["m4-3"] = "keep"
    require("a_good_gain", main_gain(whole, few), "not met")
    unknown = table_of(
        [[[4] * 4, [4] * 4, [4] * 4, [4] * 4], [[-1] * 4, [4] * 4, [4] * 4, [4] * 4]]
    )
    named = {m.name: "keep" for m in unknown}
    two = {"early": {**named, "m0-0": "restart"}, "later": named}
    require("a_rule_that_is_surely_better", rule_gap(unknown, named, two), "met")


def verdict_world(result: Result) -> None:
    check_edges(result)
    check_missing(result)
    rng = random.Random(f"midgame-verdict/{result.seed}")
    seen = []
    for _ in range(WORLDS):
        world = Planted(rng)
        fifth = "met" if world.band < 5 else "not met"
        screen = (world.screen_tasks, world.screen)
        supervisors = {"opus": world.opus}
        found = decide(world.design, world.moments, supervisors, world.rules, screen, world.runs)
        check_three(result, world, found)
        for item, state in zip(found[3:], (true_fourth(world), fifth), strict=True):
            step = f"verdict.criterion{item.number}"
            result.require(step, "the_true_answer", item.state == state, (state, item.text))
        check_table(result, world)
        wanted = tuple(item.state for item in found)
        check_final(result, wanted, final_line(found))
        check_rates(result, world)
        seen.append([item.state for item in found])
    for states in ((0, 0, 0, 0, 0), (0, 2, 0, 0, 0), (1, 2, 0, 0, 0)):
        named = [STATES[state] for state in states]
        line = final_line([Criterion(place, name, "") for place, name in enumerate(named, 1)])
        check_final(result, tuple(named), line)
    result.scenarios += WORLDS
    result.events.append(seen)

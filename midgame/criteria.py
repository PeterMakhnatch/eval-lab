from dataclasses import dataclass
from fractions import Fraction

from midgame.bounds import (
    ZERO,
    Picks,
    Span,
    gain_span,
    largest_tasks,
    lead_span,
    mean_lead,
    possible_fixed,
    possible_rules,
    score_span,
)
from midgame.moments import Design, Moment
from midgame.runs import band_limits, in_band, next_job
from midgame.verdict import MOVES

GAIN_MIN = Fraction(5, 100)
RULE_MARGIN = Fraction(3, 100)
WIN_MARGIN = Fraction(15, 100)
WINS_MIN = {5: 4, 8: 5}
UNITS = 100_000_000
COST_MAX = {5: 15 * UNITS, 8: 21 * UNITS}
COST_SURE = Fraction(80, 100)
PRICES = {"input": 10, "cache": 1, "output": 50}
MET, NOT_MET, UNMEASURED = "met", "not met", "unmeasured"


@dataclass(frozen=True)
class Criterion:
    number: int
    state: str
    text: str


def points(span: Span) -> str:
    low, high = (100 * value for value in span)
    return f"{low:+.1f}" if high == low else f"{low:+.1f} to {high:+.1f}"


def share(span: Span) -> str:
    low, high = span
    return f"{low:.1%}" if high == low else f"{low:.1%} to {high:.1%}"


def state_of(surely: bool, surely_not: bool) -> str:
    assert not (surely and surely_not)
    return MET if surely else NOT_MET if surely_not else UNMEASURED


def main_gain(moments: list[Moment], picks: Picks) -> Criterion:
    if len({moment.task for moment in moments}) < 2:
        return Criterion(1, UNMEASURED, "fewer than 2 tasks have moments")
    low, high = gain_span(moments, "b", picks)
    rests, sure = largest_tasks(moments, "b", picks)
    small = high < GAIN_MIN
    gone = all(most <= 0 for _, most in rests.values()) or any(rests[t][1] <= 0 for t in sure)
    good = low >= GAIN_MIN and all(least > 0 for least, _ in rests.values())
    parts = [f"without {task} {points(span)}" for task, span in rests.items()]
    text = (
        f"Opus gains {points((low, high))} points over the best fixed move of batch B"
        f" ({' or '.join(possible_fixed(moments, 'b'))}; limit 5.0); {' or '.join(parts)}"
        f" (must be above 0); {len(moments)} moments"
    )
    return Criterion(1, state_of(small or gone, good), text)


def rule_gap(moments: list[Moment], picks: Picks, rules: dict[str, Picks]) -> Criterion:
    if not moments:
        return Criterion(2, UNMEASURED, "there is no moment")
    first = {name: score_span(moments, "a", rules[name]) for name in rules}
    gaps = {
        name: mean_lead(moments, "b", picks, rules[name])
        for name in possible_rules(moments, "a", rules)
    }
    near = all(high <= RULE_MARGIN for _, high in gaps.values())
    far = all(low > RULE_MARGIN for low, _ in gaps.values())
    parts = [
        f"{name} (batch A {share(first[name])}, batch B {share(score_span(moments, 'b', rules[name]))},"
        f" Opus ahead by {points(gap)} points)"
        for name, gap in gaps.items()
    ]
    text = (
        f"Opus has {share(score_span(moments, 'b', picks))} in batch B; best rule of batch A:"
        f" {' or '.join(parts)}; limit 3.0; {len(moments)} moments"
    )
    return Criterion(2, state_of(near, far), text)


def wins(moment: Moment, move: str, best: dict[str, list[str]]) -> tuple[bool, bool]:
    surely = possibly = True
    for batch in "ab":
        leads = [
            ZERO if move == fixed else lead_span(moment, batch, move, fixed)
            for fixed in best[batch]
        ]
        surely = surely and all(low >= WIN_MARGIN for low, _ in leads)
        possibly = possibly and any(high >= WIN_MARGIN for _, high in leads)
    assert possibly or not surely
    return surely, possibly


def clear_wins(moments: list[Moment], design: Design) -> Criterion:
    limit, missing = WINS_MIN.get(design.plan or 0), design.moments - len(moments)
    assert missing >= 0, "there are more moments than the plan has"
    sure, open_ones = [], []
    for task in sorted({moment.task for moment in moments}):
        mine = [moment for moment in moments if moment.task == task]
        best = {batch: possible_fixed(mine, batch) for batch in "ab"}
        for moment in mine:
            found = {move: wins(moment, move, best) for move in MOVES}
            named = [f"{moment.name} {move}" for move in MOVES if found[move][0]]
            sure += named[:1]
            if not named and any(possibly for _, possibly in found.values()):
                open_ones.append(moment.name)
    most = len(sure) + len(open_ones) + missing
    text = (
        f"{len(sure)} of {design.moments} moments have a move that wins by 15 points in both"
        f" batches (limit {limit}): {', '.join(sure) or 'none'}; open because of unmeasured"
        f" cells: {', '.join(open_ones) or 'none'}; moments of tasks that left: {missing}"
    )
    if limit is None:
        return Criterion(3, UNMEASURED, text)
    return Criterion(3, state_of(most < limit, len(sure) >= limit), text)


def price(row: dict) -> int | None:
    parts = [row[f"{name}_tokens"] for name in ("input", "cache", "output")]
    if None in parts:
        return None
    tokens, cached, output = parts
    assert 0 <= cached <= tokens and output >= 0, "the input tokens include the cache tokens"
    assert all(type(part) is int for part in parts), "a token count is a whole number"
    return (
        (tokens - cached) * PRICES["input"] + cached * PRICES["cache"] + output * PRICES["output"]
    )


def total_cost(rows: list[dict], plan: int | None) -> Criterion:
    prices = [price(row) for row in rows]
    known = [value for value in prices if value is not None]
    unknown, spent, limit = len(prices) - len(known), sum(known), COST_MAX.get(plan or 0)
    if unknown and not any(known):
        text = f"{unknown} of {len(rows)} runs have no token count and no run has a price"
        return Criterion(4, UNMEASURED, f"{text}: no estimate is possible")
    if limit is None:
        text = f"{spent / UNITS:.2f} USD-equivalent for {len(rows)} runs (limit None)"
        return Criterion(4, UNMEASURED, f"{text}; {unknown} runs have no token count")
    text = (
        f"{spent / UNITS:.2f} USD-equivalent for {len(rows)} runs (limit {limit // UNITS});"
        f" {unknown} runs have no token count"
    )
    total = spent + unknown * max(known, default=0)
    good = total < limit * COST_SURE if unknown else total <= limit
    if unknown:
        text += (
            f", with the highest known price for each of them {total / UNITS:.2f}"
            f" (below {limit * COST_SURE / UNITS:.1f} is sure)"
        )
    return Criterion(4, state_of(spent > limit, good), text)


def screen_result(tasks: tuple[str, ...], rows: list[dict], given: dict | None = None) -> Criterion:
    enough, least = band_limits(given)
    band, ended = in_band(tasks, rows), next_job(tasks, rows, enough) is None
    state = NOT_MET if len(band) >= least else MET if ended else UNMEASURED
    end = "ended" if ended else "is not finished"
    return Criterion(5, state, f"{len(band)} tasks in band (limit {least}), the screen {end}")


def final_line(criteria: list[Criterion], design: Design | None = None) -> str:
    assert [item.number for item in criteria] == [1, 2, 3, 4, 5]
    if design is not None and design.plan is None:
        return f"VERDICT: none, the frozen plan has no limits for the design {design.given}"
    named = {
        state: ", ".join(str(item.number) for item in criteria if item.state == state)
        for state in (MET, UNMEASURED)
    }
    if named[MET]:
        return f"VERDICT: stop (criteria {named[MET]})"
    if named[UNMEASURED]:
        return f"VERDICT: none, criteria {named[UNMEASURED]} are unmeasured"
    return "VERDICT: go (permits the larger test only)"

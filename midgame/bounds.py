from collections.abc import Callable
from fractions import Fraction

from midgame.moments import Moment, mean
from midgame.verdict import MOVES

Span = tuple[Fraction, Fraction]
Picks = dict[str, str]
ZERO: Span = (Fraction(0), Fraction(0))
ANY: Span = (Fraction(0), Fraction(1))


def rate_span(moment: Moment, batch: str, move: str) -> Span:
    rate = moment.rate(batch, move)
    return ANY if rate is None else (rate, rate)


def lead_span(moment: Moment, batch: str, pick: str | None, other: str | None) -> Span:
    leads = [ZERO] if pick is None or other is None or pick == other else []
    for mine in MOVES if pick is None else (pick,):
        for theirs in MOVES if other is None else (other,):
            if mine != theirs:
                (low, high), (least, most) = (
                    rate_span(moment, batch, move) for move in (mine, theirs)
                )
                leads.append((low - most, high - least))
    return min(low for low, _ in leads), max(high for _, high in leads)


def mean_span(spans: list[Span]) -> Span:
    return mean([low for low, _ in spans]), mean([high for _, high in spans])


def mean_lead(moments: list[Moment], batch: str, picks: Picks, others: Picks | str) -> Span:
    spans = []
    for moment in moments:
        other = others if isinstance(others, str) else others.get(moment.name)
        spans.append(lead_span(moment, batch, picks.get(moment.name), other))
    return mean_span(spans)


def gain_span(moments: list[Moment], batch: str, picks: Picks) -> Span:
    leads = [mean_lead(moments, batch, picks, move) for move in MOVES]
    return min(low for low, _ in leads), min(high for _, high in leads)


def score_span(moments: list[Moment], batch: str, picks: Picks) -> Span:
    spans = []
    for moment in moments:
        pick = picks.get(moment.name)
        mine = [rate_span(moment, batch, move) for move in ((pick,) if pick else MOVES)]
        spans.append((min(low for low, _ in mine), max(high for _, high in mine)))
    return mean_span(spans)


def possible_best(names: list[str], lead: Callable[[str, str], Span]) -> list[str]:
    found = []
    for place, name in enumerate(names):
        earlier = any(lead(other, name)[0] >= 0 for other in names[:place])
        later = any(lead(other, name)[0] > 0 for other in names[place + 1 :])
        if not earlier and not later:
            found.append(name)
    assert found, "at least 1 name can be the best"
    return found


def possible_fixed(moments: list[Moment], batch: str) -> list[str]:
    def lead(move: str, other: str) -> Span:
        return mean_lead(moments, batch, {moment.name: move for moment in moments}, other)

    return possible_best(list(MOVES), lead)


def possible_rules(moments: list[Moment], batch: str, rules: dict[str, Picks]) -> list[str]:
    def lead(rule: str, other: str) -> Span:
        return mean_lead(moments, batch, rules[rule], rules[other])

    return possible_best(sorted(rules), lead)


def largest_tasks(
    moments: list[Moment], batch: str, picks: Picks
) -> tuple[dict[str, Span], set[str]]:
    tasks = {
        task: [moment for moment in moments if moment.task == task]
        for task in sorted({moment.task for moment in moments})
    }
    possible, sure = set(), set(tasks)
    for best in possible_fixed(moments, batch):
        spans = {task: mean_lead(mine, batch, picks, best) for task, mine in tasks.items()}
        most_low = max(low for low, _ in spans.values())
        possible |= {task for task, (_, high) in spans.items() if high >= most_low}
        for task, (low, _) in spans.items():
            if any(high > low for other, (_, high) in spans.items() if other != task):
                sure.discard(task)
    assert possible and sure <= possible
    rests = {
        task: gain_span([moment for moment in moments if moment.task != task], batch, picks)
        for task in sorted(possible)
    }
    return rests, sure

import argparse
import random
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from midgame.moments import Design, Moment, load_moments, read_design
from midgame.runs import IN_BAND_GO, check_rows, in_band, next_job, read_screen
from midgame.supervise import MODELS, RATES_TAG
from midgame.verdict import (
    DRAWS,
    MOVES,
    ROUNDING,
    at_least,
    gains,
    limits,
    mean,
    read_answers,
    read_histories,
    read_rows,
    rule_picks,
)

SEED = "midgame-supervisor-test-1/interval"
MAIN = "opus"
GAIN_MIN = 0.05
RULE_MARGIN = 0.03
WIN_MARGIN = 0.15
WINS_MIN = {5: 4, 8: 5}
COST_MAX = {5: 15.0, 8: 21.0}
PRICES = {"input": 0.10, "cache": 0.01, "output": 0.50}
MET, NOT_MET, UNMEASURED = "met", "not met", "unmeasured"
Picks = dict[str, str]


@dataclass(frozen=True)
class Criterion:
    number: int
    state: str
    text: str


def complete(moments: list[Moment], batches: str) -> list[Moment]:
    return [m for m in moments if not any(m.unmeasured(batch) for batch in batches)]


def score(moments: list[Moment], picks: Picks, batch: str) -> float:
    return mean([moment.sure(batch, picks[moment.name]) for moment in moments])


def fixed_scores(moments: list[Moment], batch: str) -> dict[str, float]:
    return {move: mean([moment.sure(batch, move) for moment in moments]) for move in MOVES}


def first_best(scores: dict[str, float]) -> str:
    top = max(scores.values())
    return next(name for name in scores if at_least(scores[name], top))


def gain_over_fixed(moments: list[Moment], picks: Picks) -> tuple[float, str]:
    fixed = fixed_scores(moments, "b")
    best = first_best(fixed)
    return score(moments, picks, "b") - fixed[best], best


def scored(moments: list[Moment], picks: Picks) -> list[Moment]:
    return [moment for moment in complete(moments, "b") if moment.name in picks]


def main_gain(moments: list[Moment], picks: Picks) -> Criterion:
    used = scored(moments, picks)
    tasks = sorted({moment.task for moment in used})
    if len(tasks) < 2:
        return Criterion(1, UNMEASURED, f"only {len(tasks)} tasks have scored moments")
    gain, best = gain_over_fixed(used, picks)
    by_task = {
        task: mean([m.sure("b", picks[m.name]) - m.sure("b", best) for m in used if m.task == task])
        for task in tasks
    }
    largest = first_best(by_task)
    rest, other = gain_over_fixed([m for m in used if m.task != largest], picks)
    met = not at_least(gain, GAIN_MIN) or rest <= ROUNDING
    text = (
        f"Opus gains {100 * gain:+.1f} points over always {best} in batch B (limit 5.0);"
        f" without {largest} {100 * rest:+.1f} over always {other} (must be above 0);"
        f" {len(used)} moments"
    )
    return Criterion(1, MET if met else NOT_MET, text)


def best_rule(moments: list[Moment], rules: dict[str, Picks]) -> tuple[str, float] | None:
    used = complete(moments, "a")
    if not used:
        return None
    scores = {name: score(used, rules[name], "a") for name in sorted(rules)}
    name = first_best(scores)
    return name, scores[name]


def rule_gap(moments: list[Moment], picks: Picks, rules: dict[str, Picks]) -> Criterion:
    used, found = scored(moments, picks), best_rule(moments, rules)
    if not used or found is None:
        return Criterion(2, UNMEASURED, "no moment is measured")
    name, first = found
    opus, rule = score(used, picks, "b"), score(used, rules[name], "b")
    met = opus - rule <= RULE_MARGIN + ROUNDING
    text = (
        f"best rule in batch A is {name} ({first:.1%}); in batch B Opus has {opus:.1%},"
        f" the rule {rule:.1%}, difference {100 * (opus - rule):+.1f} points (limit 3.0);"
        f" {len(used)} moments"
    )
    return Criterion(2, MET if met else NOT_MET, text)


def winners(moments: list[Moment]) -> dict[str, str]:
    used, found = complete(moments, "ab"), {}
    for task in sorted({moment.task for moment in used}):
        mine = [moment for moment in used if moment.task == task]
        best = {batch: max(fixed_scores(mine, batch).values()) for batch in "ab"}
        for moment in mine:
            for move in MOVES:
                lead = [moment.sure(batch, move) - best[batch] for batch in "ab"]
                if all(at_least(value, WIN_MARGIN) for value in lead):
                    found[moment.name] = move
    return found


def clear_wins(moments: list[Moment], design: Design) -> Criterion:
    wins, limit = winners(moments), WINS_MIN[design.tasks]
    unknown = design.moments - len(complete(moments, "ab"))
    assert unknown >= 0, "there are more moments than the plan has"
    state = NOT_MET if len(wins) >= limit else UNMEASURED
    state = MET if len(wins) + unknown < limit else state
    names = ", ".join(f"{name} {move}" for name, move in wins.items()) or "none"
    text = (
        f"{len(wins)} of {design.moments} moments have a move that wins by 15 points in both"
        f" batches (limit {limit}), {unknown} moments unmeasured: {names}"
    )
    return Criterion(3, state, text)


def price(row: dict) -> float | None:
    parts = [row[f"{name}_tokens"] for name in ("input", "cache", "output")]
    if None in parts:
        return None
    tokens, cached, output = parts
    assert 0 <= cached <= tokens and output >= 0, "the input tokens include the cache tokens"
    return (
        (tokens - cached) * PRICES["input"] + cached * PRICES["cache"] + output * PRICES["output"]
    ) / 1e6


def total_cost(rows: list[dict], design_tasks: int) -> Criterion:
    prices = [price(row) for row in rows]
    known = [value for value in prices if value is not None]
    unknown = len(prices) - len(known)
    spent, limit = sum(known), COST_MAX[design_tasks]
    most = spent + unknown * max(known, default=limit)
    state = NOT_MET if most <= limit + ROUNDING else UNMEASURED
    state = MET if spent > limit + ROUNDING else state
    text = (
        f"{spent:.2f} USD-equivalent for {len(rows)} runs (limit {limit:.0f}); {unknown} runs have"
        f" no token count, with the highest price for each of them {most:.2f}"
    )
    return Criterion(4, state, text)


def screen_result(tasks: tuple[str, ...], rows: list[dict]) -> Criterion:
    band, ended = in_band(tasks, rows), next_job(tasks, rows) is None
    state = NOT_MET if len(band) >= IN_BAND_GO else MET if ended else UNMEASURED
    end = "ended" if ended else "is not finished"
    return Criterion(5, state, f"{len(band)} tasks in band (limit {IN_BAND_GO}), the screen {end}")


def final_line(criteria: list[Criterion]) -> str:
    assert [item.number for item in criteria] == [1, 2, 3, 4, 5]
    named = {
        state: ", ".join(str(item.number) for item in criteria if item.state == state)
        for state in (MET, UNMEASURED)
    }
    if named[MET]:
        return f"VERDICT: stop (criteria {named[MET]})"
    if named[UNMEASURED]:
        return f"VERDICT: none, criteria {named[UNMEASURED]} are unmeasured"
    return "VERDICT: go (permits the larger test only)"


def task_vectors(moments: list[Moment], picks: Picks) -> list[tuple[float, ...]]:
    groups = defaultdict(list)
    for moment in moments:
        rates = [moment.sure(batch, move) for batch in "ba" for move in MOVES]
        groups[moment.task].append((*rates, moment.sure("b", picks[moment.name]), 1.0))
    return [tuple(map(sum, zip(*rows, strict=True))) for _, rows in sorted(groups.items())]


def show_row(name: str, moments: list[Moment], picks: Picks) -> None:
    used = [moment for moment in complete(moments, "ab") if moment.name in picks]
    if not used:
        print(f"{name:24} {0:>7}  no measured moment")
        return
    rng, sums = random.Random(SEED), task_vectors(used, picks)
    draws = [gains(rng.choices(sums, k=len(sums))) for _ in range(DRAWS)]
    got, cells = gains(sums), []
    for key in ("over_best_fixed", "over_fixed_from_a"):
        low, high = limits([draw[key] for draw in draws])
        cells.append(f"{100 * got[key]:+6.1f} ({100 * low:+.1f} to {100 * high:+.1f})")
    count = dict(Counter(picks[moment.name] for moment in used))
    print(f"{name:24} {len(used):>7} {got['chosen']:>7.1%} {cells[0]:>25} {cells[1]:>25}  {count}")


def read_picks(folder: Path) -> Picks:
    answers = read_answers(folder)
    model = MODELS.get(folder.name.removesuffix(RATES_TAG))
    for name, answer in answers.items():
        if model is not None and answer.get("model") != model:
            raise ValueError(f"{folder.name}/{name}: {answer.get('model')} answered, not {model}")
    return {name: answer["choice"] for name, answer in answers.items()}


def show_table(
    moments: list[Moment], supervisors: dict[str, Picks], rules: dict[str, Picks]
) -> None:
    both = complete(moments, "ab")
    fixed = {f"always {move}": {m.name: move for m in moments} for move in MOVES}
    chosen = {m.name: first_best({move: m.sure("a", move) for move in MOVES}) for m in both}
    print(
        f"{'batch B':24} {'moments':>7} {'score':>7} {'over best fixed of B':>25} {'over fixed best in A':>25}  picks"
    )
    for name, picks in {**supervisors, **rules, **fixed, "selected by batch A": chosen}.items():
        show_row(name, moments, picks)


def show_unmeasured(moments: list[Moment], supervisors: dict[str, Picks]) -> None:
    for moment in moments:
        cells = [text for batch in "ab" for text in moment.unmeasured(batch)]
        if cells:
            print(f"unmeasured: {moment.name}: {', '.join(cells)}")
        for name, picks in supervisors.items():
            if moment.name not in picks:
                print(f"unmeasured: {moment.name}: no answer of {name}")
    print(
        "An unmeasured moment is left out of the means of criteria 1 and 2 and of the table."
        " In criterion 3 it can still be a win: the state is unmeasured when it decides."
    )


def decide(
    design: Design,
    moments: list[Moment],
    supervisors: dict[str, Picks],
    rules: dict[str, Picks],
    screen: tuple[tuple[str, ...], list[dict]],
    runs: list[dict],
) -> list[Criterion]:
    opus = supervisors.get(MAIN, {})
    return [
        main_gain(moments, opus),
        rule_gap(moments, opus, rules),
        clear_wins(moments, design),
        total_cost([*screen[1], *runs], design.tasks),
        screen_result(*screen),
    ]


def show_end(criteria: list[Criterion]) -> None:
    for item in criteria:
        print(f"criterion {item.number}: {item.state}: {item.text}")
    print(final_line(criteria))


def report(args: argparse.Namespace) -> None:
    listed = args.allowlist.read_text(encoding="utf-8")
    screen = read_screen(listed, args.ledger.read_text(encoding="utf-8"))
    chosen = read_design(args.data)
    if not chosen.tasks_named:
        show_end(decide(chosen, [], {}, {}, screen, []))
        return
    design, moments = load_moments(args.data)
    folders = sorted(path for path in args.supervisors.iterdir() if path.is_dir())
    supervisors = {folder.name: read_picks(folder) for folder in folders}
    if MAIN not in supervisors:
        raise ValueError(f"{args.supervisors} has no folder {MAIN}")
    rules = rule_picks(read_histories(args.states, [moment.name for moment in moments]))
    exports = [args.data / f"export-{kind}.jsonl" for kind in ("pool", "final", "a", "b")]
    runs = [row for path in [*exports, *args.more_runs] for row in read_rows(path)]
    check_rows([*screen[1], *runs])
    for task, why in design.leaves.items():
        print(f"{task} leaves the test: {why}")
    print(f"validity gates: {len({m.task for m in moments})} tasks stay, {len(moments)} moments")
    show_unmeasured(moments, supervisors)
    show_table(moments, supervisors, rules)
    show_end(decide(design, moments, supervisors, rules, screen, runs))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.supervisor_verdict")
    parser.add_argument("data", type=Path, help="folder with tasks, draws, gates and exports")
    parser.add_argument("--allowlist", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, required=True, help="ledger of the screen")
    parser.add_argument("--supervisors", type=Path, required=True)
    parser.add_argument("--states", type=Path, required=True, help="moment states, for the rules")
    parser.add_argument("--more-runs", type=Path, nargs="+", default=[], help="more paid runs")
    try:
        report(parser.parse_args(argv))
    except (OSError, ValueError, KeyError) as error:
        print(f"supervisor_verdict: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

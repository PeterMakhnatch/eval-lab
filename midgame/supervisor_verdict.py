import argparse
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

from midgame.bounds import Picks
from midgame.criteria import (
    Criterion,
    clear_wins,
    final_line,
    main_gain,
    rule_gap,
    screen_result,
    total_cost,
)
from midgame.moments import Design, Moment, load_moments, read_design, read_export
from midgame.runs import check_rows, read_screen
from midgame.supervise import MODELS, RATES_TAG, saved_answer
from midgame.verdict import DRAWS, MOVES, limits, read_histories, read_rows, rule_picks

SEED = "midgame-supervisor-test-1/interval"
MAIN = "opus"
CELLS = (*(f"b {move}" for move in MOVES), *(f"a {move}" for move in MOVES), "pick")
Sums = dict[str, tuple[float, int]]


def task_sums(moments: list[Moment], picks: Picks) -> list[Sums]:
    groups: dict[str, dict[str, list[float]]] = defaultdict(lambda: {cell: [] for cell in CELLS})
    for moment in moments:
        cells = {f"{batch} {move}": moment.rate(batch, move) for batch in "ab" for move in MOVES}
        pick = picks.get(moment.name)
        cells["pick"] = None if pick is None else cells[f"b {pick}"]
        for cell, rate in cells.items():
            groups[moment.task][cell] += [] if rate is None else [rate]
    return [
        {cell: (sum(rates), len(rates)) for cell, rates in groups[task].items()}
        for task in sorted(groups)
    ]


def known_gains(sums: list[Sums]) -> tuple[float, float, float] | None:
    means = {}
    for cell in CELLS:
        total, size = (sum(part) for part in zip(*(task[cell] for task in sums), strict=True))
        means[cell] = total / size if size else None
    fixed = [(rate, move) for move in MOVES if (rate := means[f"b {move}"]) is not None]
    first = [(rate, move) for move in MOVES if (rate := means[f"a {move}"]) is not None]
    chosen = means["pick"]
    if chosen is None or not first:
        return None
    best = next(move for rate, move in first if rate == max(rate for rate, _ in first))
    later = means[f"b {best}"]
    if later is None:
        return None
    return chosen, chosen - max(rate for rate, _ in fixed), chosen - later


def show_row(name: str, moments: list[Moment], picks: Picks) -> None:
    rng, sums = random.Random(SEED), task_sums(moments, picks)
    got, known = known_gains(sums), sum(task["pick"][1] for task in sums)
    size = f"{known}/{len(moments)}"
    if got is None:
        print(f"{name:24} {size:>7}  no measured value")
        return
    drawn = (known_gains(rng.choices(sums, k=len(sums))) for _ in range(DRAWS))
    draws, cells = [draw for draw in drawn if draw is not None], []
    for part in (1, 2):
        low, high = limits([draw[part] for draw in draws])
        cells.append(f"{100 * got[part]:+6.1f} ({100 * low:+.1f} to {100 * high:+.1f})")
    count = dict(Counter(picks[moment.name] for moment in moments if moment.name in picks))
    print(f"{name:24} {size:>7} {got[0]:>7.1%} {cells[0]:>25} {cells[1]:>25}  {count}")


def read_picks(folder: Path) -> Picks:
    model, picks = MODELS.get(folder.name.removesuffix(RATES_TAG)), {}
    for path in sorted(folder.glob("*.json")):
        answer = saved_answer(path)
        if answer is None:
            print(f"no valid answer: {folder.name}/{path.name} is not a supervisor answer")
            continue
        if model is not None and answer.get("model") != model:
            raise ValueError(
                f"{folder.name}/{path.stem}: {answer.get('model')} answered, not {model}"
            )
        picks[path.stem] = answer["choice"]
    return picks


def first_choice(moment: Moment) -> str | None:
    rates = {move: rate for move in MOVES if (rate := moment.rate("a", move)) is not None}
    return max(rates, key=lambda move: rates[move]) if rates else None


def show_table(
    moments: list[Moment], supervisors: dict[str, Picks], rules: dict[str, Picks]
) -> None:
    fixed = {f"always {move}": {m.name: move for m in moments} for move in MOVES}
    chosen = {m.name: move for m in moments if (move := first_choice(m)) is not None}
    print(
        f"{'batch B':24} {'known':>7} {'score':>7} {'over best fixed of B':>25} {'over fixed best in A':>25}  picks"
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
        "No moment is left out of a criterion. An unmeasured cell counts as 0% to 100%, a missing"
        " answer as each of the 3 moves. The table uses the measured cells only; 'known' is the"
        " number of moments with a measured pick."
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
    more = [row for path in args.more_runs for row in read_rows(path)]
    chosen = read_design(args.data)
    if not chosen.tasks_named:
        check_rows([*screen[1], *more])
        show_end(decide(chosen, [], {}, {}, screen, more))
        return
    design, moments = load_moments(args.data)
    folders = sorted(path for path in args.supervisors.iterdir() if path.is_dir())
    supervisors = {folder.name: read_picks(folder) for folder in folders}
    if MAIN not in supervisors:
        raise ValueError(f"{args.supervisors} has no folder {MAIN}")
    rules = rule_picks(read_histories(args.states, [moment.name for moment in moments]))
    exports = [args.data / f"export-{kind}.jsonl" for kind in ("pool", "final", "a", "b")]
    runs = [*(row for path in exports for row in read_export(path)), *more]
    check_rows([*screen[1], *runs])
    for task, why in design.leaves.items():
        print(f"{task} leaves the test: {why}")
    print(f"validity gates: {len({m.task for m in moments})} tasks stay, {len(moments)} moments")
    show_unmeasured(moments, supervisors)
    if moments:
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

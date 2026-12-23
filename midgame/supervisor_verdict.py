import argparse
import sys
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
from midgame.scores import show_table
from midgame.supervise import MODELS, RATES_TAG, saved_answer
from midgame.verdict import read_histories, read_rows, rule_picks

MAIN = "opus"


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


def show_unmeasured(moments: list[Moment], supervisors: dict[str, Picks]) -> None:
    for moment in moments:
        cells = [text for batch in "ab" for text in moment.unmeasured(batch)]
        if cells:
            print(f"unmeasured: {moment.name}: {', '.join(cells)}")
        for name, picks in supervisors.items():
            if moment.name not in picks:
                print(f"unmeasured: {moment.name}: no answer of {name}")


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
    exports = [args.data / f"export-{kind}.jsonl" for kind in ("pool", "final", "a", "b")]
    chosen = read_design(args.data)
    for task, why in chosen.leaves.items():
        print(f"{task} leaves the test: {why}")
    if not chosen.names:
        absent = [path.name for path in exports if not path.exists()]
        paid = [row for path in exports if path.exists() for row in read_export(path)]
        check_rows([*screen[1], *paid, *more])
        print(f"no test task is left; exports that do not exist: {', '.join(absent) or 'none'}")
        show_end(decide(chosen, [], {}, {}, screen, [*paid, *more]))
        return
    design, moments = load_moments(args.data)
    assert moments, "a design with names has moments"
    folders = sorted(path for path in args.supervisors.iterdir() if path.is_dir())
    supervisors = {folder.name: read_picks(folder) for folder in folders}
    if MAIN not in supervisors:
        raise ValueError(f"{args.supervisors} has no folder {MAIN}")
    rules = rule_picks(read_histories(args.states, [moment.name for moment in moments]))
    runs = [*(row for path in exports for row in read_export(path)), *more]
    check_rows([*screen[1], *runs])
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

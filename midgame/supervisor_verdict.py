import argparse
import re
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
from midgame.export import scan
from midgame.moments import Design, Moment, load_moments, read_design, read_export
from midgame.runs import check_rows, parse
from midgame.scores import show_table
from midgame.screen_files import read_screen_files
from midgame.settings import RECORD_KEY, settings_of
from midgame.supervise import MODELS, RATES_TAG, saved_answer
from midgame.verdict import read_histories, read_rows, rule_picks

MAIN = "opus"
KINDS = ("pool", "final", "a", "b")
JOB_FILE = re.compile(rf"(st-({'|'.join(KINDS)})(?:-.+)?)\.json")


def read_picks(folder: Path) -> Picks:
    model, picks = MODELS.get(folder.name.removesuffix(RATES_TAG)), {}
    for path in [path for path in scan(folder) if path.suffix == ".json"]:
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
        total_cost([*screen[1], *runs], design.plan),
        screen_result(*screen, design.given),
    ]


def read_exports(data: Path) -> dict[str, list[dict]]:
    names = {path.name for path in scan(data)}
    jobs = [found for path in scan(data.parent) if (found := JOB_FILE.fullmatch(path.name))]
    tables = {}
    for kind in KINDS:
        path = data / f"export-{kind}.jsonl"
        rows = read_export(path) if path.name in names else []
        listed = {row["job"] for row in rows}
        lost = [job[1] for job in jobs if job[2] == kind and job[1] not in listed]
        half = {f"{path.name}.new", f"{path.name}.done", f"{path.name}.done.new"} & names
        if lost or half and not rows:
            raise ValueError(f"no finished export of {lost or sorted(half)}: run export {kind}")
        if rows:
            tables[kind] = rows
    return tables


def show_end(criteria: list[Criterion], design: Design) -> None:
    for item in criteria:
        print(f"criterion {item.number}: {item.state}: {item.text}")
    print(final_line(criteria, design))


def report(args: argparse.Namespace) -> None:
    screen = read_screen_files(args.allowlist, args.ledger)
    more = [row for path in args.more_runs for row in read_rows(path)]
    exports = read_exports(args.data)
    paid = [row for rows in exports.values() for row in rows]
    wanted = settings_of(parse(args.allowlist.read_text(encoding="utf-8")))
    if any(row.get(RECORD_KEY, {}) != wanted for row in paid):
        raise ValueError(f"an export has other settings than the allow-list: {wanted}")
    chosen = read_design(args.data)
    for task, why in chosen.leaves.items():
        print(f"{task} leaves the test: {why}")
    if not chosen.names:
        absent = [f"export-{kind}.jsonl" for kind in KINDS if kind not in exports]
        check_rows([*screen[1], *paid, *more])
        print(f"no test task is left; exports that do not exist: {', '.join(absent) or 'none'}")
        show_end(decide(chosen, [], {}, {}, screen, [*paid, *more]), chosen)
        return
    if len(exports) != len(KINDS):
        raise ValueError(f"not each export exists, only {', '.join(exports) or 'none'}")
    design, moments = load_moments(args.data)
    assert moments, "a design with names has moments"
    folders = [path for path in scan(args.supervisors) if path.is_dir()]
    supervisors = {folder.name: read_picks(folder) for folder in folders}
    if MAIN not in supervisors:
        raise ValueError(f"{args.supervisors} has no folder {MAIN}")
    rules = rule_picks(read_histories(args.states, [moment.name for moment in moments]))
    runs = [*paid, *more]
    check_rows([*screen[1], *runs])
    print(f"validity gates: {len({m.task for m in moments})} tasks stay, {len(moments)} moments")
    show_unmeasured(moments, supervisors)
    show_table(moments, supervisors, rules)
    show_end(decide(design, moments, supervisors, rules, screen, runs), design)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.supervisor_verdict")
    parser.add_argument("data", type=Path, help="supervisor-test, beside its job files")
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

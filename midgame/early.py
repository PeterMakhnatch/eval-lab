import argparse
import json
import random
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from midgame.early_signs import COMMAND_CHARS
from midgame.early_stats import (
    DRAWS_MAX,
    DRAWS_MIN,
    LEVEL,
    SIDE_MIN,
    Choice,
    Null,
    Run,
    Split,
    Table,
    build_table,
    choices_of,
    first_find,
    is_find,
    left_out_right,
    null_of,
    p_value,
)

RUNS_MIN = 12
SMALL_RUNS = 48
COMMANDS_MAX = 24
COMMANDS_DEFAULT = 8
DRAWS_DEFAULT = 2000
SEED_MAX = 2**64 - 1
LINES_MAX = 20_000
FILE_BYTES_MAX = 512 * 1024 * 1024
SAME_SHOWN = 5
FEW = "too few runs"
FIELDS = {
    "run": str,
    "task": str,
    "image": str,
    "record": bool,
    "exception": bool,
    "steps": int,
    "commands": list,
}
NEEDED = f"each line needs {', '.join(FIELDS)} and reward; run is a unique name of the run"


@dataclass(frozen=True)
class Cell:
    stratum: str
    with_passed: int
    with_runs: int
    without_passed: int
    without_runs: int
    direction: str


@dataclass(frozen=True)
class Row:
    index: int
    runs: int
    splits_tested: int
    state: str
    sign: str | None = None
    same_split: tuple[str, ...] = ()
    goes_with: str | None = None
    with_passed: int = 0
    with_runs: int = 0
    without_passed: int = 0
    without_runs: int = 0
    z: float = 0.0
    p_to_index: float | None = None
    p_search: float | None = None
    p_bound: float | None = None
    left_out_right: int | None = None
    left_out_base: int | None = None
    pooled: str | None = None
    strata: tuple[Cell, ...] = ()


@dataclass(frozen=True)
class Report:
    task: str
    runs: int
    graded: int
    passed: int
    verdict: str
    sentence: str
    method: str | None = None
    exact: bool | None = None
    left_out: str | None = None
    pass_rate: float | None = None
    first_index: int | None = None
    rows: tuple[Row, ...] = ()


def no_constant(name: str) -> None:
    raise ValueError(f"{name} is not a JSON value")


def parse_run(line: str, commands_max: int) -> Run:
    try:
        row = json.loads(line, parse_constant=no_constant)
    except RecursionError as error:
        raise ValueError("the JSON is too deep") from error
    if not isinstance(row, dict):
        raise ValueError("the line is not a JSON object")
    for name, kind in FIELDS.items():
        if name not in row:
            raise ValueError(f"the field {name} is missing; {NEEDED}")
        if type(row[name]) is not kind or row[name] == "":
            raise ValueError(f"the field {name} is not a correct {kind.__name__}")
    reward, steps, commands = row.get("reward", "not there"), row["steps"], row["commands"]
    if reward is not None and (type(reward) not in (int, float) or reward not in (0, 1)):
        raise ValueError(f"the reward is {reward!r}, not 1.0, 0.0 or null")
    if not all(type(command) is str for command in commands):
        raise ValueError(f"a command is not text (of each, {COMMAND_CHARS} characters are read)")
    if len(commands) > steps:
        raise ValueError(f"the run has {len(commands)} commands but {steps} steps")
    if len(commands) < min(steps, commands_max):
        text = f"the line has {len(commands)} of {steps} commands"
        raise ValueError(f"{text}; use --commands-max {max(1, len(commands))} or less")
    passed = None if reward is None or row["exception"] else reward == 1
    kept = tuple(commands[:commands_max])
    return Run(row["run"], row["task"], row["image"], row["record"], passed, kept)


def read_runs(path: Path, commands_max: int) -> list[Run]:
    assert 1 <= commands_max <= COMMANDS_MAX
    with path.open("rb") as file:
        data = file.read(FILE_BYTES_MAX + 1)
    if len(data) > FILE_BYTES_MAX:
        raise ValueError(f"{path} is larger than {FILE_BYTES_MAX} bytes")
    lines = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    if not 1 <= len(lines) <= LINES_MAX:
        raise ValueError(f"{path} has {len(lines)} lines, not 1 to {LINES_MAX}")
    runs, names = [], set()
    for number, line in enumerate(lines, 1):
        try:
            run = parse_run(line, commands_max)
            if run.name in names:
                raise ValueError(f"the run {run.name} is there 2 times; run is a unique name")
        except ValueError as error:
            raise ValueError(f"{path} line {number}: {error}") from error
        names.add(run.name)
        runs.append(run)
    assert len(runs) == len(names) == len(lines)
    return runs


def compared(gap: float, z: float) -> str:
    return "same" if gap * z > 0 else "opposite" if gap * z < 0 else "no difference"


def cells_of(table: Table, split: Split, z: float) -> tuple[Cell, ...]:
    cells, reach = [], table.reach[split.index - 1]
    for name, stratum in table.strata:
        having, lacking = split.mask & stratum, reach & stratum & ~split.mask
        a, n = (having & table.rewards).bit_count(), having.bit_count()
        b, m = (lacking & table.rewards).bit_count(), lacking.bit_count()
        enough = min(n, m) >= SIDE_MIN
        cells.append(Cell(name, a, n, b, m, compared(a * m - b * n, z) if enough else FEW))
    assert sum(cell.with_runs + cell.without_runs for cell in cells) == reach.bit_count()
    return tuple(cells)


def row_of(table: Table, choice: Choice) -> Row:
    index, z, split = choice.index, choice.z, choice.split
    reach, tested = table.reach[index - 1], len(table.splits[index - 1])
    runs = reach.bit_count()
    if not tested:
        return Row(index, runs, tested, "no split to test")
    if choice.p_search is None:
        return Row(index, runs, tested, "no comparison inside the strata")
    passed = (table.rewards & reach).bit_count()
    row = Row(
        index=index,
        runs=runs,
        splits_tested=tested,
        state="splits tested, zero association",
        p_to_index=choice.p_to_index,
        p_search=choice.p_search,
        p_bound=choice.p_bound,
        left_out_right=left_out_right(table, index),
        left_out_base=max(passed, runs - passed),
    )
    if split is None:
        return row
    cells = cells_of(table, split, z)
    a, n = sum(cell.with_passed for cell in cells), sum(cell.with_runs for cell in cells)
    b, m = sum(cell.without_passed for cell in cells), sum(cell.without_runs for cell in cells)
    return replace(
        row,
        state="association measured",
        sign=split.label,
        same_split=split.same,
        goes_with="pass" if z > 0 else "fail",
        with_passed=a,
        with_runs=n,
        without_passed=b,
        without_runs=m,
        z=z,
        pooled=compared(a * m - b * n, z),
        strata=cells,
    )


def sentence_of(row: Row) -> str:
    assert row.sign is not None and row.p_search is not None
    ready = [cell for cell in row.strata if cell.direction != FEW]
    same = sum(cell.direction == "same" for cell in ready)
    bound = "" if row.p_bound is None else f", upper 99% bound {row.p_bound:.4f}"
    text = (
        f"Earliest sign: at command {row.index}, '{row.sign}' goes with a {row.goes_with} inside"
        f" the strata: {row.with_passed} of {row.with_runs} runs with it pass,"
        f" {row.without_passed} of {row.without_runs} runs without it pass (p {row.p_search:.4f}{bound})."
        f" Same direction in {same} of {len(ready)} strata with enough runs."
    )
    if row.pooled == "same":
        return text
    pooled = "point the other way" if row.pooled == "opposite" else "show no difference"
    return f"{text} Attention: the pooled pass rates {pooled}; the strata differ."


def left_out_line(row: Row) -> str:
    assert row.left_out_right is not None and row.left_out_base is not None and row.runs
    right, base = row.left_out_right, row.left_out_base
    gain = "better than" if right > base else "not better than"
    return (
        f"Leave-one-out at command {row.index}: {right} of {row.runs} right"
        f" ({right / row.runs:.1%}), {gain} the base rate {base} of {row.runs}"
        f" ({base / row.runs:.1%}). All runs together chose this command index, so the accuracy"
        " can be too high."
    )


def absence_of(graded: int) -> str:
    if graded >= SMALL_RUNS:
        return "No early sign found."
    return (
        f"No early sign found. Limit: with only {graded} graded runs, only a very strong sign can"
        " pass the test. This is weak evidence that no sign exists."
    )


def method_of(null: Null, seed: int) -> str:
    least = p_value(int(null.exact), null)
    if null.exact:
        text = (
            f"exact, {null.count} placements. Each p is the share of all allowed placements of the"
            f" passes that give a sign at least as strong; it is never below {least:.4f}."
        )
        return text if least <= LEVEL else f"{text} So no find is possible here."
    return (
        f"{null.count} draws, seed {seed}. Each p is an estimate, (1 + draws with a sign at least"
        f" as strong) / {null.count + 1}; it is never below {least:.4f}. A find also needs the"
        f" upper 99% bound (exact binomial) of the share of such draws at or below {LEVEL}."
    )


def notes_of(commands_max: int, tasks: int, drawn: bool) -> list[str]:
    seed = [
        "Draws: fix the seed before you see the data. With 1 fixed seed the level holds on average"
        " over data sets, not for each possible pattern of signs."
    ]
    return [
        *(seed if drawn else ()),
        "p to k: corrected for all signs of commands 1 to k. p all: corrected for all signs of all"
        " commands; only p all can give a find.",
        "The test moves passes only between runs of the same stratum and the same number of"
        f" commands. All runs with {commands_max} or more commands are 1 class. A different"
        " --commands-max can change the result.",
        f"The level {LEVEL} applies to each task alone. Tasks tested: {tasks}. If no sign exists in"
        f" any task and the test is calibrated, {tasks} x {LEVEL} = {tasks * LEVEL:.2f} is the"
        " expected upper limit of the number of false finds.",
        "The test assumes that such runs are exchangeable. Runs that share an event (the same"
        " image fault, the same hour) can break this.",
    ]


def analyse(task: str, runs: list[Run], commands_max: int, draws: int, seed: int) -> Report:
    assert runs and all(run.task == task for run in runs)
    graded = sorted((run for run in runs if run.passed is not None), key=lambda run: run.name)
    passed = sum(bool(run.passed) for run in graded)
    if len(graded) < RUNS_MIN:
        text = f"Too few runs: {len(graded)} graded, {RUNS_MIN} needed."
        return Report(task, len(runs), len(graded), passed, "too few runs", text)
    table = build_table(graded, commands_max)
    null = null_of(table, draws, random.Random(f"midgame-early/{seed}/{task}"))
    choices = choices_of(table, null)
    rows, first = tuple(row_of(table, choice) for choice in choices), first_find(choices)
    assert passed == table.rewards.bit_count() and len(rows) == commands_max
    return Report(
        task=task,
        runs=len(runs),
        graded=table.size,
        passed=passed,
        verdict="early sign found" if first else "no early sign found",
        sentence=sentence_of(rows[first - 1]) if first else absence_of(table.size),
        method=method_of(null, seed),
        exact=null.exact,
        left_out=left_out_line(rows[first - 1]) if first else None,
        pass_rate=passed / table.size,
        first_index=first,
        rows=rows,
    )


def show_row(row: Row) -> str:
    head = f"{row.index:>7} {row.runs:>5} {row.splits_tested:>7}"
    if row.p_search is None:
        return f"{head}{'-':>10}{'-':>10}{'-':>9}{'-':>9}{'-':>9}{'-':>9}  {row.state}"
    having = f"{row.with_passed}/{row.with_runs}" if row.sign else "-"
    lacking = f"{row.without_passed}/{row.without_runs}" if row.sign else "-"
    more = f" [+{len(row.same_split)} same]" if row.same_split else ""
    more += "" if row.pooled in (None, "same") else f" [pooled rates: {row.pooled}]"
    return (
        f"{head} {having:>9} {lacking:>9} {row.p_to_index:>8.4f} {row.p_search:>8.4f}"
        f" {f'{row.left_out_right}/{row.runs}':>8} {f'{row.left_out_base}/{row.runs}':>8}"
        f"  {row.sign or row.state}{more}"
    )


def show(report: Report) -> list[str]:
    head = f"{report.task}: {report.graded} graded of {report.runs} runs"
    if not report.rows:
        return [head, f"  {report.sentence}"]
    rates = f"pass rate {report.pass_rate:.1%} ({report.passed}/{report.graded})"
    lines = [
        f"{head}, {rates}",
        f"  Method: {report.method}",
        f"{'command':>7} {'runs':>5} {'splits':>7} {'with':>9} {'without':>9}"
        f" {'p to k':>8} {'p all':>8} {'left-1':>8} {'base':>8}  best sign",
        *(show_row(row) for row in report.rows),
        f"  {report.sentence}",
    ]
    lines += [
        f"  Command {row.index}: p all {row.p_search:.4f} is low, but its upper 99% bound"
        f" {row.p_bound:.4f} is above {LEVEL}. This is not a find; use more draws."
        for row in report.rows
        if row.p_bound is not None and not is_find(row.p_search, row.p_bound)
    ]
    if report.first_index is not None:
        row = report.rows[report.first_index - 1]
        lines.append(f"  {report.left_out}")
        if row.same_split:
            lines.append(f"  The same runs have: {', '.join(row.same_split[:SAME_SHOWN])}.")
        lines += [
            f"  {cell.stratum}: with {cell.with_passed}/{cell.with_runs},"
            f" without {cell.without_passed}/{cell.without_runs}, {cell.direction}"
            for cell in row.strata
        ]
    return lines


def fresh_seed() -> int:
    return random.SystemRandom().randint(0, SEED_MAX)


def seed_of(text: str) -> tuple[int, str]:
    if text == "fresh":
        return fresh_seed(), "fresh"
    if not (text.isascii() and text.isdigit() and len(text) <= 20 and int(text) <= SEED_MAX):
        raise argparse.ArgumentTypeError("use an unsigned 64-bit whole number or the word fresh")
    return int(text), "given"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.early")
    parser.add_argument("runs", type=Path, help=f"1 JSON object for each line; {NEEDED}")
    text = f"commands to read of each run, {COMMAND_CHARS} characters of each"
    parser.add_argument("--commands-max", type=int, default=COMMANDS_DEFAULT, help=text)
    parser.add_argument("--draws", type=int, default=DRAWS_DEFAULT)
    text = "a whole number that you fix before you see the data, or fresh: a new seed, printed"
    parser.add_argument("--seed", type=seed_of, required=True, help=text)
    parser.add_argument("--json", action="store_true", help="print the same content as JSON")
    args = parser.parse_args(argv)
    if not 1 <= args.commands_max <= COMMANDS_MAX:
        parser.error(f"use --commands-max from 1 to {COMMANDS_MAX}")
    if not DRAWS_MIN <= args.draws <= DRAWS_MAX:
        parser.error(f"use --draws from {DRAWS_MIN} to {DRAWS_MAX}")
    seed, source = args.seed
    try:
        runs = read_runs(args.runs, args.commands_max)
    except (OSError, ValueError) as error:
        print(f"early: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    tasks: dict[str, list[Run]] = {}
    for run in sorted(runs, key=lambda run: run.task):
        tasks.setdefault(run.task, []).append(run)
    options = (args.commands_max, args.draws, seed)
    reports = [analyse(task, mine, *options) for task, mine in tasks.items()]
    settings = {"commands_max": args.commands_max, "draws": args.draws, "seed": seed}
    settings |= {"seed_source": source, "level": LEVEL, "side_min": SIDE_MIN, "runs_min": RUNS_MIN}
    settings["command_chars"] = COMMAND_CHARS
    drawn = any(report.exact is False for report in reports)
    notes = notes_of(args.commands_max, sum(bool(report.rows) for report in reports), drawn)
    if args.json:
        content = {
            "settings": settings,
            "notes": notes,
            "tasks": [asdict(report) for report in reports],
        }
        print(json.dumps(content, indent=1, allow_nan=False))
        return 0
    print(", ".join(f"{name} {value}" for name, value in settings.items()))
    for report in reports:
        print("\n" + "\n".join(show(report)))
    print("\n" + "\n".join(f"Note: {note}" for note in notes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

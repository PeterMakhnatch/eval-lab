import argparse
import json
import math
import random
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from midgame.early_signs import COMMAND_CHARS, kind_of, signs_of

SIDE_MIN = 4
RUNS_MIN = 12
SMALL_RUNS = 48
LEVEL = 0.05
COMMANDS_MAX = 24
COMMANDS_DEFAULT = 8
DRAWS_MIN, DRAWS_DEFAULT, DRAWS_MAX = 99, 2000, 100_000
SEED_MAX = 2**64 - 1
LINES_MAX = 20_000
FILE_BYTES_MAX = 512 * 1024 * 1024
SAME_SHOWN = 5
HERE, SO_FAR = "at", "by"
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
class Run:
    name: str
    task: str
    image: str
    record: bool
    passed: bool | None
    commands: tuple[str, ...]


@dataclass(frozen=True)
class Split:
    index: int
    scope: str
    sign: str
    mask: int
    same: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.sign} ({self.scope} command {self.index})"


@dataclass(frozen=True)
class Table:
    size: int
    rewards: int
    strata: tuple[tuple[str, int], ...]
    cells: tuple[int, ...]
    reach: tuple[int, ...]
    splits: tuple[tuple[Split, ...], ...]


@dataclass(frozen=True)
class Choice:
    index: int
    z: float
    split: Split | None
    p_to_index: float | None
    p_search: float | None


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
    lines = data.decode("utf-8").split("\n")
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


def signs_at(run: Run, index: int) -> dict[str, frozenset[str]]:
    assert 1 <= index <= len(run.commands)
    each = [signs_of(command) for command in run.commands[:index]]
    return {HERE: each[-1], SO_FAR: frozenset().union(*each)}


def stratum_of(run: Run) -> str:
    return f"{run.image}, {'recorded' if run.record else 'not recorded'}"


def rank(place: tuple[str, str]) -> tuple[int, int, str]:
    assert place[0] in (HERE, SO_FAR)
    return (place[0] == SO_FAR, kind_of(place[1]), place[1])


def splits_at(runs: list[Run], index: int) -> tuple[Split, ...]:
    masks: dict[tuple[str, str], int] = {}
    reached = 0
    for bit, run in enumerate(runs):
        if len(run.commands) >= index:
            reached += 1
            for scope, signs in signs_at(run, index).items():
                for sign in signs:
                    masks[scope, sign] = masks.get((scope, sign), 0) | 1 << bit
    groups: dict[int, list[tuple[str, str]]] = {}
    for place in sorted(masks, key=rank):
        if SIDE_MIN <= masks[place].bit_count() <= reached - SIDE_MIN:
            groups.setdefault(masks[place], []).append(place)
    splits = []
    for mask, places in groups.items():
        scope, sign = places[0]
        others = tuple(dict.fromkeys(name for _, name in places[1:] if name != sign))
        splits.append(Split(index, scope, sign, mask, others))
    return tuple(splits)


def build_table(runs: list[Run], commands_max: int) -> Table:
    assert runs and all(run.passed is not None for run in runs)
    strata: dict[str, int] = {}
    cells: dict[tuple[str, int], int] = {}
    rewards, reach = 0, [0] * commands_max
    for bit, run in enumerate(runs):
        name = stratum_of(run)
        strata[name] = strata.get(name, 0) | 1 << bit
        cell = (name, min(len(run.commands), commands_max))
        cells[cell] = cells.get(cell, 0) | 1 << bit
        rewards |= bool(run.passed) << bit
        for place in range(min(len(run.commands), commands_max)):
            reach[place] |= 1 << bit
    splits = tuple(splits_at(runs, index) for index in range(1, commands_max + 1))
    for masks in (strata, cells):
        assert sum(mask.bit_count() for mask in masks.values()) == len(runs)
    places = tuple(sorted(strata.items()))
    shuffles = tuple(cells[cell] for cell in sorted(cells))
    return Table(len(runs), rewards, places, shuffles, tuple(reach), splits)


def z_of(mask: int, reach: int, rewards: int, strata: Iterable[int]) -> float:
    assert mask & ~reach == 0, "a run with the sign did not reach the command"
    excess = variance = 0.0
    for stratum in strata:
        cell = reach & stratum
        runs = cell.bit_count()
        if runs < 2:
            continue
        having, passed = (mask & cell).bit_count(), (rewards & cell).bit_count()
        excess += (mask & cell & rewards).bit_count() - having * passed / runs
        spread = having * (runs - having) * passed * (runs - passed)
        variance += spread / (runs * runs * (runs - 1))
    z = round(excess / math.sqrt(variance), 9) if variance > 0 else 0.0
    assert math.isfinite(z)
    return z


def strongest(table: Table, index: int, left: int) -> tuple[float, Split | None]:
    assert 1 <= index <= len(table.reach) and left.bit_count() <= 1
    keep = ~left
    reach, best = table.reach[index - 1] & keep, (0.0, None)
    strata = [mask for _, mask in table.strata]
    for split in table.splits[index - 1]:
        having = (split.mask & keep).bit_count()
        if SIDE_MIN <= having <= reach.bit_count() - SIDE_MIN:
            z = z_of(split.mask & keep, reach, table.rewards, strata)
            if abs(z) > abs(best[0]):
                best = (z, split)
    assert (best[1] is None) == (best[0] == 0)
    return best


def shuffled(table: Table, rng: random.Random) -> int:
    drawn = 0
    for cell in table.cells:
        places = [bit for bit in range(table.size) if cell >> bit & 1]
        for bit in rng.sample(places, (table.rewards & cell).bit_count()):
            drawn |= 1 << bit
    assert drawn.bit_count() == table.rewards.bit_count()
    return drawn


def weights_of(table: Table) -> list[list[tuple[int, list[float], list[float]]]]:
    weights = []
    for reach, splits in zip(table.reach, table.splits, strict=True):
        cells = [reach & mask for _, mask in table.strata]
        sizes = [cell.bit_count() for cell in cells]
        rows = []
        for split in splits:
            shares, spreads = [], []
            for cell, size in zip(cells, sizes, strict=True):
                having = (split.mask & cell).bit_count()
                shares.append(having / size if size else 0.0)
                spread = having * (size - having)
                spreads.append(spread / (size * size * (size - 1)) if size > 1 else 0.0)
            rows.append((split.mask, shares, spreads))
        weights.append(rows)
    return weights


def drawn_maxima(table: Table, draws: int, rng: random.Random) -> list[list[float]]:
    assert DRAWS_MIN <= draws <= DRAWS_MAX
    strata, weights = [mask for _, mask in table.strata], weights_of(table)
    maxima: list[list[float]] = [[] for _ in table.reach]
    for _ in range(draws):
        rewards, most = shuffled(table, rng), 0.0
        for place, reach in enumerate(table.reach):
            cells = [reach & mask for mask in strata]
            passed = [(rewards & cell).bit_count() for cell in cells]
            mixed = [n * (c.bit_count() - n) for n, c in zip(passed, cells, strict=True)]
            for mask, shares, spreads in weights[place]:
                variance = math.sumprod(spreads, mixed)
                if variance > 0:
                    excess = (mask & rewards).bit_count() - math.sumprod(shares, passed)
                    most = max(most, excess * excess / variance)
            maxima[place].append(math.sqrt(most))
    assert all(len(values) == draws for values in maxima)
    return maxima


def corrected_p(z: float, maxima: list[float]) -> float:
    assert maxima and math.isfinite(z)
    return (1 + sum(value >= abs(z) - 1e-6 for value in maxima)) / (1 + len(maxima))


def p_values(z: float, index: int, maxima: list[list[float]]) -> tuple[float, float]:
    assert 1 <= index <= len(maxima)
    return corrected_p(z, maxima[index - 1]), corrected_p(z, maxima[-1])


def search(table: Table, draws: int, rng: random.Random) -> list[Choice]:
    maxima, choices = drawn_maxima(table, draws, rng), []
    for index in range(1, len(table.reach) + 1):
        z, split = strongest(table, index, 0)
        tested = bool(table.splits[index - 1])
        pair = p_values(z, index, maxima) if tested else (None, None)
        choices.append(Choice(index, z, split, *pair))
    return choices


def first_find(choices: Iterable[Choice]) -> int | None:
    finds = [c.index for c in choices if c.p_search is not None and c.p_search <= LEVEL]
    return min(finds, default=None)


def majority(rewards: int, runs: int, otherwise: bool) -> bool:
    assert runs >= 0
    passed, size = (rewards & runs).bit_count(), runs.bit_count()
    return otherwise if 2 * passed == size else 2 * passed > size


def left_out_right(table: Table, index: int) -> int:
    reach, right = table.reach[index - 1], 0
    for bit in range(table.size):
        left = 1 << bit
        if not reach & left:
            continue
        others = reach & ~left
        guess = majority(table.rewards, others, False)
        _, split = strongest(table, index, left)
        if split is not None:
            side = split.mask if split.mask & left else ~split.mask
            guess = majority(table.rewards, side & others, guess)
        right += guess == bool(table.rewards & left)
    assert 0 <= right <= reach.bit_count()
    return right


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
    passed = (table.rewards & reach).bit_count()
    row = Row(
        index=index,
        runs=runs,
        splits_tested=tested,
        state="splits tested, zero association",
        p_to_index=choice.p_to_index,
        p_search=choice.p_search,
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
    text = (
        f"Earliest sign: at command {row.index}, '{row.sign}' goes with a {row.goes_with} inside"
        f" the strata: {row.with_passed} of {row.with_runs} runs with it pass,"
        f" {row.without_passed} of {row.without_runs} runs without it pass (p {row.p_search:.4f})."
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


def analyse(task: str, runs: list[Run], commands_max: int, draws: int, seed: int) -> Report:
    assert runs and all(run.task == task for run in runs)
    graded = sorted((run for run in runs if run.passed is not None), key=lambda run: run.name)
    passed = sum(bool(run.passed) for run in graded)
    if len(graded) < RUNS_MIN:
        text = f"Too few runs: {len(graded)} graded, {RUNS_MIN} needed."
        return Report(task, len(runs), len(graded), passed, "too few runs", text)
    table = build_table(graded, commands_max)
    choices = search(table, draws, random.Random(f"midgame-early/{seed}/{task}"))
    rows, first = tuple(row_of(table, choice) for choice in choices), first_find(choices)
    assert passed == table.rewards.bit_count() and len(rows) == commands_max
    return Report(
        task=task,
        runs=len(runs),
        graded=table.size,
        passed=passed,
        verdict="early sign found" if first else "no early sign found",
        sentence=sentence_of(rows[first - 1]) if first else absence_of(table.size),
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
        f"{'command':>7} {'runs':>5} {'splits':>7} {'with':>9} {'without':>9}"
        f" {'p to k':>8} {'p all':>8} {'left-1':>8} {'base':>8}  best sign",
        *(show_row(row) for row in report.rows),
        f"  {report.sentence}",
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


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.early")
    parser.add_argument("runs", type=Path, help=f"1 JSON object for each line; {NEEDED}")
    text = f"commands to read of each run, {COMMAND_CHARS} characters of each"
    parser.add_argument("--commands-max", type=int, default=COMMANDS_DEFAULT, help=text)
    parser.add_argument("--draws", type=int, default=DRAWS_DEFAULT)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--json", action="store_true", help="print the same content as JSON")
    args = parser.parse_args(argv)
    if not 1 <= args.commands_max <= COMMANDS_MAX:
        parser.error(f"use --commands-max from 1 to {COMMANDS_MAX}")
    if not DRAWS_MIN <= args.draws <= DRAWS_MAX:
        parser.error(f"use --draws from {DRAWS_MIN} to {DRAWS_MAX}")
    if not 0 <= args.seed <= SEED_MAX:
        parser.error("use an unsigned 64-bit seed")
    try:
        runs = read_runs(args.runs, args.commands_max)
    except (OSError, ValueError) as error:
        print(f"early: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    tasks: dict[str, list[Run]] = {}
    for run in sorted(runs, key=lambda run: run.task):
        tasks.setdefault(run.task, []).append(run)
    options = (args.commands_max, args.draws, args.seed)
    reports = [analyse(task, mine, *options) for task, mine in tasks.items()]
    settings = {"commands_max": args.commands_max, "draws": args.draws, "seed": args.seed}
    settings |= {"level": LEVEL, "side_min": SIDE_MIN, "runs_min": RUNS_MIN}
    settings["command_chars"] = COMMAND_CHARS
    if args.json:
        content = {"settings": settings, "tasks": [asdict(report) for report in reports]}
        print(json.dumps(content, indent=1, allow_nan=False))
        return 0
    print(", ".join(f"{name} {value}" for name, value in settings.items()))
    for report in reports:
        print("\n" + "\n".join(show(report)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

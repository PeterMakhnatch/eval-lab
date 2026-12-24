import argparse
import json
import math
import random
import re
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

SIDE_MIN = 4
RUNS_MIN = 12
LEVEL = 0.05
COMMANDS_MAX = 24
COMMANDS_DEFAULT = 8
COMMAND_CHARS = 600
DRAWS_MIN, DRAWS_DEFAULT, DRAWS_MAX = 99, 2000, 100_000
SEED_MAX = 2**64 - 1
LINES_MAX = 20_000
FILE_BYTES_MAX = 512 * 1024 * 1024
NAME_CHARS = 80
SAME_SHOWN = 5
HERE, SO_FAR = "at", "by"

TOKEN = re.compile(
    r"""(?P<space>(?:[ \t\r]|\\\n)+)
    |(?P<comment>(?<![^\s;|&()])\#[^\n]*)
    |(?P<heredoc><<-?[ \t]*(?:'[^'\n]+'|"[^"\n]+"|\w+))
    |(?P<string><<<)
    |(?P<copy>\d*[<>]&(?:\d+|-))
    |(?P<output>(?:\d+|&)?>[>|]?)
    |(?P<input>\d*<(?![<(]))
    |(?P<line>\n)
    |(?P<split>[;|&()]+)
    |(?P<word>(?:\\.|'[^']*(?:'|\Z)|"(?:\\.|[^"\\])*(?:"|\\?\Z)|[^\s;|&()<>'"\\])+)
    |(?P<other>.)""",
    re.VERBOSE | re.DOTALL,
)
QUOTES = re.compile(r"\\(.)|['\"]", re.DOTALL)
ABSOLUTE = re.compile(r"(?<![\w/.~*)\]}$-])/(?:[\w.+@-]+/)*[\w.+@-]+")
RELATIVE = re.compile(r"(?![-.])(?:[\w.+@~-]+/)*[\w.+@-]*\.[A-Za-z]\w{0,9}")
QUOTED = re.compile(r"'([^'\s]+)'|\"([^\"\s]+)\"")
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
PROGRAM = re.compile(r"[\w.+\[-]+")
VERSIONED = re.compile(r"\A(python|pip|ruby|perl|node)[\d.]*\Z")
WRAPPER_ARGUMENT = re.compile(r"-.*|\d+(?:\.\d+)?[smhd]?")
INLINE_OPTION = re.compile(r"-\w*[ce]")


def names_in(text: str) -> frozenset[str]:
    return frozenset(text.split())


OPENERS = names_in("if then elif else do while until ! {")
NO_PROGRAM = names_in("for case select function done fi esac } in")
WRAPPERS = names_in("sudo timeout nohup time env nice exec command")
READERS = names_in(
    "cat head tail less more grep egrep sed awk cut sort uniq wc nl tac file strings xxd od"
    " hexdump diff cmp jq zcat stat"
)
SCRIPT_FIRST = names_in("grep egrep sed awk jq")
WRITERS = names_in("tee cp mv touch truncate dd ln rsync patch")
INSTALLERS = names_in("apt apt-get apk yum dnf pip uv npm yarn conda mamba brew cargo gem go")
INTERPRETERS = names_in("python perl ruby node Rscript bash sh")


@dataclass
class Segment:
    words: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    heredoc: bool = False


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
    reach: tuple[int, ...]
    splits: tuple[tuple[Split, ...], ...]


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
    sign: str | None = None
    same_split: tuple[str, ...] = ()
    predicts: str | None = None
    with_passed: int = 0
    with_runs: int = 0
    without_passed: int = 0
    without_runs: int = 0
    z: float = 0.0
    p_to_index: float | None = None
    p_search: float | None = None
    left_out_accuracy: float | None = None
    strata: tuple[Cell, ...] = ()
    direction: str = "no split"


@dataclass(frozen=True)
class Report:
    task: str
    runs: int
    graded: int
    verdict: str
    sentence: str
    passed: int = 0
    pass_rate: float | None = None
    base_rate: float | None = None
    first_index: int | None = None
    rows: tuple[Row, ...] = ()


def segments_of(command: str) -> list[Segment]:
    segments, waiting, target, place = [Segment()], [], "", 0
    for _ in range(len(command)):
        if (found := TOKEN.match(command, place)) is None:
            break
        kind, text, place = found.lastgroup, found.group(), found.end()
        if kind in ("output", "input"):
            target = kind
        elif kind == "heredoc":
            segments[-1].heredoc = True
            waiting.append(text.lstrip("<- \t").strip("'\""))
        elif kind in ("line", "split"):
            segments.append(Segment())
            target = ""
            for word in waiting if kind == "line" else ():
                end = re.compile(rf"^\t*{re.escape(word)}[ \t]*$", re.MULTILINE)
                closed = end.search(command, place)
                place = closed.end() if closed else len(command)
            waiting = [] if kind == "line" else waiting
        elif kind == "word":
            word = QUOTES.sub(r"\1", text)
            last = segments[-1]
            {"output": last.outputs, "input": last.inputs, "": last.words}[target].append(word)
            target = ""
    assert place == len(command), "the scan did not reach the end of the command"
    return segments


def program_of(words: list[str]) -> tuple[str, list[str]]:
    wrapped = False
    for place, word in enumerate(words):
        if word in NO_PROGRAM:
            return "", []
        if word in OPENERS or ASSIGNMENT.match(word):
            continue
        if word in WRAPPERS or (wrapped and WRAPPER_ARGUMENT.fullmatch(word)):
            wrapped = True
            continue
        name = VERSIONED.sub(r"\1", word.rsplit("/", 1)[-1][:NAME_CHARS])
        return (name, words[place + 1 :]) if PROGRAM.fullmatch(name) else ("", [])
    return "", []


def is_path(word: str) -> bool:
    return bool(ABSOLUTE.fullmatch(word) or RELATIVE.fullmatch(word)) and not is_device(word)


def is_device(word: str) -> bool:
    return word.startswith("/dev/")


def classes_of(segment: Segment, program: str, rest: list[str]) -> set[str]:
    found = set()
    operands = [word for word in rest if not word.startswith("-")]
    files = [word for word in operands[program in SCRIPT_FIRST :] if is_path(word)]
    edits = program == "sed" and any(word.startswith("-i") for word in rest)
    if (program in READERS and files) or any(not is_device(word) for word in segment.inputs):
        found.add("reads a file")
    redirects = any(not is_device(word) for word in segment.outputs)
    if redirects or edits or (program in WRITERS and operands):
        found.add("writes a file")
    module = program == "python" and "-m" in rest and "pip" in rest
    if (program in INSTALLERS or module) and {"install", "add"} & set(rest):
        found.add("installs a package")
    if program in INTERPRETERS:
        inline = any(INLINE_OPTION.fullmatch(word) for word in rest)
        if inline or segment.heredoc or "-" in rest:
            found.add("runs inline code")
    return found


@lru_cache(maxsize=4096)
def signs_of(command: str) -> frozenset[str]:
    text, signs = command[:COMMAND_CHARS], set()
    paths = [path for path in ABSOLUTE.findall(text) if not is_device(path)]
    quoted = [one or two for one, two in QUOTED.findall(text)]
    for segment in segments_of(text):
        program, rest = program_of(segment.words)
        if program:
            signs.add(f"runs {program}")
        signs |= classes_of(segment, program, rest)
        paths += [w for w in (*rest, *segment.outputs, *segment.inputs) if is_path(w)]
    paths += [word for word in quoted if RELATIVE.fullmatch(word)]
    names = {path.rsplit("/", 1)[-1].rstrip(".") for path in paths}
    return frozenset(signs | {f"names {name[:NAME_CHARS]}" for name in names if name})


def no_constant(name: str) -> None:
    raise ValueError(f"{name} is not a JSON value")


def parse_run(line: str, commands_max: int) -> Run:
    try:
        row = json.loads(line, parse_constant=no_constant)
    except RecursionError as error:
        raise ValueError("the JSON is too deep") from error
    if not isinstance(row, dict):
        raise ValueError("the line is not a JSON object")
    kinds = {"run": str, "task": str, "image": str, "record": bool, "exception": bool}
    for name, kind in {**kinds, "steps": int, "commands": list}.items():
        if name not in row:
            raise ValueError(f"the field {name} is missing")
        if type(row[name]) is not kind or row[name] == "":
            raise ValueError(f"the field {name} is not a correct {kind.__name__}")
    reward, steps, commands = row.get("reward", "missing"), row["steps"], row["commands"]
    if reward is not None and (type(reward) not in (int, float) or reward not in (0, 1)):
        raise ValueError(f"the reward is {reward!r}, not 1.0, 0.0 or null")
    if not all(type(command) is str for command in commands):
        raise ValueError("a command is not text")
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
    if path.stat().st_size > FILE_BYTES_MAX:
        raise ValueError(f"{path} is larger than {FILE_BYTES_MAX} bytes")
    lines = path.read_text(encoding="utf-8").split("\n")
    if lines[-1] == "":
        lines.pop()
    if not 1 <= len(lines) <= LINES_MAX:
        raise ValueError(f"{path} has {len(lines)} lines, not 1 to {LINES_MAX}")
    runs, names = [], set()
    for number, line in enumerate(lines, 1):
        try:
            run = parse_run(line, commands_max)
            if run.name in names:
                raise ValueError(f"the run {run.name} is there 2 times")
        except ValueError as error:
            raise ValueError(f"{path} line {number}: {error}") from error
        names.add(run.name)
        runs.append(run)
    return runs


def signs_at(run: Run, index: int) -> dict[str, frozenset[str]]:
    assert 1 <= index <= len(run.commands)
    each = [signs_of(command) for command in run.commands[:index]]
    return {HERE: each[-1], SO_FAR: frozenset().union(*each)}


def stratum_of(run: Run) -> str:
    return f"{run.image}, {'recorded' if run.record else 'not recorded'}"


def rank(place: tuple[str, str]) -> tuple[int, int, str]:
    kinds = ("runs inline", "reads a", "writes a", "installs a", "runs ", "names ")
    kind = next(number for number, head in enumerate(kinds) if place[1].startswith(head))
    return (place[0] == SO_FAR, kind, place[1])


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
    rewards, reach = 0, [0] * commands_max
    for bit, run in enumerate(runs):
        name = stratum_of(run)
        strata[name] = strata.get(name, 0) | 1 << bit
        rewards |= bool(run.passed) << bit
        for place in range(min(len(run.commands), commands_max)):
            reach[place] |= 1 << bit
    splits = tuple(splits_at(runs, index) for index in range(1, commands_max + 1))
    assert sum(mask.bit_count() for mask in strata.values()) == len(runs)
    return Table(len(runs), rewards, tuple(sorted(strata.items())), tuple(reach), splits)


def z_of(mask: int, reach: int, rewards: int, strata: Iterable[int]) -> float:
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
    return round(excess / math.sqrt(variance), 9) if variance > 0 else 0.0


def strongest(table: Table, index: int, left: int) -> tuple[float, Split | None]:
    keep = ~left
    reach, best = table.reach[index - 1] & keep, (0.0, None)
    strata = [mask for _, mask in table.strata]
    for split in table.splits[index - 1]:
        having = (split.mask & keep).bit_count()
        if SIDE_MIN <= having <= reach.bit_count() - SIDE_MIN:
            z = z_of(split.mask & keep, reach, table.rewards, strata)
            if abs(z) > abs(best[0]):
                best = (z, split)
    return best


def shuffled(rewards: int, strata: Iterable[int], size: int, rng: random.Random) -> int:
    drawn = 0
    for stratum in strata:
        places = [bit for bit in range(size) if stratum >> bit & 1]
        for bit in rng.sample(places, (rewards & stratum).bit_count()):
            drawn |= 1 << bit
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
        rewards, most = shuffled(table.rewards, strata, table.size, rng), 0.0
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
    return maxima


def corrected_p(z: float, maxima: list[float]) -> float:
    return (1 + sum(value >= abs(z) - 1e-6 for value in maxima)) / (1 + len(maxima))


def majority(rewards: int, runs: int, otherwise: bool) -> bool:
    passed, size = (rewards & runs).bit_count(), runs.bit_count()
    return otherwise if 2 * passed == size else 2 * passed > size


def left_out_right(table: Table) -> list[int]:
    right = [0] * len(table.reach)
    for bit in range(table.size):
        left = 1 << bit
        others = (1 << table.size) - 1 & ~left
        usual = majority(table.rewards, others, False)
        best, guess = 0.0, usual
        for place, reach in enumerate(table.reach):
            z, split = strongest(table, place + 1, left)
            if split is not None and abs(z) > abs(best):
                best, guess = z, usual
                if reach & left:
                    side = split.mask if split.mask & left else reach & ~split.mask
                    guess = majority(table.rewards, side & others, usual)
            right[place] += guess == bool(table.rewards & left)
    return right


def cells_of(table: Table, split: Split, z: float) -> tuple[Cell, ...]:
    cells, reach = [], table.reach[split.index - 1]
    for name, stratum in table.strata:
        having, lacking = split.mask & stratum, reach & stratum & ~split.mask
        a, n = (having & table.rewards).bit_count(), having.bit_count()
        b, m = (lacking & table.rewards).bit_count(), lacking.bit_count()
        direction = "too few runs"
        if min(n, m) >= SIDE_MIN:
            gap = a * m - b * n
            direction = "same" if gap * z > 0 else "opposite" if gap * z < 0 else "no difference"
        cells.append(Cell(name, a, n, b, m, direction))
    return tuple(cells)


def row_of(table: Table, index: int, maxima: list[list[float]], right: list[int]) -> Row:
    reach, tested = table.reach[index - 1], len(table.splits[index - 1])
    z, split = strongest(table, index, 0)
    accuracy = right[index - 1] / table.size
    if split is None:
        return Row(index, reach.bit_count(), tested, left_out_accuracy=accuracy)
    cells = cells_of(table, split, z)
    ready = [cell for cell in cells if cell.direction != "too few runs"]
    same = sum(cell.direction == "same" for cell in ready)
    return Row(
        index=index,
        runs=reach.bit_count(),
        splits_tested=tested,
        sign=split.label,
        same_split=split.same,
        predicts="pass" if z > 0 else "fail",
        with_passed=sum(cell.with_passed for cell in cells),
        with_runs=sum(cell.with_runs for cell in cells),
        without_passed=sum(cell.without_passed for cell in cells),
        without_runs=sum(cell.without_runs for cell in cells),
        z=z,
        p_to_index=corrected_p(z, maxima[index - 1]),
        p_search=corrected_p(z, maxima[-1]),
        left_out_accuracy=accuracy,
        strata=cells,
        direction=f"same in {same} of {len(ready)} strata with enough runs",
    )


def sentence_of(row: Row, base: float) -> str:
    assert row.sign is not None and row.left_out_accuracy is not None
    return (
        f"The result is predictable from command {row.index}. The sign '{row.sign}' predicts a"
        f" {row.predicts}: {row.with_passed} of {row.with_runs} runs with it pass,"
        f" {row.without_passed} of {row.without_runs} runs without it pass"
        f" (p {row.p_search:.4f}). Direction: {row.direction}. Leave-one-out accuracy"
        f" {row.left_out_accuracy:.1%}, base rate {base:.1%}."
    )


def analyse(task: str, runs: list[Run], commands_max: int, draws: int, seed: int) -> Report:
    assert runs and all(run.task == task for run in runs)
    graded = sorted((run for run in runs if run.passed is not None), key=lambda run: run.name)
    if len(graded) < RUNS_MIN:
        text = f"Too few runs: {len(graded)} graded, {RUNS_MIN} needed."
        return Report(task, len(runs), len(graded), "too few runs", text)
    table = build_table(graded, commands_max)
    maxima = drawn_maxima(table, draws, random.Random(f"midgame-early/{seed}/{task}"))
    right = left_out_right(table)
    rows = tuple(row_of(table, index, maxima, right) for index in range(1, commands_max + 1))
    found = [row for row in rows if row.p_search is not None and row.p_search <= LEVEL]
    passed = table.rewards.bit_count()
    base = max(passed, table.size - passed) / table.size
    return Report(
        task=task,
        runs=len(runs),
        graded=table.size,
        verdict="early sign found" if found else "no early sign found",
        sentence=sentence_of(found[0], base) if found else "No early sign found.",
        passed=passed,
        pass_rate=passed / table.size,
        base_rate=base,
        first_index=found[0].index if found else None,
        rows=rows,
    )


def show_row(row: Row) -> str:
    head = f"{row.index:>7} {row.runs:>5} {row.splits_tested:>7}"
    accuracy = f"{row.left_out_accuracy:>7.1%}"
    if row.sign is None:
        return f"{head} {'-':>9} {'-':>9} {'-':>8} {'-':>8} {accuracy}  no split to test"
    more = f" [+{len(row.same_split)} same]" if row.same_split else ""
    return (
        f"{head} {f'{row.with_passed}/{row.with_runs}':>9}"
        f" {f'{row.without_passed}/{row.without_runs}':>9}"
        f" {row.p_to_index:>8.4f} {row.p_search:>8.4f} {accuracy}  {row.sign}{more}"
    )


def show(report: Report) -> list[str]:
    head = f"{report.task}: {report.graded} graded of {report.runs} runs"
    if not report.rows:
        return [head, f"  {report.sentence}"]
    rates = f"pass rate {report.pass_rate:.1%} ({report.passed}/{report.graded}), base rate {report.base_rate:.1%}"
    lines = [
        f"{head}, {rates}",
        f"{'command':>7} {'runs':>5} {'splits':>7} {'with':>9} {'without':>9}"
        f" {'p to k':>8} {'p all':>8} {'left-1':>7}  best sign",
        *(show_row(row) for row in report.rows),
        f"  {report.sentence}",
    ]
    if report.first_index is not None:
        row = report.rows[report.first_index - 1]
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
    parser.add_argument("runs", type=Path, help="the run records, 1 JSON object for each line")
    parser.add_argument("--commands-max", type=int, default=COMMANDS_DEFAULT)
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

import argparse
import hashlib
import itertools
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

from midgame.bounds import Span
from midgame.criteria import points, share
from midgame.export_mark import check_mark
from midgame.spread_design import (
    BLOCKS,
    FAMILIES,
    IN_BLOCK,
    PASSES_KEY,
    RUNS,
    Cell,
    Moment,
    Task,
    build_design,
    read_lines,
    read_pilot,
    read_strict,
    write_new,
)

BOTH = "both"
FULL = RUNS["keep"]
PLAN_LIMIT = Fraction(10)
LOST_MAX = Fraction(5, 100)
IMAGE_MAX = Fraction(15, 100)
COMPLETIONS_MAX = 100_000
SEED_MAX = 2**64 - 1
GO, STOP, NONE = "go on", "do not buy", "no result"
OUTCOMES = (GO, STOP, "the image check fails")


@dataclass(frozen=True)
class Spread:
    moments: int
    completions: int
    low: Fraction
    high: Fraction
    variance: Fraction | None
    noise: Fraction | None


@dataclass(frozen=True)
class BlockSpread:
    noise: Fraction
    excess: Fraction


@dataclass(frozen=True)
class Formula:
    moments: int
    scale: int
    level: int
    families: tuple[tuple[int, range], ...]
    shared: tuple[int, ...]
    keep_weights: tuple[int, ...]
    restart_weights: tuple[int, ...]

    def parts(self, keeps: tuple[int, ...], restarts: tuple[int, ...]) -> tuple[int, int]:
        leads = [keep - restarts[place] for keep, place in zip(keeps, self.shared, strict=True)]
        total = self.level * sum(lead * lead for lead in leads)
        for weight, places in self.families:
            total -= weight * sum(leads[places.start : places.stop]) ** 2
        error = sum(
            weight * keep * (FULL - keep)
            for weight, keep in zip(self.keep_weights, keeps, strict=True)
        )
        error += sum(
            weight * passed * (FULL - passed)
            for weight, passed in zip(self.restart_weights, restarts, strict=True)
        )
        return total * (FULL - 1), error


def tasks_of(moments: list[Moment]) -> list[Task]:
    return list(dict.fromkeys(moment.task for moment in moments))


def formula_of(moments: list[Moment]) -> Formula | None:
    sizes = Counter(moment.task.family for moment in moments)
    freedom = len(moments) - len(sizes)
    if freedom < 1:
        return None
    ordered = [moment.task.family for moment in moments]
    assert ordered == sorted(ordered, key=ordered.index), "a family is 1 piece of the list"
    tasks, level, families, start = tasks_of(moments), math.lcm(*sizes.values()), [], 0
    for size in sizes.values():
        families.append((level // size, range(start, start + size)))
        start += size
    uses = Counter(moment.task for moment in moments)
    return Formula(
        moments=len(moments),
        scale=FULL * FULL * (FULL - 1) * freedom * level,
        level=level,
        families=tuple(families),
        shared=tuple(tasks.index(moment.task) for moment in moments),
        keep_weights=tuple(level - level // sizes[family] for family in ordered),
        restart_weights=tuple(
            uses[task] * level - uses[task] ** 2 * (level // sizes[task.family]) for task in tasks
        ),
    )


def choices(cells: list[Cell]) -> list[range]:
    return [range(cell.passed, cell.most + 1) for cell in cells]


def spread_of(moments: list[Moment]) -> Spread | None:
    formula = formula_of(moments)
    keeps, restarts = [m.keep for m in moments], [task.restart for task in tasks_of(moments)]
    open_cells = choices([*keeps, *restarts])
    total = math.prod(map(len, open_cells))
    if formula is None or total > COMPLETIONS_MAX:
        return None
    seen, low, high = 0, None, None
    variance = noise = 0
    for passed in itertools.product(*open_cells):
        variance, noise = formula.parts(passed[: len(keeps)], passed[len(keeps) :])
        excess = variance - noise
        low = excess if low is None else min(low, excess)
        high = excess if high is None else max(high, excess)
        seen += 1
    assert low is not None and high is not None and low <= high and seen == total
    ends = (Fraction(low, formula.scale), Fraction(high, formula.scale))
    whole = (Fraction(variance, formula.scale), Fraction(noise, formula.scale))
    return Spread(len(moments), total, *ends, *(whole if total == 1 else (None, None)))


def block_noise(cell: Cell) -> Fraction:
    assert cell.lost == 0 and len(cell.blocks) == BLOCKS and cell.planned == FULL, cell
    assert IN_BLOCK["keep"] == IN_BLOCK["restart"] == FULL // BLOCKS
    rates = [Fraction(passed, FULL // BLOCKS) for passed in cell.blocks]
    center = sum(rates, Fraction(0)) / BLOCKS
    total = sum(((rate - center) ** 2 for rate in rates), Fraction(0))
    return total / (BLOCKS - 1) / BLOCKS


def block_spread(moments: list[Moment], spread: Spread | None) -> BlockSpread | None:
    formula = formula_of(moments)
    tasks = tasks_of(moments)
    lost = sum(m.keep.lost for m in moments) + sum(t.restart.lost + t.original.lost for t in tasks)
    if formula is None or lost or spread is None or spread.variance is None:
        return None
    cells = [*(moment.keep for moment in moments), *(task.restart for task in tasks)]
    weights = (*formula.keep_weights, *formula.restart_weights)
    total = sum(
        (weight * block_noise(cell) for weight, cell in zip(weights, cells, strict=True)),
        Fraction(0),
    )
    noise = total * FULL * FULL * (FULL - 1) / formula.scale
    assert noise >= 0
    return BlockSpread(noise, spread.variance - noise)


def noise_note(both: dict, limit: Fraction) -> str | None:
    first, second = both["spread"], both["spread_with_block_noise"]
    if second is None:
        return None
    assert first is not None and first.completions == 1
    least = (limit / 100) ** 2
    if (first.low < least) == (second.excess < least):
        return None
    pair = f"{root_points(first.low):.2f} against {root_points(second.excess):.2f}"
    text = f"the 2 noise estimates disagree ({pair})"
    return f"{text}: runs inside a block may not be independent"


def root_points(excess: Fraction) -> float:
    return 100 * math.sqrt(max(excess, Fraction(0)))


def first_go(scale: int, limit: Fraction) -> int:
    assert scale > 0 and 0 < limit <= 100
    return math.ceil((limit / 100) ** 2 * scale)


def image_fails(restart: tuple[int, int], original: tuple[int, int]) -> bool:
    assert restart[1] > 0 and original[1] > 0
    gap = abs(restart[0] * original[1] - original[0] * restart[1])
    return gap * IMAGE_MAX.denominator > IMAGE_MAX.numerator * restart[1] * original[1]


def outcomes_of(moments: list[Moment], limit: Fraction) -> Counter | None:
    tasks, formula = tasks_of(moments), formula_of(moments)
    assert formula is not None
    cells = [m.keep for m in moments] + [t.restart for t in tasks] + [t.original for t in tasks]
    ends = (len(moments), len(moments) + len(tasks))
    open_cells = choices(cells)
    if math.prod(map(len, open_cells)) > COMPLETIONS_MAX:
        return None
    first = first_go(formula.scale, limit)
    planned = [
        sum(getattr(task, kind).planned for task in tasks) for kind in ("restart", "original")
    ]
    found: Counter = Counter()
    for passed in itertools.product(*open_cells):
        restarts, originals = passed[ends[0] : ends[1]], passed[ends[1] :]
        if image_fails((sum(restarts), planned[0]), (sum(originals), planned[1])):
            found[OUTCOMES[2]] += 1
            continue
        variance, noise = formula.parts(passed[: ends[0]], restarts)
        found[STOP if variance - noise < first else GO] += 1
    assert found.total() == math.prod(map(len, open_cells))
    return found


@lru_cache(maxsize=4096)
def shuffled(sizes: tuple[int, int, int], passed: int) -> tuple[Fraction, Fraction]:
    runs = sum(sizes)
    assert 0 <= passed <= runs and min(sizes) >= 1 and runs <= 3 * FULL
    first = second = 0
    for left, right in itertools.product(range(sizes[0] + 1), range(sizes[1] + 1)):
        rest = passed - left - right
        if 0 <= rest <= sizes[2]:
            parts = (left, right, rest)
            weight = math.prod(map(math.comb, sizes, parts))
            value = distance(sizes, parts)
            first, second = first + weight * value, second + weight * value * value
    ways, unit = math.comb(runs, passed), runs * runs
    center = Fraction(first, ways * unit)
    return center, Fraction(second, ways * unit * unit) - center * center


def distance(sizes: tuple[int, ...], parts: tuple[int, ...]) -> int:
    runs, passed = sum(sizes), sum(parts)
    return sum((runs * part - size * passed) ** 2 for size, part in zip(sizes, parts, strict=True))


def shuffle_score(moments: list[Moment]) -> float | None:
    cells = defaultdict(list)
    for moment in moments:
        cells[moment.task].append(moment.keep)
    value = center = width = Fraction(0)
    for task, keeps in cells.items():
        found = (*keeps, task.restart)
        assert len(found) == 3, f"{task.name} has {len(keeps)} moments"
        if any(cell.graded == 0 for cell in found):
            return None
        parts, sizes = tuple(c.passed for c in found), tuple(c.graded for c in found)
        first, second = shuffled(sizes, sum(parts))
        value += Fraction(distance(sizes, parts), sum(sizes) ** 2)
        center, width = center + first, width + second
    assert width >= 0
    return float(value - center) / math.sqrt(width) if width > 0 else None


def pooled(cells: list[Cell]) -> Cell:
    return Cell(*(sum(getattr(c, key) for c in cells) for key in ("passed", "graded", "planned")))


def minus(one: Span, other: Span) -> Span:
    return one[0] - other[1], one[1] - other[0]


def group_report(moments: list[Moment]) -> dict:
    tasks = tasks_of(moments)
    kinds = {
        "keep": pooled([moment.keep for moment in moments]),
        "restart": pooled([task.restart for task in tasks]),
        "original": pooled([task.original for task in tasks]),
    }
    told = all(moment.passes is not None for moment in moments)
    unsolved = [moment for moment in moments if moment.passes is False]
    restart, original = kinds["restart"].span, kinds["original"].span
    whole, rest = spread_of(moments), spread_of(unsolved) if told else None
    second = block_spread(moments, whole)
    return {
        "moments": len(moments),
        "mean_d": minus(kinds["keep"].span, restart),
        "spread": whole,
        "spread_with_block_noise": second,
        "already_pass": len(moments) - len(unsolved) if told else None,
        "spread_without_already_pass": rest,
        "block_noise_without_already_pass": block_spread(unsolved, rest) if second else None,
        "shuffle_score": shuffle_score(moments),
        "lost": {kind: (cell.lost, cell.planned) for kind, cell in kinds.items()},
        "image": {
            "restart": restart,
            "original": original,
            "difference": minus(restart, original),
        },
    }


def family_stops(groups: dict[str, dict]) -> list[str]:
    found = []
    for family in FAMILIES:
        lost, planned = (sum(part) for part in zip(*groups[family]["lost"].values(), strict=True))
        if Fraction(lost, planned) > LOST_MAX:
            text = f"{family} lost {lost} of {planned} planned runs (over {float(LOST_MAX):.0%})"
            found.append(f"{text}: repair this family before Stage 1")
    return found


def decide(both: dict, outcomes: Counter | None, limit: Fraction) -> tuple[str, str]:
    if outcomes is None:
        lost = sum(gone for gone, _ in both["lost"].values())
        return NONE, f"too many unresolved runs ({lost})"
    total = outcomes.total()
    if outcomes[OUTCOMES[2]] == total:
        gap, most = points(both["image"]["difference"]), float(100 * IMAGE_MAX)
        return NONE, f"the image check differs by {gap} points, more than {most:.0f}"
    for result, words in ((GO, "not under"), (STOP, "under")):
        if outcomes[result] == total:
            text = f"the spread {ends_text(both['spread'])} is {words} {float(limit):g} points"
            return result, text
    parts = [f"{name} in {outcomes[name]}" for name in OUTCOMES if outcomes[name]]
    return NONE, f"the unresolved runs decide: {', '.join(parts)} of {total} completions"


def report(design: object, rows: list, limit: Fraction = PLAN_LIMIT) -> dict:
    moments = read_pilot(design, rows)
    groups = {
        family: group_report([moment for moment in moments if moment.task.family == family])
        for family in FAMILIES
    }
    groups[BOTH] = group_report(moments)
    outcomes = outcomes_of(moments, limit)
    result, reason = decide(groups[BOTH], outcomes, limit)
    table = [
        {
            "moment": moment.name,
            "family": moment.task.family,
            "keep": [moment.keep.passed, moment.keep.graded],
            "restart": [moment.task.restart.passed, moment.task.restart.graded],
            "d": minus(moment.keep.span, moment.task.restart.span),
            PASSES_KEY: moment.passes,
        }
        for moment in moments
    ]
    return {
        "limit_points": limit,
        "limit_of_the_plan": limit == PLAN_LIMIT,
        "result": result,
        "reason": reason,
        "noise_note": noise_note(groups[BOTH], limit),
        "family_stops": family_stops(groups),
        "completions": None if outcomes is None else {n: outcomes[n] for n in OUTCOMES},
        "groups": groups,
        "moments": table,
    }


def exact(value: object) -> object:
    if isinstance(value, Fraction):
        return str(value)
    if isinstance(value, BlockSpread):
        points_text = round(root_points(value.excess), 4)
        return {"N": value.noise, "V_minus_N": value.excess, "spread_points": points_text}
    assert isinstance(value, Spread), type(value).__name__
    return {
        "moments": value.moments,
        "completions": value.completions,
        "V": value.variance,
        "N": value.noise,
        "V_minus_N": [value.low, value.high],
        "spread_points": [round(root_points(end), 4) for end in (value.low, value.high)],
    }


def ends_text(spread: Spread) -> str:
    low, high = (f"{root_points(end):.2f}" for end in (spread.low, spread.high))
    return low if spread.completions == 1 else f"{low} to {high}"


def spread_text(spread: Spread | None) -> str:
    if spread is None:
        return "no number"
    text = f"{ends_text(spread)} points"
    if spread.variance is None or spread.noise is None:
        return f"{text} (over {spread.completions} completions, {spread.moments} moments)"
    square = [f"{float(10_000 * value):.1f}" for value in (spread.variance, spread.noise)]
    return f"{text} (V {square[0]}, N {square[1]}, {spread.moments} moments)"


def block_text(second: BlockSpread | None, lost: int) -> str:
    if lost:
        return f"spread with block noise: not computed ({lost} unresolved runs)"
    text = "no number" if second is None else f"{root_points(second.excess):.2f} points"
    return f"spread with block noise (information only): {text}"


def show_group(name: str, group: dict) -> None:
    solved, score, image = group["already_pass"], group["shuffle_score"], group["image"]
    print(f"{name}: {group['moments']} moments, mean d {points(group['mean_d'])} points")
    unresolved = sum(gone for gone, _ in group["lost"].values())
    print(f"  spread: {spread_text(group['spread'])}")
    print(f"  {block_text(group['spread_with_block_noise'], unresolved)}")
    if solved is None:
        print(f"  without moments that already pass: not told (no key {PASSES_KEY})")
    else:
        rest = spread_text(group["spread_without_already_pass"])
        print(f"  without the {solved} moments that already pass: {rest}")
        print(f"    {block_text(group['block_noise_without_already_pass'], unresolved)}")
    text = "no number" if score is None else f"{score:.2f}"
    print(f"  shuffle score (no rule, graded runs only): {text}")
    lost = [f"{kind} {gone}/{planned}" for kind, (gone, planned) in group["lost"].items()]
    print(f"  unresolved runs: {', '.join(lost)}")
    limit = f"limit {float(100 * IMAGE_MAX):.0f}" if name == BOTH else "no limit for 1 family"
    print(
        f"  image check: snapshot {share(image['restart'])}, original"
        f" {share(image['original'])}, difference {points(image['difference'])} points ({limit})"
    )


def show(found: dict) -> None:
    print(f"{'moment':44} {'family':8} {'KEEP':>7} {'RESTART':>8} {'d':>16}  already passes")
    for row in found["moments"]:
        keep, restart = (f"{passed}/{graded}" for passed, graded in (row["keep"], row["restart"]))
        passes = {None: "not told", True: "yes", False: "no"}[row[PASSES_KEY]]
        cells = f"{keep:>7} {restart:>8} {points(row['d']):>16}"
        print(f"{row['moment']:44} {row['family']:8} {cells}  {passes}")
    for name, group in found["groups"].items():
        show_group(name, group)
    if not found["limit_of_the_plan"]:
        print(f"WARNING: the limit of the plan is {float(PLAN_LIMIT):g} points, not this limit")
    print(f"RESULT: {found['result']}: {found['reason']}")
    if found["noise_note"] is not None:
        print(f"NOTE: {found['noise_note']}")
    for text in found["family_stops"]:
        print(f"FAMILY STOP: {text}")


def check(path: Path, design_path: Path, limit: Fraction, out: bool) -> int:
    try:
        frozen, data = design_path.read_bytes(), path.read_bytes()
        check_mark(path, data, frozen)
        found = report(read_strict(frozen.decode("utf-8")), read_lines(data), limit)
        if out:
            hashes = [hashlib.sha256(content).hexdigest() for content in (data, frozen)]
            source = {"input": path.name, "input_sha256": hashes[0]}
            source |= {"design": design_path.name, "design_sha256": hashes[1]}
            text = json.dumps({**source, **found}, indent=1, default=exact) + "\n"
            write_new(path.with_name(f"{path.name}.spread.json"), text)
    except (OSError, ValueError, RecursionError) as error:
        print(f"spread: {type(error).__name__}: {error}", file=sys.stderr)
        print("RESULT: no result: the input is refused")
        return 1
    show(found)
    return 0


def write_design(tasks: Path, path: Path, seed: int) -> int:
    try:
        design = build_design(read_strict(tasks.read_text(encoding="utf-8")), seed)
        text = json.dumps(design, indent=1) + "\n"
        write_new(path, text)
    except (OSError, ValueError, RecursionError) as error:
        print(f"spread: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    digest = hashlib.sha256(text.encode()).hexdigest()
    print(f"{path.name}: {len(design['schedule'])} planned runs, SHA-256 {digest}")
    return 0


def limit_of(text: str) -> Fraction:
    try:
        value = Fraction(text)
    except (ValueError, ZeroDivisionError) as error:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from error
    if not 0 < value <= 100:
        raise argparse.ArgumentTypeError("use a limit above 0 and up to 100 points")
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.spread")
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("check", help="apply the stop rule of the spread pilot to its export")
    one.add_argument("export", type=Path, help="the .jsonl rows of the pilot")
    one.add_argument("--design", type=Path, required=True, help="the design frozen before the runs")
    one.add_argument("--limit-points", type=limit_of, default=PLAN_LIMIT)
    one.add_argument("--out", action="store_true", help="write EXPORT.spread.json beside the input")
    plan = commands.add_parser("design", help="write the task list and the run schedule of a pilot")
    plan.add_argument("tasks", type=Path, help="JSON: family, keep, restart, original of each task")
    plan.add_argument("path", type=Path, help="the new design file")
    plan.add_argument("--seed", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == "design":
        if not 0 <= args.seed <= SEED_MAX:
            parser.error("use an unsigned 64-bit seed")
        return write_design(args.tasks, args.path, args.seed)
    return check(args.export, args.design, args.limit_points, args.out)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

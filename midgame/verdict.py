import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from midgame.play import START_FILE
from midgame.rules import RULES

MOVES = ("keep", "clear", "restart")
BATCHES = ("a", "b")
GAINS = ("over_keep", "over_best_fixed", "over_fixed_from_a")
DRAWS = 2000
ROWS_MAX = 100_000
GAIN_MIN = 0.10
FIXED_MARGIN = 0.05
CLEAR_LEAD = 0.15
ROUNDING = 1e-9
Counts = dict[str, tuple[int, int]]


@dataclass(frozen=True)
class Point:
    name: str
    task: str
    a: Counts
    b: Counts

    def rate(self, batch: str, move: str) -> float:
        assert batch in BATCHES and move in MOVES
        passed, measured = getattr(self, batch)[move]
        assert 0 <= passed <= measured and measured > 0, f"{self.name} {move}: {passed}/{measured}"
        return passed / measured

    def best(self, batch: str, moves: tuple[str, ...] = MOVES) -> str:
        assert moves
        return max(moves, key=lambda move: (self.rate(batch, move), -MOVES.index(move)))

    def chosen(self) -> str:
        return self.best("a")

    def both(self, move: str) -> float:
        passed, measured = (self.a[move][part] + self.b[move][part] for part in (0, 1))
        assert 0 <= passed <= measured and measured > 0, f"{self.name} {move}: {passed}/{measured}"
        return passed / measured


def mean(values: Sequence[float]) -> float:
    assert values, "a mean needs a value"
    return sum(values) / len(values)


def task_of(state: str) -> str:
    parts = state.rsplit("-", 2)
    assert len(parts) == 3 and all(parts), f"not a state name: {state!r}"
    return parts[0]


def count(rows: list[dict]) -> tuple[int, int]:
    passed = measured = 0
    for row in rows:
        assert type(row["measured"]) is bool, "a row says if it is measured"
        assert (type(row["passed"]) is bool) == row["measured"], "only a measured row has a grade"
        measured += row["measured"]
        passed += row["measured"] and row["passed"]
    assert 0 <= passed <= measured <= len(rows)
    return passed, measured


def by_move(rows: list[dict]) -> dict[tuple[str, str], list[dict]]:
    groups = defaultdict(list)
    for row in rows:
        assert row["move"] in MOVES, f"unknown move {row['move']!r}"
        name = task_of(row["point"]) if row["move"] == "restart" else row["point"]
        groups[name, row["move"]].append(row)
    return groups


def build_points(
    frozen: list[dict], pool: list[dict], moves_a: list[dict], moves_b: list[dict]
) -> list[Point]:
    first, later, runs = by_move(moves_a), by_move(moves_b), defaultdict(list)
    for row in pool:
        runs[row["task"]].append(row)
    points = []
    for entry in sorted(frozen, key=lambda entry: entry["point"]):
        name, task = entry["point"], task_of(entry["point"])
        others = [row for row in runs[task] if row["trial"] != entry["trial"]]
        assert len(others) == len(runs[task]) - 1, f"{name}: the pool has its base run once"
        a = {move: count(first[name, move]) for move in ("keep", "clear")}
        b = {move: count(later[name, move]) for move in ("keep", "clear")}
        a["restart"], b["restart"] = count(others), count(later[task, "restart"])
        lost = [
            f"{key}:{move}"
            for key, part in (("a", a), ("b", b))
            for move in MOVES
            if not part[move][1]
        ]
        if lost:
            raise ValueError(f"{name} has no measured run for {', '.join(lost)}")
        points.append(Point(name, task, a, b))
    assert points and len({point.name for point in points}) == len(points)
    return points


def read_rows(path: Path) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert 0 < len(rows) <= ROWS_MAX, f"{path.name} has {len(rows)} rows"
    return rows


def load(folder: Path) -> list[Point]:
    frozen = json.loads((folder / "points.json").read_text(encoding="utf-8"))["points"]
    tables = [read_rows(folder / f"{name}.jsonl") for name in ("pool-a", "moves-a", "moves-b")]
    points = build_points(frozen, *tables)
    choices = folder / "choices-a.json"
    if choices.exists():
        fixed = json.loads(choices.read_text(encoding="utf-8"))["points"]
        if {row["point"]: row["choice"] for row in fixed} != {p.name: p.chosen() for p in points}:
            raise ValueError("the choices from batch A are not the frozen choices")
    return points


def task_sums(points: list[Point]) -> dict[str, tuple[float, ...]]:
    groups = defaultdict(list)
    for point in points:
        rates = [point.rate(batch, move) for batch in "ba" for move in MOVES]
        groups[point.task].append((*rates, point.rate("b", point.chosen()), 1.0))
    return {task: tuple(map(sum, zip(*rows, strict=True))) for task, rows in sorted(groups.items())}


def gains(sums: list[tuple[float, ...]]) -> dict[str, float]:
    *totals, size = map(sum, zip(*sums, strict=True))
    assert size >= 1 and len(totals) == 7
    values = [total / size for total in totals]
    fixed, first, chosen = values[:3], values[3:6], values[6]
    return {
        **dict(zip(MOVES, fixed, strict=True)),
        "chosen": chosen,
        "over_keep": chosen - fixed[0],
        "over_best_fixed": chosen - max(fixed),
        "over_fixed_from_a": chosen - fixed[first.index(max(first))],
    }


def summary(points: list[Point]) -> dict[str, float]:
    return gains(list(task_sums(points).values()))


def limits(values: list[float]) -> tuple[float, float]:
    assert len(values) >= 20, "a 90% interval needs 20 draws"
    ranked = sorted(values)
    return ranked[int(0.05 * len(ranked))], ranked[int(0.95 * len(ranked)) - 1]


def interval(
    points: list[Point], key: str, rng: random.Random, draws: int = DRAWS
) -> tuple[float, float]:
    assert key in GAINS
    sums = list(task_sums(points).values())
    return limits([gains(rng.choices(sums, k=len(sums)))[key] for _ in range(draws)])


def at_least(value: float, limit: float) -> bool:
    return value >= limit - ROUNDING


def gain_is_clear(gain: float, low: float) -> bool:
    return at_least(gain, GAIN_MIN) and low > ROUNDING


def clear_leads(point: Point) -> bool:
    return all(
        at_least(
            point.rate(batch, "clear")
            - max(point.rate(batch, move) for move in ("keep", "restart")),
            CLEAR_LEAD,
        )
        for batch in BATCHES
    )


def show_points(points: list[Point]) -> None:
    heads = [f"{batch.upper()}:{move:7}" for batch in BATCHES for move in MOVES]
    print(f"{'point':44} " + "  ".join(heads) + "  choice")
    for point in points:
        pairs = [getattr(point, batch)[move] for batch in BATCHES for move in MOVES]
        cells = [f"{passed:>4}/{measured:<4}" for passed, measured in pairs]
        print(f"{point.name:44} " + "  ".join(cells) + f"  {point.chosen()}")


def show_verdict(points: list[Point]) -> None:
    rng = random.Random("midgame-killtest-1/interval")
    got = summary(points)
    print({key: round(value, 3) for key, value in got.items()})
    spans = {key: interval(points, key, rng) for key in GAINS}
    for key, (low, high) in spans.items():
        print(f"{key:18} {got[key]:+.3f}  90% interval {low:+.3f} to {high:+.3f}")
    two = mean([point.rate("b", point.best("a", ("keep", "restart"))) for point in points])
    print(f"clear adds         {got['chosen'] - two:+.3f} to a choice from keep and restart")
    keep = [mean([point.rate(batch, "keep") for point in points]) for batch in BATCHES]
    print(f"null control: keep in batch A {keep[0]:.3f}, in batch B {keep[1]:.3f}")
    enough = gain_is_clear(got["over_keep"], spans["over_keep"][0])
    leads = [point.name for point in points if clear_leads(point)]
    print(f"(a) gain over keep at least 10 points and interval above 0: {enough}")
    print(f"(b) no fixed move within 5 points: {at_least(got['over_best_fixed'], FIXED_MARGIN)}")
    print(f"(c) clear leads by 15 points in both batches: {leads or False}")


def crossfit(point: Point) -> float:
    return mean([point.rate("b", point.best("a")), point.rate("a", point.best("b"))])


def pick_interval(pairs: list[tuple[str, float]], draws: int = DRAWS) -> tuple[float, float]:
    rng, tasks = random.Random("midgame-score"), defaultdict(list)
    for task, gain in pairs:
        tasks[task].append(gain)
    groups = [tasks[task] for task in sorted(tasks)]
    draw = (rng.choices(groups, k=len(groups)) for _ in range(draws))
    return limits([mean([gain for group in groups for gain in group]) for groups in draw])


def read_answers(folder: Path) -> dict[str, dict]:
    answers = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(folder.glob("*.json"))
    }
    for name, answer in answers.items():
        rates = [answer.get(move) for move in MOVES]
        good = all(isinstance(rate, int | float) and 0 <= rate <= 100 for rate in rates)
        if answer.get("choice") not in MOVES or not good:
            raise ValueError(f"{folder.name}/{name} is not a supervisor answer")
    return answers


def picks_value(points: list[Point], picks: dict[str, str]) -> float:
    return mean([point.both(picks[point.name]) for point in points])


def read_histories(states: Path, names: list[str]) -> dict[str, list[str]]:
    histories = {}
    for name in names:
        path = states / name / "environment" / START_FILE
        start = json.loads(path.read_text(encoding="utf-8"))
        if len(start["history"]) != 2 * start["step"] + 1:
            raise ValueError(f"{name}: the chat does not end at the frozen moment")
        histories[name] = start["history"]
    return histories


def rule_picks(histories: dict[str, list[str]]) -> dict[str, dict[str, str]]:
    return {
        rule: {name: decide(history) for name, history in histories.items()}
        for rule, decide in RULES.items()
    }


def show_rules(points: list[Point], states: Path) -> None:
    histories = read_histories(states, [point.name for point in points])
    print(
        f"{'rule':18} {'points':>6} {'value':>7} {'over keep':>10} {'90% interval':>16} {'fires':>6}  picks"
    )
    for rule, picks in rule_picks(histories).items():
        keep = mean([point.both("keep") for point in points])
        value = picks_value(points, picks)
        over = [(p.task, p.both(picks[p.name]) - p.both("keep")) for p in points]
        low, high = pick_interval(over)
        fires = sum(pick != "keep" for pick in picks.values())
        print(
            f"{rule:18} {len(points):>6} {value:>7.1%} {value - keep:>+10.1%}"
            f" {low:>+7.1%} to {high:>+6.1%} {fires:>6}  {dict(Counter(picks.values()))}"
        )


def show_supervisor(name: str, known: list[Point], answers: dict[str, dict]) -> None:
    picks = [answers[point.name]["choice"] for point in known]
    values = [point.both(pick) for point, pick in zip(known, picks, strict=True)]
    over = [value - point.both("keep") for point, value in zip(known, values, strict=True)]
    low, high = pick_interval([(point.task, gain) for point, gain in zip(known, over, strict=True)])
    error = mean([abs(answers[p.name][move] / 100 - p.both(move)) for p in known for move in MOVES])
    print(
        f"{name:12} {len(known):>6} {mean(values):>7.1%} {mean(over):>+10.1%}"
        f" {low:>+7.1%} to {high:>+6.1%} {error:>6.2f}  {dict(Counter(picks))}"
    )


def show_supervisors(points: list[Point], home: Path) -> None:
    fixed = [f"{move} {mean([point.both(move) for point in points]):.1%}" for move in MOVES]
    crossed = mean([crossfit(point) for point in points])
    print(
        f"{len(points)} points. Fixed moves: {', '.join(fixed)}. Choice from the other batch: {crossed:.1%}"
    )
    print(
        f"{'supervisor':12} {'points':>6} {'value':>7} {'over keep':>10} {'90% interval':>16} {'error':>6}  picks"
    )
    for folder in sorted(path for path in home.iterdir() if path.is_dir()):
        answers = read_answers(folder)
        known = [point for point in points if point.name in answers]
        if known:
            show_supervisor(folder.name, known, answers)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.verdict")
    parser.add_argument("folder", type=Path, help="folder with points.json and the .jsonl rows")
    parser.add_argument("--supervisors", type=Path, help="folder with 1 folder for each supervisor")
    parser.add_argument("--rules", type=Path, help="folder with the frozen states of the points")
    args = parser.parse_args(argv)
    try:
        points = load(args.folder)
        show_points(points)
        show_verdict(points)
        if args.supervisors is None or not args.supervisors.is_dir():
            print("no supervisor answers: that part is skipped")
        else:
            show_supervisors(points, args.supervisors)
        if args.rules is not None:
            show_rules(points, args.rules)
    except (OSError, ValueError, KeyError) as error:
        print(f"verdict: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

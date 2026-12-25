import contextlib
import copy
import io
import itertools
import json
import math
import random
import tempfile
from collections import Counter
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from midgame import spread
from midgame._sim_fakes import Result
from midgame.spread import BOTH, FAMILIES, KINDS, PASSES_KEY, RUNS, TASKS, Cell, Moment, Task

PILOTS = 2
SHUFFLES = 12
TESTS = 4000
SPAN = 0.207
BASES = {"both 56%": (0.5625, 0.5625), "75% and 58%": (0.75, 0.5833)}
SCALES = {"both 56%": (0.0, 0.1018, 0.2152), "75% and 58%": (0.0, 0.1042, 0.2241)}
TRUE_POINTS = (0, 10, 20)
EXPECTED = {"both 56%": (0.871, 0.545, 0.038), "75% and 58%": (0.891, 0.547, 0.032)}
TOLERANCES = (0.03, 0.04, 0.015)
LOST_FAMILY_MAX = 16
Rows = list[dict]
Rates = dict[str, tuple[float, float, float]]


def draw_rates(rng: random.Random, bases: tuple[float, float], scale: float) -> Rates:
    rates = {}
    for family, base in zip(FAMILIES, bases, strict=True):
        for place in range(TASKS):
            middle = min(0.95, max(0.05, rng.gauss(base, SPAN)))
            keeps = [min(1.0, max(0.0, middle + scale * rng.gauss(0.0, 1.0))) for _ in range(2)]
            rates[f"{family}-level{place}"] = (keeps[0], keeps[1], middle)
    return rates


def passes(rng: random.Random, runs: int, odds: float) -> int:
    return sum(rng.random() < odds for _ in range(runs))


def make_row(task: str, state: str, kind: str, serial: int, reward: float) -> dict:
    move, start = next(pair for pair, name in KINDS.items() if name == kind)
    row: dict = {"job": f"pilot-b{serial % 8 + 1}", "attempt": 1, "trial": f"{state}__{serial}"}
    row |= {"task": task, "state": state, "move": move, "start": start, "reward": reward}
    row |= {"family": task.split("-")[0], "graded": True}
    return row | {"unmeasured_reason": None, "exception_type": None}


def make_rows(rng: random.Random, rates: Rates, told: bool) -> Rows:
    rows: Rows = []
    for task, (first, second, base) in rates.items():
        steps = rng.sample(range(1, 13), 2)
        cells = [(f"{task}-run{n}-s{step}", "keep") for n, step in enumerate(steps)]
        cells += [(f"{task}-run0-s0", "restart"), (task, "original")]
        for (state, kind), odds in zip(cells, (first, second, base, base), strict=True):
            solved = rng.random() < 0.25
            for _ in range(RUNS[kind]):
                row = make_row(task, state, kind, len(rows), float(rng.random() < odds))
                rows.append(row | ({PASSES_KEY: solved} if told and kind == "keep" else {}))
    return rows


def lose(rng: random.Random, row: dict) -> None:
    row |= {"graded": False, "reward": rng.choice((0.0, 0.0, None))}
    row |= rng.choice(
        (
            {"unmeasured_reason": "exception", "exception_type": "AgentTimeoutError"},
            {"unmeasured_reason": "disk", "exception_type": None},
            {"unmeasured_reason": "missing", "exception_type": None, "trial": None},
        )
    )


def plant_losses(rng: random.Random, rows: Rows) -> int:
    chosen = rng.sample(rows, rng.randint(1, 12))
    added = 0
    for row in chosen:
        again = copy.deepcopy(row)
        lose(rng, row)
        if rng.random() < 0.5:
            added += 1
            again |= {
                "job": "pilot-again-1",
                "attempt": 2,
                "trial": f"{row['state']}__again{added}",
            }
            rows.append(again)
    return len(chosen) - added


def cells_of(rows: Rows) -> dict[str, Cell]:
    graded = Counter(row["state"] for row in rows if row["graded"])
    good = Counter(row["state"] for row in rows if row["graded"] and row["reward"] == 1)
    return {state: (good[state], graded[state]) for state in sorted({row["state"] for row in rows})}


def second_spread(rows: Rows, families: tuple[str, ...], unsolved: bool) -> Fraction | None:
    cells, total, freedom = cells_of(rows), Fraction(0), 0
    for family in families:
        places = sorted(
            {
                (row["state"], row["task"])
                for row in rows
                if (row["family"], row["move"]) == (family, "keep")
                and not (unsolved and row[PASSES_KEY])
            }
        )
        starts = {task: cells[f"{task}-run0-s0"] for _, task in places}
        for (one, task), (two, other) in itertools.combinations(places, 2):
            gap = share(cells[one]) - share(cells[two])
            error = wobble(cells[one]) + wobble(cells[two])
            if task != other:
                gap -= share(starts[task]) - share(starts[other])
                error += wobble(starts[task]) + wobble(starts[other])
            total += (gap * gap - error) / len(places)
        freedom += max(len(places) - 1, 0)
    return total / freedom if freedom else None


def share(cell: Cell) -> Fraction:
    return Fraction(*cell)


def wobble(cell: Cell) -> Fraction:
    value = share(cell)
    return value * (1 - value) / (cell[1] - 1)


def plan_formula(rows: Rows) -> Fraction:
    cells = cells_of(rows)
    keep = [wobble(cells[s]) for s in sorted({r["state"] for r in rows if r["move"] == "keep"})]
    restart = [wobble(cell) for state, cell in cells.items() if state.endswith("-s0")]
    assert len(keep) == 24 and len(restart) == 12
    return sum(keep, Fraction(0)) / 24 + Fraction(10, 11) * sum(restart, Fraction(0)) / 12


def second_score(rows: Rows, families: tuple[str, ...]) -> float:
    cells, over, width = cells_of(rows), Fraction(0), Fraction(0)
    for task in sorted({row["task"] for row in rows if row["family"] in families}):
        mine = [cells[state] for state in cells if state.startswith(f"{task}-")]
        passed, runs = (sum(column) for column in zip(*mine, strict=True))
        odds, sizes = Fraction(passed, runs), [graded for _, graded in mine]
        assert len(mine) == 3
        over += sum((good - graded * odds) ** 2 for good, graded in mine)
        over -= sum(n * odds * (1 - odds) * (runs - n) / (runs - 1) for n in sizes)
        width += spread.shuffled((sizes[0], sizes[1], sizes[2]), passed)[1]
    return float(over) / math.sqrt(width)


def check_numbers(result: Result, rows: Rows, whole: bool, told: bool) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.numbers", invariant, good, detail)

    found = spread.report(rows)
    cells = cells_of(rows)
    for name, group in found["groups"].items():
        families = FAMILIES if name == BOTH else (name,)
        for key, unsolved in (("spread", False), ("spread_without_already_pass", True)):
            if unsolved and not told:
                require("an_untold_key_gives_no_number", group[key] is None)
                continue
            wanted, got = second_spread(rows, families, unsolved), group[key]
            same = got is None if wanted is None else got is not None and got.excess == wanted
            require("a_second_calculation_agrees", same, (name, key, wanted))
            if got is not None:
                zero = got.points == 0
                require("the_spread_is_0_when_v_is_below_n", zero == (got.variance <= got.noise))
        score, wanted = group["shuffle_score"], second_score(rows, families)
        near = score is not None and abs(score - wanted) < 1e-9
        require("a_second_shuffle_score_agrees", near, (score, wanted))
        mine = [row for row in rows if row["family"] in families]
        lost = sum(row["attempt"] == 1 for row in mine) - sum(row["graded"] for row in mine)
        require("each_lost_run_is_counted", group["lost"]["all"][0] == lost, group["lost"])
    if whole:
        noise = found["groups"][BOTH]["spread"].noise
        require("the_noise_is_the_formula_of_the_plan", noise == plan_formula(rows), noise)
    for row in found["moments"]:
        same = row["keep"] == cells[row["moment"]]
        require("an_unmeasured_run_is_no_failure", same, (row, cells[row["moment"]]))
    check_line(result, rows, found)


def check_line(result: Result, rows: Rows, found: dict) -> None:
    excess = second_spread(rows, FAMILIES, False)
    assert excess is not None
    pooled = []
    for kind in ("snapshot", "original"):
        mine = [r for r in rows if r["graded"] and (r["move"], r["start"]) == ("restart", kind)]
        pooled.append(Fraction(sum(row["reward"] == 1 for row in mine), len(mine)))
    wanted = "do not buy" if excess < Fraction(1, 100) else "go on"
    if abs(pooled[0] - pooled[1]) > Fraction(3, 20):
        wanted = "no result"
    seen = (wanted, found["result"], found["reason"])
    result.require("spread.line", "the_line_follows_the_rule", found["result"] == wanted, seen)


def drop(rows: Rows, unwanted: Callable[[dict], bool]) -> None:
    rows[:] = [row for row in rows if not unwanted(row)]


def add_task(rows: Rows, task: str, name: str) -> None:
    for row in [row for row in rows if row["task"] == task]:
        state, trial = (row[key].replace(task, name, 1) for key in ("state", "trial"))
        rows.append({**row, "task": name, "state": state, "trial": trial})


def bad_rows(kind: str, rng: random.Random, rows: Rows) -> None:
    row = rng.choice([row for row in rows if row["move"] == "keep"])
    task, state = row["task"], row["state"]
    changes: dict[str, dict] = {
        "unknown_move": {"move": rng.choice(("clear", "pool", "as it is", "KEEP"))},
        "unknown_family": {"family": "cobol"},
        "keep_from_original": {"start": "original"},
        "other_family": {"family": next(name for name in FAMILIES if name != row["family"])},
        "graded_without_reward": {"reward": None},
        "lost_run_as_graded_fail": {"reward": 0.0, "unmeasured_reason": "exception"},
        "late_step": {"state": f"{task}-run0-s13"},
        "repeat_without_loss": {"attempt": 2, "trial": f"{state}__extra"},
        "bad_flag": {PASSES_KEY: "yes"},
    }
    if kind == "duplicate_row":
        rows.insert(rng.randrange(len(rows)), dict(row))
    elif kind == "seventeenth_run":
        rows.append({**row, "trial": f"{state}__extra"})
    elif kind == "repeat_without_loss":
        rows.append({**row, **changes[kind]})
    elif kind == "missing_run":
        rows.remove(row)
    elif kind == "missing_key":
        del row[rng.choice(("start", "family", "graded", "attempt"))]
    elif kind == "missing_cell":
        place = (rng.choice(("snapshot", "original")), task)
        drop(rows, lambda r: r["move"] == "restart" and (r["start"], r["task"]) == place)
    elif kind == "one_moment":
        drop(rows, lambda r: r["state"] == state)
    elif kind == "five_tasks":
        drop(rows, lambda r: r["task"] == task)
    elif kind == "seven_tasks":
        add_task(rows, task, f"{row['family']}-level7")
    elif kind == "missing_family":
        drop(rows, lambda r: r["family"] == row["family"])
    else:
        row |= changes[kind]


SPREAD_FAULTS = (
    *("duplicate_row", "seventeenth_run", "repeat_without_loss", "missing_run", "missing_key"),
    *("missing_cell", "one_moment", "five_tasks", "seven_tasks", "missing_family", "unknown_move"),
    *("unknown_family", "keep_from_original", "other_family", "graded_without_reward"),
    *("lost_run_as_graded_fail", "late_step", "bad_flag"),
    *("lost_run", "other_order", "too_many_lost", "small_cell", "image_fault"),
)
REFUSED = SPREAD_FAULTS[:18]


def check_refusals(result: Result, rng: random.Random, rows: Rows) -> None:
    for kind in REFUSED:
        changed = copy.deepcopy(rows)
        bad_rows(kind, rng, changed)
        rng.shuffle(changed)
        result.faults[kind] += 1
        try:
            found = spread.report(changed)["result"]
        except ValueError as error:
            result.require("spread.refuse", "a_refusal_names_its_reason", bool(str(error)), kind)
            continue
        result.require("spread.refuse", "a_bad_export_is_refused", False, (kind, found))


def check_no_result(result: Result, rng: random.Random, rows: Rows) -> None:
    family = rng.choice(FAMILIES)
    for kind, lost, wanted in (
        ("too_many_lost", LOST_FAMILY_MAX + 1, f"{family} lost 17 of 336 runs"),
        ("lost_run", LOST_FAMILY_MAX, ""),
        ("small_cell", 11, "fewer than 6 graded runs"),
        ("image_fault", 0, "the image check differs"),
    ):
        changed = copy.deepcopy(rows)
        mine = [row for row in changed if row["family"] == family and row["start"] == "snapshot"]
        cells = [mine[at : at + 16] for at in range(0, len(mine), 16)]
        chosen = cells[0][:lost] if kind == "small_cell" else [cell[0] for cell in cells]
        if kind in ("too_many_lost", "lost_run"):
            chosen = [row for cell in cells for row in cell[:2]][:lost]
        for row in chosen if lost else ():
            lose(rng, row)
        for row in changed if kind == "image_fault" else ():
            row["reward"] = float(row["start"] == "snapshot") if row["move"] == "restart" else 1.0
        found = spread.report(changed)
        lost_text = "of 336 runs, more than 5%" in found["reason"]
        good = wanted in found["reason"] and found["result"] == "no result" if wanted else True
        result.faults[kind] += 1
        result.require(
            "spread.limits", "a_broken_pilot_has_no_result", good, (kind, found["reason"])
        )
        same = lost_text == (kind == "too_many_lost")
        result.require(
            "spread.limits", "exactly_5_percent_is_allowed", same, (kind, found["reason"])
        )


def check_order(result: Result, rng: random.Random, rows: Rows) -> None:
    texts = []
    for _ in range(3):
        texts.append(json.dumps(spread.report(rows), default=spread.exact))
        rows = rng.sample(rows, len(rows))
        result.faults["other_order"] += 1
    result.require("spread.order", "the_order_of_rows_changes_nothing", len(set(texts)) == 1)


def run_tool(arguments: list[str]) -> tuple[int, list[str], str]:
    printed, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(errors):
        code = spread.main(arguments)
    return code, printed.getvalue().splitlines(), errors.getvalue()


def check_tool(result: Result, rows: Rows) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.tool", invariant, good, detail)

    with tempfile.TemporaryDirectory(prefix="midgame-spread-") as home:
        path = Path(home) / "pilot.jsonl"
        out = path.with_name("pilot.jsonl.spread.json")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        found = spread.report(rows)
        for _ in range(2):
            code, lines, errors = run_tool(["check", str(path), "--out"])
            last = f"RESULT: {found['result']}: {found['reason']}"
            require("a_good_export_ends_with_its_result", (code, lines[-1]) == (0, last), errors)
        saved = json.loads(out.read_text(encoding="utf-8"))
        excess = Fraction(saved["groups"][BOTH]["spread"]["V_minus_N"])
        same = excess == found["groups"][BOTH]["spread"].excess
        require("the_file_has_the_exact_numbers", same, excess)
        code, _, errors = run_tool(["check", str(path), "--out", "--limit-points", "12.5"])
        require("an_old_result_is_not_replaced", code == 1 and "exists" in errors, errors)
        whole = path.read_text(encoding="utf-8")
        for text in ("", "[" * 25_000, whole[:-40], whole.replace("0.0", "NaN", 1), "7\n" * 3000):
            path.write_text(text, encoding="utf-8")
            code, lines, errors = run_tool(["check", str(path)])
            good = code == 1 and lines == ["RESULT: no result: the input is refused"]
            require("a_broken_file_is_refused", good and "spread:" in errors, (code, errors))


def check_shuffle(result: Result, rng: random.Random) -> None:
    sizes = (rng.randint(1, 3), rng.randint(1, 3), rng.randint(1, 3))
    runs = sum(sizes)
    passed, values = rng.randint(0, runs), []
    for chosen in itertools.combinations(range(runs), passed):
        ends = (0, sizes[0], sizes[0] + sizes[1], runs)
        parts = [sum(a <= n < b for n in chosen) for a, b in itertools.pairwise(ends)]
        mean = Fraction(passed, runs)
        values.append(sum((k - n * mean) ** 2 for k, n in zip(parts, sizes, strict=True)))
    center = sum(values, Fraction(0)) / len(values)
    width = sum(((value - center) ** 2 for value in values), Fraction(0)) / len(values)
    found = spread.shuffled(sizes, passed)
    good = found == (center, width)
    result.require("spread.shuffle", "each_shuffle_counts_once", good, (sizes, passed, found))


def check_edges(result: Result) -> None:
    for excess, wanted in ((Fraction(1, 100), "go on"), (Fraction(99, 10_000), "do not buy")):
        got = spread.decide(spread.Spread(24, excess, Fraction(0)), Fraction(10), [])
        result.require("spread.edges", "exactly_10_points_goes_on", got[0] == wanted, got)


def spread_world(result: Result) -> None:
    rng = random.Random(f"midgame-spread/{result.seed}")
    check_edges(result)
    for _ in range(PILOTS):
        told, scale = rng.random() < 0.7, rng.choice((0.0, 0.05, 0.1, 0.2, 0.4))
        rows = make_rows(rng, draw_rates(rng, rng.choice(list(BASES.values())), scale), told)
        check_numbers(result, rows, True, told)
        check_refusals(result, rng, rows)
        check_no_result(result, rng, rows)
        damaged = copy.deepcopy(rows)
        left = plant_losses(rng, damaged)
        result.faults["lost_run"] += 1
        check_numbers(result, damaged, False, told)
        check_order(result, rng, damaged)
        for _ in range(SHUFFLES):
            check_shuffle(result, rng)
        lines = [spread.report(part)["result"] for part in (rows, damaged)]
        result.events.append(["spread", told, scale, left, lines])
    check_tool(result, damaged)
    result.scenarios += PILOTS


def planted_moments(rng: random.Random, rates: Rates) -> list[Moment]:
    moments = []
    for name, (first, second, base) in rates.items():
        restart = (passes(rng, 16, base), 16)
        task = Task(name, name.split("-")[0], restart, (0, 8))
        for place, odds in enumerate((first, second)):
            keep = (passes(rng, 16, odds), 16)
            moments.append(Moment(f"{name}-run{place}-s1", task, keep, None))
    return moments


def true_spread(rng: random.Random, bases: tuple[float, float], scale: float) -> float:
    total, size = 0.0, 0
    for family in range(len(FAMILIES)):
        leads = []
        for _ in range(500):
            mine = draw_rates(rng, bases, scale)
            part = [rates for name, rates in mine.items() if name.startswith(FAMILIES[family])]
            leads += [keep - rates[2] for rates in part for keep in rates[:2]]
        center = math.fsum(leads) / len(leads)
        total += math.fsum((lead - center) ** 2 for lead in leads)
        size += len(leads)
    return 100 * math.sqrt(total / size)


def measure_spread(seed: int, result: Result) -> dict:
    table: dict[str, dict] = {}
    for label, bases in BASES.items():
        for place, points in enumerate(TRUE_POINTS):
            rng, scale = (
                random.Random(f"midgame-spread/{seed}/{label}/{points}"),
                SCALES[label][place],
            )
            true, stops, total = true_spread(rng, bases, scale), 0, 0.0
            for _ in range(TESTS):
                found = spread.spread_of(planted_moments(rng, draw_rates(rng, bases, scale)))
                assert found is not None
                stops += spread.decide(found, spread.PLAN_LIMIT, [])[0] == "do not buy"
                total += float(found.excess)
            row = {"true_points": round(true, 2), "stops": stops, "tests": TESTS}
            row["mean_excess"] = round(10_000 * total / TESTS, 1)
            table[f"{label}, {points}"] = row
            step, wanted = f"spread.rate {label}, {points}", EXPECTED[label][place]
            near = abs(stops / TESTS - wanted) <= TOLERANCES[place]
            result.require(step, "the_rate_is_near_the_other_simulation", near, (row, wanted))
            close = abs(true - points) <= 1
            result.require(step, "the_planted_spread_is_the_true_spread", close, true)
    result.scenarios += TESTS * len(table)
    return table

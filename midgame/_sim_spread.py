import contextlib
import copy
import io
import itertools
import json
import math
import random
import statistics
import tempfile
from collections import Counter
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from midgame import spread
from midgame._sim_fakes import Result
from midgame._sim_spread_rows import (
    Rates,
    Rows,
    bad_design,
    bad_rows,
    draw_rates,
    lose,
    make_rows,
    planned_tasks,
    plant_losses,
    text_of,
    write_export,
)
from midgame.export_mark import mark_of
from midgame.spread import BOTH, FAMILIES, PASSES_KEY
from midgame.spread_design import Cell, Moment, Task, build_design, read_lines

PILOTS = 2
REFUSED = "RESULT: no result: the input is refused"
SHUFFLES = 12
FILLS = 6
TESTS = 4000
BASES = {"both 56%": (0.5625, 0.5625), "75% and 58%": (0.75, 0.5833)}
SCALES = {"both 56%": (0.0, 0.1018, 0.2152), "75% and 58%": (0.0, 0.1042, 0.2241)}
TRUE_POINTS = (0, 10, 20)
EXPECTED = {"both 56%": (0.871, 0.545, 0.038), "75% and 58%": (0.891, 0.547, 0.032)}
TOLERANCES = (0.03, 0.04, 0.015)
BAD_ROWS = (
    *("duplicate_row", "extra_run", "repeat_of_a_grade", "missing_run", "missing_key"),
    *("missing_cell", "missing_task", "missing_family", "unknown_move", "unknown_family"),
    *("other_family", "exchanged_families", "keep_from_original", "origin_as_snapshot"),
    *("graded_without_reward", "lost_run_as_graded_fail", "other_state", "other_block"),
    *("repeat_in_other_block", "repeat_in_other_slot", "skipped_attempt", "fourth_attempt"),
    *("bad_flag", "reward_over_1", "reward_as_text", "lost_run_with_reward_2"),
)
BAD_DESIGNS = (
    *("other_family", "missing_run", "same_slot", "other_block", "origin_restart", "late_step"),
    *("five_tasks", "same_state", "extra_key", "slot_as_text"),
)
SPREAD_FAULTS = (*BAD_ROWS, "bad_design", "lost_run", "other_order", "family_stop", "image_fault")
Counts = dict[str, int]


def fill(rng: random.Random, rows: Rows, side: int | None) -> Counts:
    last = {}
    for row in sorted(rows, key=lambda row: row["attempt"]):
        last[row["block"], row["slot"]] = row
    passed: Counter = Counter()
    for row in last.values():
        guess = rng.randint(0, 1) if side is None else side
        passed[row["state"]] += row["reward"] if row["graded"] else guess
    return passed


def noise(passed: int) -> Fraction:
    rate = Fraction(passed, 16)
    return rate * (1 - rate) / 15


def places_of(rows: Rows, families: tuple[str, ...], unsolved: bool) -> list[tuple[str, str, str]]:
    keeps = [row for row in rows if row["move"] == "keep" and row["family"] in families]
    mine = {
        (row["family"], row["task"], row["state"])
        for row in keeps
        if not (unsolved and row[PASSES_KEY])
    }
    return sorted(mine)


def wobble_of(rows: Rows) -> Callable[[str], Fraction]:
    good = Counter((r["state"], r["block"]) for r in rows if r["graded"] and r["reward"] == 1)

    def wobble(state: str) -> Fraction:
        rates = [Fraction(good[state, block], 2) for block in range(1, 9)]
        return statistics.variance(rates) / 8

    return wobble


def second_spread(
    passed: Counts,
    places: list[tuple[str, str, str]],
    wobble: Callable[[str], Fraction] | None = None,
) -> Fraction | None:
    def error_of(state: str) -> Fraction:
        return noise(passed[state]) if wobble is None else wobble(state)

    sizes, total = Counter(family for family, _, _ in places), Fraction(0)
    for (family, task, one), (group, other, two) in itertools.combinations(places, 2):
        if family != group:
            continue
        gap = Fraction(passed[one] - passed[two], 16)
        error = error_of(one) + error_of(two)
        if task != other:
            starts = [f"{name}-run0-s0" for name in (task, other)]
            gap -= Fraction(passed[starts[0]] - passed[starts[1]], 16)
            error += error_of(starts[0]) + error_of(starts[1])
        total += (gap * gap - error) / sizes[family]
    freedom = len(places) - len(sizes)
    return total / freedom if freedom > 0 else None


def second_mean(passed: Counts, places: list[tuple[str, str, str]]) -> Fraction:
    leads = [passed[state] - passed[f"{task}-run0-s0"] for _, task, state in places]
    return Fraction(sum(leads), 16 * len(leads))


def plan_formula(passed: Counts, places: list[tuple[str, str, str]]) -> Fraction:
    keep = sum((noise(passed[state]) for _, _, state in places), Fraction(0))
    tasks = sorted({task for _, task, _ in places})
    restart = sum((noise(passed[f"{task}-run0-s0"]) for task in tasks), Fraction(0))
    assert len(places) == 24 and len(tasks) == 12
    return keep / 24 + Fraction(10, 11) * restart / 12


def second_gap(passed: Counts, places: list[tuple[str, str, str]]) -> Fraction:
    tasks = sorted({task for _, task, _ in places})
    restart, original = (
        sum(passed[f"{task}{end}"] for task in tasks) for end in ("-run0-s0", "-origin-s0")
    )
    return Fraction(restart, 16 * len(tasks)) - Fraction(original, 8 * len(tasks))


def second_outcome(passed: Counts, places: list[tuple[str, str, str]]) -> str:
    if abs(second_gap(passed, places)) > Fraction(3, 20):
        return spread.OUTCOMES[2]
    excess = second_spread(passed, places)
    assert excess is not None
    return "do not buy" if excess < Fraction(1, 100) else "go on"


def cells_of(rows: Rows) -> dict[str, tuple[int, int]]:
    graded = Counter(row["state"] for row in rows if row["graded"])
    good = Counter(row["state"] for row in rows if row["graded"] and row["reward"] == 1)
    return {state: (good[state], graded[state]) for state in sorted({row["state"] for row in rows})}


def second_score(rows: Rows, families: tuple[str, ...]) -> float | None:
    cells, over, width = cells_of(rows), Fraction(0), Fraction(0)
    for task in sorted({row["task"] for row in rows if row["family"] in families}):
        mine = [
            cells[state]
            for state in cells
            if state.startswith(f"{task}-") and not state.endswith("-origin-s0")
        ]
        passed, runs = (sum(column) for column in zip(*mine, strict=True))
        odds, sizes = Fraction(passed, runs), [graded for _, graded in mine]
        assert len(mine) == 3
        over += sum((good - graded * odds) ** 2 for good, graded in mine)
        over -= sum(n * odds * (1 - odds) * (runs - n) / (runs - 1) for n in sizes)
        width += spread.shuffled((sizes[0], sizes[1], sizes[2]), passed)[1]
    return float(over) / math.sqrt(width) if width else None


def inside(span: tuple[Fraction, Fraction], value: Fraction) -> bool:
    return span[0] <= value <= span[1]


def check_blocks(result: Result, rows: Rows, name: str, found: dict) -> None:
    group, families = found["groups"][name], FAMILIES if name == BOTH else (name,)
    whole = not any(gone for gone, _ in group["lost"].values())
    told, passed = found["moments"][0][PASSES_KEY] is not None, fill(random.Random(0), rows, 0)
    for key, unsolved in (
        ("spread_with_block_noise", False),
        ("block_noise_without_already_pass", True),
    ):
        wanted, got = None, group[key]
        if whole and (told or not unsolved):
            wanted = second_spread(passed, places_of(rows, families, unsolved), wobble_of(rows))
        same = got is None if wanted is None else got is not None and got.excess == wanted
        result.require(f"spread.{name}", "the_block_noise_agrees", same, (key, wanted, got))


def check_group(result: Result, rng: random.Random, rows: Rows, name: str, found: dict) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require(f"spread.{name}", invariant, good, detail)

    group, families = found["groups"][name], FAMILIES if name == BOTH else (name,)
    told = found["moments"][0][PASSES_KEY] is not None
    whole = not any(gone for gone, _ in group["lost"].values())
    every = places_of(rows, families, False)
    for turn in range(1 if whole else FILLS):
        passed = fill(rng, rows, turn if turn < 2 else None)
        for key, places in (
            ("spread", every),
            ("spread_without_already_pass", places_of(rows, families, True) if told else []),
        ):
            wanted, got = second_spread(passed, places) if places else None, group[key]
            same = got is None if wanted is None else got and inside((got.low, got.high), wanted)
            require("a_second_calculation_agrees", bool(same), (key, wanted, got))
            if whole and got:
                require("whole_data_has_1_spread", got.low == got.high == wanted, (wanted, got))
        mean, gap = second_mean(passed, every), second_gap(passed, every)
        require("the_family_mean_has_its_sign", inside(group["mean_d"], mean), group["mean_d"])
        require("the_image_difference", inside(group["image"]["difference"], gap), gap)
        if whole:
            require("whole_data_has_1_mean", group["mean_d"] == (mean, mean), (mean, group))
            require("whole_data_has_1_image", group["image"]["difference"] == (gap, gap), gap)
    if whole and name == BOTH:
        same = group["spread"].noise == plan_formula(fill(rng, rows, 0), every)
        require("the_noise_is_the_formula_of_the_plan", same, group["spread"])
    score, wanted_score = group["shuffle_score"], second_score(rows, families)
    near = score is wanted_score is None
    if score is not None and wanted_score is not None:
        near = abs(score - wanted_score) < 1e-9
    require("a_second_shuffle_score_agrees", near, (score, wanted_score))
    mine = [row for row in rows if row["family"] in families]
    lost = sum(row["attempt"] == 1 for row in mine) - sum(row["graded"] for row in mine)
    counted = sum(gone for gone, _ in group["lost"].values())
    require("each_unresolved_run_is_counted", counted == lost, group["lost"])
    if name != BOTH:
        stops = any(text.startswith(f"{name} lost {lost} ") for text in found["family_stops"])
        require("a_family_stops_over_5_percent", stops == (lost > 16), found["family_stops"])


def check_numbers(result: Result, rng: random.Random, design: dict, rows: Rows) -> dict:
    found = spread.report(design, rows)
    cells, places = cells_of(rows), places_of(rows, FAMILIES, False)
    for name in found["groups"]:
        check_group(result, rng, rows, name, found)
        check_blocks(result, rows, name, found)
    for row in found["moments"]:
        same = tuple(row["keep"]) == cells[row["moment"]]
        result.require("spread.cells", "an_unmeasured_run_is_no_failure", same, row)
    seen = {second_outcome(fill(rng, rows, side), places) for side in (0, 1, *(None,) * FILLS)}
    counts, outcome = found["completions"], found["result"]
    detail = (sorted(seen), counts, outcome, found["reason"])
    known = counts is None or all(counts[name] for name in seen)
    result.require("spread.line", "each_completion_has_its_outcome", known, detail)
    safe = outcome == "no result" or seen == {outcome}
    result.require("spread.line", "a_word_holds_in_each_completion", safe, detail)
    if not any(gone for gone, _ in found["groups"][BOTH]["lost"].values()):
        wanted = next(iter(seen))
        good = outcome == (wanted if wanted in ("go on", "do not buy") else "no result")
        result.require("spread.line", "the_line_follows_the_rule", good, detail)
    return found


def check_every_completion(result: Result, design: dict, rows: Rows) -> None:
    found, places = spread.report(design, rows), places_of(rows, FAMILIES, False)
    last = {(r["block"], r["slot"]): r for r in sorted(rows, key=lambda r: r["attempt"])}
    open_runs = Counter(row["state"] for row in last.values() if not row["graded"])
    base = fill(random.Random(0), rows, 0)
    outcomes, values = Counter(), []
    states = sorted(open_runs)
    for more in itertools.product(*(range(open_runs[state] + 1) for state in states)):
        passed = Counter(base)
        passed.update(dict(zip(states, more, strict=True)))
        outcomes[second_outcome(passed, places)] += 1
        values.append(second_spread(passed, places))
    same = found["completions"] == {name: outcomes[name] for name in spread.OUTCOMES}
    result.require("spread.safe", "each_completion_counts_once", same, (outcomes, found["reason"]))
    got = found["groups"][BOTH]["spread"]
    same = (got.low, got.high) == (min(values), max(values))
    result.require("spread.safe", "the_ends_are_reached", same, got)


def check_refusals(result: Result, rng: random.Random, design: dict, rows: Rows) -> None:
    for kind in (*BAD_ROWS, *(f"design: {name}" for name in BAD_DESIGNS)):
        changed, plan = copy.deepcopy(rows), copy.deepcopy(design)
        if kind.startswith("design: "):
            bad_design(kind.removeprefix("design: "), rng, plan)
            result.faults["bad_design"] += 1
        else:
            bad_rows(kind, rng, changed)
            result.faults[kind] += 1
        rng.shuffle(changed)
        try:
            found = spread.report(plan, changed)["result"]
        except ValueError as error:
            result.require("spread.refuse", "a_refusal_names_its_reason", bool(str(error)), kind)
            continue
        result.require("spread.refuse", "a_bad_export_is_refused", False, (kind, found))


def check_limits(result: Result, rng: random.Random, design: dict, rows: Rows) -> None:
    changed = copy.deepcopy(rows)
    for row in changed:
        row["reward"] = int(row["state"].endswith("-run0-s0")) if row["move"] == "restart" else 1
    result.faults["image_fault"] += 1
    found = check_numbers(result, rng, design, changed)
    good = found["result"] == "no result" and "image check differs by +100.0" in found["reason"]
    result.require("spread.limits", "an_image_fault_has_no_result", good, found["reason"])
    family = rng.choice(FAMILIES)
    for lost in (16, 17):
        changed = copy.deepcopy(rows)
        states = sorted({row["state"] for row in changed if row["family"] == family})
        cells = {state: [row for row in changed if row["state"] == state] for state in states[:3]}
        chosen = [row for mine in cells.values() for row in mine[:6]][:lost]
        for row in chosen:
            lose(rng, row)
        result.faults["family_stop"] += lost == 17
        found = check_numbers(result, rng, design, changed)
        good = len(found["family_stops"]) == (lost == 17)
        result.require("spread.limits", "17_of_336_stop_a_family", good, found["family_stops"])


def check_order(result: Result, rng: random.Random, design: dict, rows: Rows) -> None:
    texts = []
    for _ in range(3):
        texts.append(json.dumps(spread.report(design, rows), default=spread.exact))
        rows = rng.sample(rows, len(rows))
        result.faults["other_order"] += 1
    result.require("spread.order", "the_order_of_rows_changes_nothing", len(set(texts)) == 1)


def run_tool(arguments: list[str]) -> tuple[int, list[str], str]:
    printed, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(errors):
        code = spread.main(arguments)
    return code, printed.getvalue().splitlines(), errors.getvalue()


def check_files(result: Result, design: dict, rows: Rows, home: Path) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.tool", invariant, good, detail)

    tasks, plan, path = (home / name for name in ("tasks.json", "design.json", "pilot.jsonl"))
    out = path.with_name("pilot.jsonl.spread.json")
    tasks.write_text(json.dumps(design["tasks"]), encoding="utf-8")
    seed = str(design["seed"])
    for _ in range(2):
        code, _, errors = run_tool(["design", str(tasks), str(plan), "--seed", seed])
        same = json.loads(plan.read_text(encoding="utf-8")) == design
        require("a_seed_gives_1_design", code == 0 and same, errors)
    code, _, errors = run_tool(["design", str(tasks), str(plan), "--seed", str(int(seed) + 1)])
    require("a_frozen_design_is_not_replaced", code == 1 and "exists" in errors, errors)
    write_export(path, plan, text_of(rows))
    found, use = spread.report(design, read_lines(path.read_bytes())), ["--design", str(plan)]
    for _ in range(2):
        code, lines, errors = run_tool(["check", str(path), *use, "--out"])
        last = [f"RESULT: {found['result']}: {found['reason']}"]
        last += [f"NOTE: {found['noise_note']}"] if found["noise_note"] else []
        last += [f"FAMILY STOP: {text}" for text in found["family_stops"]]
        good = code == 0 and lines[-len(last) :] == last
        require("a_good_export_ends_with_its_result", good, (errors, lines[-2:]))
    saved = json.loads(out.read_text(encoding="utf-8"))
    got, wanted = saved["groups"][BOTH]["spread"], found["groups"][BOTH]["spread"]
    same = [Fraction(end) for end in got["V_minus_N"]] == [wanted.low, wanted.high]
    require("the_file_has_the_exact_numbers", same, got)
    digest = spread.hashlib.sha256(plan.read_bytes()).hexdigest()
    require("the_result_names_its_design", saved["design_sha256"] == digest, digest)
    code, _, errors = run_tool(["check", str(path), *use, "--out", "--limit-points", "12.5"])
    require("an_old_result_is_not_replaced", code == 1 and "exists" in errors, errors)
    whole = path.read_text(encoding="utf-8")
    for text in ("", "[" * 25_000, whole[:-40], whole.replace(": 0,", ": NaN,", 1), "7\n" * 3000):
        write_export(path, plan, text)
        code, lines, errors = run_tool(["check", str(path), *use])
        good = code == 1 and lines == [REFUSED] and "mark" not in errors
        require("a_broken_file_is_refused", good and "spread:" in errors, (code, errors))
    write_export(path, plan, whole)
    check_marks(result, path, use)


def check_marks(result: Result, path: Path, use: list[str]) -> None:
    whole, mark = path.read_text(encoding="utf-8"), mark_of(path)
    ledger, told = path.with_name("ledger.jsonl"), json.loads(mark.read_text(encoding="utf-8"))
    kept = {place: place.read_text(encoding="utf-8") for place in (path, mark, ledger)}
    repeats = [n for n, line in enumerate(whole.splitlines()) if json.loads(line)["attempt"] > 1]
    lines = whole.splitlines(keepends=True)
    cut = "".join(line for number, line in enumerate(lines) if number != max(repeats, default=0))
    for place, text, words in (
        (path, cut, f"the export has {len(lines) - 1} rows, its mark names {len(lines)}"),
        (path, whole.replace('"graded": true', '"graded":  true', 1), "the export is not the one"),
        (ledger, "another ledger\n", "the ledger is not the one"),
        (ledger, None, "is not beside the export"),
        (mark, None, "no completion mark"),
        (mark, f"{len(lines)}\n", "does not have the keys"),
        (mark, json.dumps({**told, "design_sha256": "0" * 64}), "the design is not the one"),
        (mark, json.dumps({**told, "ledger": "../ledger.jsonl"}), "is not beside the export"),
    ):
        place.unlink()
        if text is not None:
            place.write_text(text, encoding="utf-8")
        code, printed, errors = run_tool(["check", str(path), *use])
        good = code == 1 and printed == [REFUSED] and words in errors
        result.require("spread.mark", "a_wrong_mark_is_refused", good, (words, errors))
        place.write_text(kept[place], encoding="utf-8")
    code, _, errors = run_tool(["check", str(path), *use])
    result.require("spread.mark", "a_good_mark_passes", code == 0, errors)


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


def spread_world(result: Result) -> None:
    rng = random.Random(f"midgame-spread/{result.seed}")
    for _ in range(PILOTS):
        told, scale = rng.random() < 0.7, rng.choice((0.0, 0.05, 0.1, 0.2, 0.4))
        rates = draw_rates(rng, rng.choice(list(BASES.values())), scale)
        design = build_design(planned_tasks(rng, list(rates)), rng.getrandbits(32))
        rows = make_rows(rng, design, rates, told)
        first = check_numbers(result, rng, design, rows)
        check_refusals(result, rng, design, rows)
        check_limits(result, rng, design, rows)
        damaged = copy.deepcopy(rows)
        left = plant_losses(rng, damaged)
        result.faults["lost_run"] += 1
        found = check_numbers(result, rng, design, damaged)
        check_every_completion(result, design, damaged)
        check_order(result, rng, design, damaged)
        for _ in range(SHUFFLES):
            check_shuffle(result, rng)
        lines = [part["result"] for part in (first, found)]
        result.events.append(["spread", told, scale, left, lines, found["reason"]])
        with tempfile.TemporaryDirectory(prefix="midgame-spread-") as home:
            check_files(result, design, damaged, Path(home))
    result.scenarios += PILOTS


def passes(rng: random.Random, runs: int, odds: float) -> int:
    return sum(rng.random() < odds for _ in range(runs))


def planted_moments(rng: random.Random, rates: Rates) -> list[Moment]:
    moments = []
    for name, (first, second, base) in rates.items():
        passed = passes(rng, 16, base)
        restart, original = Cell(passed, 16, 16), Cell(passed // 2, 8, 8)
        task = Task(name, name.split("-")[0], restart, original)
        for place, odds in enumerate((first, second)):
            keep = Cell(passes(rng, 16, odds), 16, 16)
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
                moments = planted_moments(rng, draw_rates(rng, bases, scale))
                found = spread.spread_of(moments)
                outcomes = spread.outcomes_of(moments, spread.PLAN_LIMIT)
                assert found is not None and outcomes is not None
                assert found.low == found.high and not outcomes[spread.OUTCOMES[2]]
                stops += outcomes["do not buy"]
                total += float(found.low)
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

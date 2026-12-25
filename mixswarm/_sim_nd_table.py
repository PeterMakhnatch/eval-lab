import contextlib
import copy
import io
import json
import tempfile
from fractions import Fraction
from functools import partial
from pathlib import Path
from random import Random

from midgame._sim_fakes import Result, patched
from mixswarm import nd_recount, nd_rows, nd_show, nd_summary, nd_table
from mixswarm._sim_nd_chain import check_version_6, note_rare
from mixswarm._sim_nd_oracle import ARMS, FLIPS_MAX, check_table, slow_wins_needed
from mixswarm._sim_nd_truth import KINDS, REPLAY, Book, make_book

UNITS_MAX = 14
BIG_FLIPS_MAX = 60
SUM_ROWS = 40
SUM_ROW = {"gained": [1], "lost": []}
RULES = (
    "a lost unit is a join partner",
    "a false told text in a unit lost at a later step",
    "a later told text is false",
    "a message without a call after it",
    "a pending arm",
    "a killed restart replays try 1 of a lost step",
)
TABLE_COVERS = (
    *(f"table unit: {kind}" for kind in KINDS),
    *(f"table rule: {rule}" for rule in RULES),
)


def require(result: Result, name: str, good: bool, detail: object = "") -> None:
    result.require("table", name, good, detail)


def run_tool(folder: Path, out: Path, version: int) -> tuple[int, str, str]:
    words = [
        "--state",
        str(folder / "state"),
        "--runs",
        str(folder / "runs"),
        "--print",
        "--allow-empty",
    ]
    said, warned = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(warned):
        code = nd_table.main([*words, "--out", str(out), "--format", str(version)])
    return code, said.getvalue(), warned.getvalue()


def recount_differs(table: dict, book: Book) -> tuple[int, list[str]]:
    lines: list[str] = []
    return nd_recount.recount(table, book.state, book.runs, lines.append).differs, lines


def recount_cases(result: Result, rng: Random, table: dict, book: Book) -> None:
    differs, lines = recount_differs(table, book)
    require(result, "the_recount_agrees", differs == int(not book.units), lines)
    if not book.units:
        return
    ready = [place for place, row in enumerate(table["units"]) if row["branches"]]
    whole = [place for place in ready if table["units"][place]["state"] == "complete"]
    parts = ["unit"] if not ready else ["unit", "first complete", "branch"]
    for part in parts:
        changed = copy.deepcopy(table)
        place = rng.choice(ready) if ready else 0
        row = changed["units"][place]
        if part == "unit":
            del changed["units"][place]
        elif part == "first complete":
            row.update(first_complete=None, state="running")
        else:
            row["branches"].pop(rng.choice(sorted(row["branches"])))
        differs, _ = recount_differs(changed, book)
        require(result, "the_recount_sees_an_absent_part", differs > 0, (part, place))
    if whole:
        name = table["units"][rng.choice(whole)]["unit"]
        with patched((nd_rows, "lost_from_log", lambda path: {name: ["made up"]})):
            changed = nd_table.table_of(book.state, book.runs)
        differs, _ = recount_differs(changed, book)
        require(result, "the_recount_sees_a_false_state", differs > 0, name)


def long_log_case(result: Result, folder: Path) -> None:
    (folder / nd_recount.LOG).write_text("a line\n" * 3)
    for most in (2, 3):
        with patched((nd_recount, "LOG_LINES_MAX", most)):
            try:
                nd_recount.given_up_steps(folder)
                taken = True
            except AssertionError:
                taken = False
        require(result, "a_too_long_log_stops_the_recount", taken == (most == 3), most)


def sums_case(result: Result, rng: Random) -> None:
    costs = [rng.randrange(1, 90) / 1000 + 0.00004 for _ in range(SUM_ROWS)]
    rows = [{"branches": {"fresh": SUM_ROW | {"extra_usd": round(cost, 4)}}} for cost in costs]
    lines: list[str] = []
    count = nd_recount.Count({}, Path(), lines.append)
    total = count.sums.setdefault("fresh", [0, 0, 0, 0.0])
    for cost in costs:
        count.add(total, (1, 1, 0), cost)
    empty = {"units": 0, "gained": 0, "lost": 0, "extra_usd": 0.0}
    arms = {arm: empty for arm in ARMS}
    nd_recount.compare_totals(count, arms | {"fresh": nd_summary.arm_summary(rows, "fresh")})
    require(result, "many_rows_do_not_drift", count.differs == 0, lines)
    arms.pop("swap")
    before = count.differs
    nd_recount.compare_totals(count, arms | {"fresh": nd_summary.arm_summary(rows, "fresh")})
    require(result, "an_absent_total_of_0_units_is_seen", count.differs == before + 1, lines)


def exact_chance(more: int, less: int) -> Fraction:
    ways = [1]
    for _ in range(more + less):
        ways = [left + right for left, right in zip([0, *ways], [*ways, 0], strict=True)]
    far = abs(more - less)
    hits = sum(count for heads, count in enumerate(ways) if abs(2 * heads - more - less) >= far)
    return Fraction(hits, 2 ** (more + less))


def chance_case(result: Result, rng: Random) -> None:
    flips = rng.randrange(20, BIG_FLIPS_MAX)
    less = rng.randrange(3)
    for wins, losses in ((22, 0), (flips - less, less), (less, flips - less)):
        exact, shown = exact_chance(wins, losses), nd_summary.sign_test(wins, losses)
        good = shown is not None and shown > 0 and abs(Fraction(shown) - exact) <= exact / 10**12
        require(result, "a_small_p_is_never_0", good, (wins, losses, shown))
        text = nd_show.chance(shown)
        good = text == "< 0.000001" if exact < Fraction(1, 10**6) else float(text) > 0
        require(result, "a_small_p_is_never_0", good, (wins, losses, text))


def wins_case(result: Result, rng: Random) -> None:
    flips = rng.randrange(FLIPS_MAX + 1)
    shown, exact = nd_summary.wins_needed(flips), slow_wins_needed(flips)
    require(result, "the_wins_needed_are_exact", shown == exact, (flips, shown, exact))


def older_tables(result: Result, folder: Path, book: Book, version: int) -> None:
    out = folder / "older.json"
    code, _, warned = run_tool(folder, out, version)
    require(result, "the_tool_writes_an_older_table", code == 0, warned)
    code, _, warned = run_tool(folder, out, 5)
    require(result, "the_tool_writes_an_older_table", code == 0, warned)
    table, units = (
        json.loads(out.read_text()),
        [unit for unit in book.units if unit.folder == "nd"],
    )
    names = [row["unit"] for row in table["units"]]
    require(result, "format_5_has_no_push_unit", names == [unit.name for unit in units], names)
    differs, lines = recount_differs(table, book)
    require(result, "the_recount_agrees", differs == int(not units), lines)


def table_world(result: Result) -> None:
    rng = Random(f"nd-table/{result.seed}")
    with tempfile.TemporaryDirectory(prefix="mixswarm-nd-") as name:
        folder = Path(name)
        book = make_book(rng, folder, UNITS_MAX)
        for unit in book.units:
            result.faults[f"table unit: {unit.kind}"] += 1
        for unit in book.units:
            again = any(REPLAY in line and f"[{unit.name}-" in line for line in book.log)
            if again and unit.kind == "lost in the log":
                result.faults["table rule: a killed restart replays try 1 of a lost step"] += 1
        out = folder / "table.json"
        note_rare(lambda name: result.faults.update([name]), book.units)
        code, said, warned = run_tool(folder, out, 6)
        require(result, "the_tool_writes_a_table", code == 0 and out.is_file(), warned)
        if code != 0:
            return
        table = json.loads(out.read_text())
        check_table(partial(require, result), table, book.units)
        check_version_6(partial(require, result), table, book.units)
        recount_cases(result, rng, table, book)
        sums_case(result, rng)
        long_log_case(result, folder)
        chance_case(result, rng)
        wins_case(result, rng)
        good = all(unit.name in said for unit in book.units)
        require(result, "the_print_names_each_unit", good, said)
        older_tables(result, folder, book, rng.choice((2, 3, 4)))
        result.events.append(["table", table["summary"]["units_complete"], len(book.units)])
        result.scenarios += 1

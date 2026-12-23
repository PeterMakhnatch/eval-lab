import contextlib
import io
import json
import os
import random
import re
import tempfile
from collections.abc import Callable
from fractions import Fraction
from itertools import product
from pathlib import Path

from midgame import export, supervise, supervisor_verdict
from midgame._sim_fakes import Result, patched
from midgame._sim_harbor import Harbor
from midgame._sim_report import decide
from midgame.criteria import total_cost
from midgame.moments import Moment
from midgame.runs import ROW_KEYS
from midgame.verdict import MOVES

TOKEN_KEYS = ("input_tokens", "cache_tokens", "output_tokens")
CHEAP, DEAR, UNKNOWN = (1_000, 0, 100), (500_000, 0, 20_000), (None, None, None)
OPUS = supervise.MODELS["opus"]
NUMBER = r"[+-]?\d+\.\d"
SPAN = rf"{NUMBER}(?: to {NUMBER})?"
ROW = re.compile(
    rf"^opus +20 +(\S+%(?: to \S+%)?) +({SPAN}) \(({SPAN})\) +({SPAN}) \(({SPAN})\)  ", re.MULTILINE
)
DRAWS = 40
Table = list[Moment]
Tokens = tuple[int | None, int | None, int | None]
Picks = dict[str, str]


def answer(choice: str, **more: object) -> dict:
    rates = {move: 60 if move == choice else 40 for move in MOVES}
    return {**rates, "choice": choice, "reason": "text", **more}


def saved(choice: str, **more: object) -> dict:
    return answer(choice, output_tokens=40, model=OPUS, attempts=1, **more)


class Case:
    def __init__(self, root: Path) -> None:
        self.root, self.experiment, self.data = root, root / "experiment", root / "supervisor-test"
        self.screened = [f"task{number:02d}" for number in range(28)]
        self.tasks = self.screened[:5]
        self.experiment.mkdir(parents=True)
        self.data.mkdir()
        (root / "answers" / "opus").mkdir(parents=True)
        listing = {"screen_order": self.screened, "waves_of": 4}
        (self.experiment / "allowlist.json").write_text(json.dumps(listing))

    def screen(self, tokens: Tokens) -> None:
        lines = []
        for place, task in enumerate(self.screened):
            for run in range(8):
                row: dict = dict.fromkeys(ROW_KEYS)
                row |= {"wave": place // 4 + 1, "task": task, "trial": f"{task}__{run}"}
                row |= {"job": f"wave{place // 4 + 1}", "attempt": 1, "outcome": "done"}
                row |= {"reward": float(run < (4 if task in self.tasks else 8)), "commands": 9}
                row |= {"graded": True, **dict(zip(TOKEN_KEYS, tokens, strict=True))}
                lines.append(json.dumps(row) + "\n")
        (self.root / "ledger.jsonl").write_text("".join(lines))

    def export(self, kind: str, cells: list[tuple], tokens: Tokens) -> None:
        rows = []
        for task, state, move, passed, graded, runs in cells:
            for run in range(runs):
                good = run < graded
                row = {"job": f"st-{kind}", "trial": f"{state}-{move}__{run}", "task": task}
                row |= {"state": state, "move": move, "reward": float(run < passed)}
                row |= {"graded": good, "unmeasured_reason": None if good else "missing"}
                row |= {"exception_type": None, **dict(zip(TOKEN_KEYS, tokens, strict=True))}
                rows.append(json.dumps(row) + "\n")
        path = self.data / f"export-{kind}.jsonl"
        path.write_text("".join(rows))
        path.with_name(f"{path.name}.done").write_text(f"{len(rows)}\n")

    def design(self, tasks: list[str], leaves: str, table: Table) -> None:
        chosen = {"tasks": tasks, "design_tasks": 5}
        (self.data / "tasks.json").write_text(json.dumps(chosen))
        gates = {task: {"leaves": leaves} for task in tasks}
        (self.data / "gates.json").write_text(json.dumps(gates))
        for task in tasks:
            names = [{"state": moment.name} for moment in table if moment.task == task]
            (self.data / f"draw-{task}.json").write_text(json.dumps({"moments": names}))

    def fill(self, table: Table) -> None:
        self.design(self.tasks, "", table)
        for batch in "ab":
            cells = [
                (moment.task, moment.name, move, *getattr(moment, batch)[move], 8)
                for moment in table
                for move in ("keep", "clear")
            ]
            for task in self.tasks:
                first = next(moment for moment in table if moment.task == task)
                counts = getattr(first, batch)["restart"]
                cells.append((task, f"{task}-origin-s0", "restart", *counts, 16))
            self.export(batch, cells, CHEAP)
        self.export("pool", [(task, task, "pool", 4, 8, 8) for task in self.tasks], CHEAP)
        self.export(
            "final", [(t, f"{t}-final", "as it is", 1, 1, 1) for t in self.tasks], (0, 0, 0)
        )
        self.screen(CHEAP)

    def answers(self, given: dict[str, dict]) -> None:
        folder = self.root / "answers" / "opus"
        for path in folder.iterdir():
            path.unlink()
        for name, value in given.items():
            (folder / f"{name}.json").write_text(json.dumps(value))

    def report(self, rule: Picks) -> tuple[int, str]:
        def no_histories(_states: Path, _names: list[str]) -> dict:
            return {}

        def rules(_histories: dict) -> dict[str, Picks]:
            return {"rule": rule}

        with patched(
            (supervisor_verdict, "read_histories", no_histories),
            (supervisor_verdict, "rule_picks", rules),
        ):
            return decide(self.root, self.experiment, self.root / "ledger.jsonl")


def make_table(tasks: list[str], cell: Callable[[int, int, str, str], tuple[int, int]]) -> Table:
    table = []
    for place, task in enumerate(tasks):
        for part in range(4):
            counts = [
                {move: cell(place, part, batch, move) for move in ("keep", "clear")}
                | {"restart": cell(place, 0, batch, "restart")}
                for batch in "ab"
            ]
            table.append(Moment(f"{task}-run{part}-s{part + 1}", task, counts[0], counts[1]))
    return table


def last_line(result: Result, name: str, found: tuple[int, str], wanted: str) -> None:
    code, text = found
    good = code == 0 and text.endswith(f"\n{wanted}\n") and text.count("VERDICT") == 1
    result.require("verdict.report", name, good, text[-900:])


def check_ambiguous(result: Result, case: Case) -> None:
    go = "VERDICT: go (permits the larger test only)"
    for number, winning in ((1, 4), (2, 5)):

        def cell(
            place: int, part: int, _batch: str, move: str, limit: int = winning
        ) -> tuple[int, int]:
            clear = 6 if part == 0 and place < limit else 2
            return {"keep": (4, 8), "restart": (8, 16)}.get(move, (clear, 8))

        table = make_table(case.tasks, cell)
        case.fill(table)
        wins = [moment.name for moment in table if moment.a["clear"] == (6, 8)]
        ruled = set(wins[:2]) if number == 2 else set()
        rule = {moment.name: "clear" if moment.name in ruled else "keep" for moment in table}
        given = {m.name: saved("clear" if m.name in wins else "keep") for m in table}
        case.answers(given)
        last_line(result, "a_whole_table_of_answers", case.report(rule), go)
        draft = saved("clear", draft=answer("keep"))
        case.answers({**given, wins[-1]: draft})
        wanted = f"VERDICT: none, criteria {number} are unmeasured"
        last_line(result, "2_choices_are_no_answer", case.report(rule), wanted)


def check_open_jobs(result: Result, case: Case) -> None:
    done = case.data / "export-pool.jsonl.done"
    done.write_text("40\n")
    for job, kind in (
        *(("st-a", "a"), ("st-b-again-fresh-n1", "b"), ("st-pool-late", "pool")),
        *(("st-pool-again-pool-n2", "pool"), ("st-final-2", "final")),
    ):
        path = case.root / f"{job}.json"
        path.write_text("{}")
        code, text = case.report({})
        good = code == 1 and job in text and f"run export {kind}" in text
        result.require("verdict.report", "a_job_without_an_export_is_named", good, text)
        path.unlink()
    last_line(result, "all_exports_are_finished", case.report({}), "VERDICT: stop (criteria 4)")


def check_texts(result: Result, root: Path) -> None:
    one, two = json.dumps(answer("keep")), json.dumps(answer("clear"))
    escaped = two.replace('"choice"', '"cho\\u0069ce"')
    path = root / "text.json"
    for text, good in (
        (f'My "choice": keep the {{chat}}. {one} The "choice": is final.', True),
        (one.replace('"choice"', '"cho\\u0069ce"'), True),
        (f"{one} {escaped}", False),
        (f"{escaped}\n{one}", False),
        (f"{one[:-1]}, {escaped[1:]}", False),
        (one.replace('"text"', escaped), False),
        (f"{one} {'{' * 1000}{two}", False),
        ('{"a":' * 50_000 + one, False),
    ):
        try:
            found = supervise.read_answer(text)["choice"] == "keep"
        except supervise.JudgeError:
            found = False
        result.require("supervise.text", "1_decoded_answer", found == good, text[:200])
    for text in (
        f"{one[:-1]}, {escaped[1:]}",
        saved_text("model", two),
        saved_text("attempts", "[1]"),
    ):
        path.write_text(text)
        good = supervise.saved_answer(path) is None
        result.require("supervise.text", "a_saved_answer_is_flat", good, text)
    path.write_text(json.dumps(saved("keep")))
    result.require("supervise.text", "a_good_file", supervise.saved_answer(path) is not None)


def saved_text(key: str, value: str) -> str:
    return json.dumps({**saved("keep"), key: json.loads(value)})


def refuse_scan(lab: Harbor, folder: Path, *words: str) -> None:
    real = os.scandir

    def failing(path: object) -> object:
        if str(path) == str(folder):
            raise OSError(5, "Input/output error", str(path))
        return real(str(path))

    before = {path: path.read_bytes() for path in lab.home.rglob("*") if path.is_file()}
    with patched((os, "scandir", failing)):
        lab.refuse("Input/output error", *words)
    after = {path: path.read_bytes() for path in lab.home.rglob("*") if path.is_file()}
    lab.result.require("driver.scan", "a_failed_scan_writes_nothing", before == after, words)


def check_scans(result: Result, root: Path) -> None:
    lab = Harbor(result, root, 12)
    lab.fault_rate = 0.0
    lab.expect("tasks", "--ledger", str(lab.screen(6)))
    task, home = lab.band[0], lab.home
    lab.expect("pool", task)
    job = home / f"st-pool-{task}.json"
    lab.play(job)
    folder = home / "jobs" / job.stem
    trials = [path.parent for path in sorted(folder.glob("*/config.json"))]
    whole = (trials[0] / "config.json").read_bytes()
    for place, data in enumerate((whole[:20], whole.replace(b"path", b"\xff"), b"\xff{}")):
        (trials[place] / "config.json").write_bytes(data)
    rows = {row["trial"]: row["unmeasured_reason"] for row in export.job_rows(job)}
    lost = [name for name, reason in rows.items() if reason == "missing"]
    good = len(rows) == 8 and lost == [trial.name for trial in trials[:3]]
    result.require("driver.scan", "a_damaged_config_is_missing", good, rows)
    refuse_scan(lab, folder, "again", f"pool-{task}")
    refuse_scan(lab, home, "again", f"pool-{task}")
    lab.expect("again", f"pool-{task}")
    refuse_scan(lab, home, "export", "pool")
    refuse_scan(lab, home, "draw", task)
    lab.play(home / f"{job.stem}-again-pool-n3.json")
    refuse_scan(lab, home, "draw", task)
    lab.expect("draw", task)
    for place in (home, folder, home / "supervisor-test"):
        words = ("remove", "--really") if place.name == "supervisor-test" else ("export", "pool")
        refuse_scan(lab, place, *words)
    lab.expect("export", "pool")
    result.scenarios += lab.runs


def check_costs(result: Result, case: Case, table: Table) -> None:
    stop = "VERDICT: stop (criteria 4)"
    pools = [(task, task, "pool", 4, 8, 8) for task in case.tasks]
    finals = [(task, f"{task}-final", "as it is", 1, 1, 1) for task in case.tasks]
    for path in case.data.iterdir():
        path.unlink()
    case.screen(DEAR)
    for tasks in ([], case.tasks):
        case.design(tasks, "gate failed: stored_state", table)
        case.export("pool", pools, DEAR)
        case.export("final", finals, (0, 0, 0))
        code, text = case.report({})
        last_line(result, "all_paid_runs_count", (code, text), stop)
        good = "15.84 USD-equivalent for 269 runs" in text
        good = good and "do not exist: export-a.jsonl, export-b.jsonl\n" in text
        result.require("verdict.report", "each_run_counts_once", good, text)
        (case.data / "export-pool.jsonl.done").unlink()
        code, text = case.report({})
        good = code == 1 and "export-pool.jsonl is not complete" in text
        result.require("verdict.report", "an_open_export_is_refused", good, text)
    check_open_jobs(result, case)
    (case.data / "export-pool.jsonl").unlink()
    (case.data / "export-pool.jsonl.done").unlink()
    for ending in ("new", "done", "done.new"):
        left = case.data / f"export-pool.jsonl.{ending}"
        left.write_text("")
        code, text = case.report({})
        good = code == 1 and "run export pool" in text
        result.require("verdict.report", "a_leftover_of_an_export_is_refused", good, text)
        left.unlink()
    case.screen(UNKNOWN)
    for spent, lost in ((UNKNOWN, 229), ((0, 0, 0), 224)):
        case.export("final", finals, spent)
        code, text = case.report({})
        (line,) = (line for line in text.splitlines() if line.startswith("criterion 4: "))
        wanted = f"criterion 4: unmeasured: {lost} of 229 runs have no token count"
        good = line == f"{wanted} and no run has a price: no estimate is possible"
        result.require("verdict.report", "no_price_gives_no_estimate", code == 0 and good, line)
    rows = [dict(zip(TOKEN_KEYS, tokens, strict=True)) for tokens in (CHEAP, UNKNOWN)]
    good = "highest known price for each of them 0.00" in total_cost(rows, 5).text
    result.require("verdict.report", "a_known_price_gives_an_estimate", good)


def shown(low: Fraction, high: Fraction) -> str:
    texts = [f"{100 * float(value):+.1f}" for value in (low, high)]
    return texts[0] if low == high else " to ".join(texts)


def leads(table: Table, picks: Picks, fill: Fraction, other: str) -> dict[str, list[Fraction]]:
    found: dict[str, list[Fraction]] = {}
    for moment in table:
        rates = {
            move: Fraction(passed, runs) if runs >= 6 else fill
            for move, (passed, runs) in moment.b.items()
        }
        mine = rates[picks.get(moment.name, other)]
        found.setdefault(moment.task, []).append(mine)
        for move in MOVES:
            found.setdefault(f"{moment.task} {move}", []).append(mine - rates[move])
    return found


def plain_row(table: Table, picks: Picks, tasks: list[str], best: str) -> list[Fraction]:
    worlds = [leads(table, picks, Fraction(fill), other) for fill, other in product((0, 1), MOVES)]

    def ends(suffix: str) -> tuple[Fraction, Fraction]:
        sums = [
            sum((value for task in tasks for value in world[f"{task}{suffix}"]), Fraction(0))
            for world in worlds
        ]
        return min(sums) / (4 * len(tasks)), max(sums) / (4 * len(tasks))

    over = [ends(f" {move}") for move in MOVES]
    over_b = min(low for low, _ in over), min(high for _, high in over)
    return [*ends(""), *over_b, *ends(f" {best}")]


def check_printed(result: Result, case: Case) -> None:
    rng = random.Random(f"midgame-table/{result.seed}")
    starts = {(place, batch): rng.randint(2, 8) for place in range(5) for batch in "ab"}

    def cell(place: int, part: int, batch: str, move: str) -> tuple[int, int]:
        if (place, part, batch, move) == (2, 1, "b", "keep"):
            return 2, 5
        if move == "restart":
            return starts[place, batch], 16
        return min(8, rng.randint(0, 6) + 2 * (move == "clear")), 8

    table = make_table(case.tasks, cell)
    totals = {move: sum(Fraction(*m.a[move]) for m in table) for move in MOVES}
    best = max(MOVES, key=lambda move: totals[move])
    result.require(
        "verdict.report",
        "batch_a_has_1_best_move",
        list(totals.values()).count(totals[best]) == 1,
        totals,
    )
    given = {m.name: saved(rng.choice(MOVES)) for m in table}
    given[table[9].name] = saved("keep")
    given[table[4].name]["choice"] = "both"
    picks = {name: value["choice"] for name, value in given.items() if value["choice"] in MOVES}
    case.fill(table)
    case.answers(given)
    code, text = case.report({m.name: "keep" for m in table})
    found = ROW.search(text)
    result.require("verdict.report", "the_table_has_the_row", code == 0 and found is not None, text)
    got = plain_row(table, picks, case.tasks, best)
    chooser = random.Random("midgame-supervisor-test-1/interval")
    draws = [plain_row(table, picks, chooser.choices(case.tasks, k=5), best) for _ in range(DRAWS)]
    ends = [sorted(draw[at] for draw in draws)[37 if at % 2 else 2] for at in range(6)]
    wanted = (
        f"{float(got[0]):.1%} to {float(got[1]):.1%}",
        *(shown(*pair) for pair in (got[2:4], ends[2:4], got[4:6], ends[4:6])),
    )
    assert found is not None
    result.require(
        "verdict.report", "the_printed_bounds", found.groups() == wanted, (found.groups(), wanted)
    )


def report_cases(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        case = Case(Path(raw).resolve())
        check_ambiguous(result, case)
        check_printed(result, case)
        check_texts(result, case.root)
        with contextlib.redirect_stderr(io.StringIO()):
            check_scans(result, case.root / "scan")
        check_costs(result, case, make_table(case.tasks, lambda *_: (4, 8)))
        result.scenarios += 11

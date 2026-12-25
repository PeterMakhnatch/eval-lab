import json
import random
import tempfile
from fractions import Fraction
from pathlib import Path

from midgame import spread
from midgame._sim_fakes import Result, patched
from midgame._sim_spread import run_tool
from midgame._sim_spread_rows import (
    Rows,
    count_rows,
    lose,
    planned_tasks,
    repeat_of,
    text_of,
    write_export,
)
from midgame.spread import BOTH, FAMILIES, root_points
from midgame.spread_design import TASKS, build_design, read_lines

NEAR = [7, 6, 9, 13, 3, 7] * 4
EVEN = [8] * 12
CLEAN = [12] * 12 + [4] * 12
SPLIT = [6, 16, 8, 0, 10, 16, 6, 0, 8, 16, 10, 0] * 2
EDGE_KEEP = [9, 10, 10, 6, 14, 6, 3, 11, 4, 10, 8, 16, 7, 6, 8, 8, 4, 11, 5, 7, 3, 1, 7, 13]
EDGE_RESTART = [9, 10, 10, 7, 7, 12, 7, 12, 8, 7, 5, 10]
EDGE_ORIGINAL = [4, 5, 5, 4, 4, 6, 4, 6, 4, 4, 2, 4]


class Pilot:
    def __init__(self, keep: list[int], restart: list[int], original: list[int]) -> None:
        self.rng = random.Random("midgame-spread-cases")
        names = [f"{family}-level{place}" for family in FAMILIES for place in range(TASKS)]
        tasks = planned_tasks(self.rng, names)
        self.design = build_design(tasks, 1)
        self.keeps = [state for name in names for state in tasks[name]["keep"]]
        self.origins = [tasks[name]["original"] for name in names]
        passed = dict(zip(self.keeps, keep, strict=True))
        passed |= {tasks[n]["restart"]: k for n, k in zip(names, restart, strict=True)}
        passed |= dict(zip(self.origins, original, strict=True))
        self.rows: Rows = count_rows(self.design, passed)

    def runs(self, state: str, reward: int) -> Rows:
        return [
            r for r in self.rows if (r["state"], r["reward"], r["graded"]) == (state, reward, True)
        ]

    def lose_runs(self, chosen: Rows, attempts: int = 3) -> None:
        for row in chosen:
            good = dict(row)
            lose(self.rng, row)
            for attempt in range(2, attempts + 1):
                self.rows.append(repeat_of(good, attempt))
                lose(self.rng, self.rows[-1])

    def recover(self, row: dict) -> None:
        good = dict(row)
        lose(self.rng, row)
        self.rows.append(repeat_of(good, 2))

    def found(self, limit: Fraction = spread.PLAN_LIMIT) -> dict:
        return spread.report(self.design, self.rows, limit)


def ends(found: dict, name: str = BOTH) -> tuple[float, float]:
    got = found["groups"][name]["spread"]
    return round(root_points(got.low), 4), round(root_points(got.high), 4)


def is_refused(design: dict, text: str) -> str:
    try:
        return "" if spread.report(design, read_lines(text.encode())) else "empty"
    except ValueError as error:
        return str(error)


def loss_cases(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.loss", invariant, good, detail)

    pilot = Pilot(NEAR, EVEN, [4] * 12)
    require("the_whole_pilot", ends(pilot.found()) == (10.0366, 10.0366), ends(pilot.found()))
    pilot.lose_runs(pilot.runs(pilot.keeps[0], 0)[:1])
    pilot.recover(pilot.runs(pilot.keeps[1], 0)[0])
    pilot.recover(pilot.runs(pilot.keeps[2], 1)[0])
    found = pilot.found()
    good = found["result"] == "go on" and ends(found) == (10.0238, 10.0366)
    require("a_lost_run_never_reverses_the_word", good and len(pilot.rows) == 676, found["reason"])
    pilot = Pilot([0, 16] * 12, [8] * 11 + [9], [3] * 10 + [2] * 2)
    pilot.lose_runs(pilot.runs(pilot.origins[0], 0)[:1])
    found = pilot.found()
    counts = {"go on": 1, "do not buy": 0, "the image check fails": 1}
    good = found["result"] == "no result" and found["completions"] == counts
    require("a_lost_image_run_can_stop", good, (found["reason"], found["completions"]))
    pilot = Pilot([0] * 24, [0] * 12, [0] * 12)
    for place in range(17):
        pilot.lose_runs(pilot.runs(pilot.keeps[place % 12], 0)[:1])
    found = pilot.found()
    good = found["result"] == "do not buy" and ends(found) == (0.0, 2.6202)
    require("17_lost_runs_are_no_veto", good, (found["reason"], ends(found)))
    stop = "repair lost 17 of 336 planned runs (over 5%): repair this family before Stage 1"
    require("the_family_stop_is_its_own_line", found["family_stops"] == [stop], found)
    pilot = Pilot(SPLIT, [6, 8, 10] * 4, [4, 4, 4] * 2 + [3] * 6)
    require("a_large_spread", ends(pilot.found()) == (34.5744, 34.5744), ends(pilot.found()))
    pilot.lose_runs([*pilot.runs(pilot.keeps[0], 1), *pilot.runs(pilot.keeps[0], 0)[:5]])
    found = pilot.found()
    good = found["result"] == "go on" and ends(found) == (34.5744, 35.5035)
    require("a_small_cell_is_no_veto", good, (found["reason"], ends(found)))


def bound_cases(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.bound", invariant, good, detail)

    pilot = Pilot([0] * 24, [0] * 12, [0] * 12)
    for place in range(3):
        with patched((spread, "COMPLETIONS_MAX", 4)):
            found = pilot.found()
        good = found["result"] == "do not buy"
        require("4_completions_are_allowed", good, (place, found["reason"]))
        pilot.lose_runs(pilot.runs(pilot.keeps[place], 0)[:1])
    with patched((spread, "COMPLETIONS_MAX", 4)):
        found = pilot.found()
    good = (found["result"], found["reason"]) == ("no result", "too many unresolved runs (3)")
    require("8_completions_are_too_many", good and found["completions"] is None, found["reason"])
    for place in range(3, 17):
        pilot.lose_runs(pilot.runs(pilot.keeps[place], 0)[:1])
    found = pilot.found()
    require("131072_are_too_many", found["reason"] == "too many unresolved runs (17)", found)


def edge_cases(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.edges", invariant, good, detail)

    pilot, limit = Pilot(EDGE_KEEP, EDGE_RESTART, EDGE_ORIGINAL), Fraction(75, 8)
    require("the_spread_is_at_the_limit", ends(pilot.found()) == (9.375, 9.375))
    for more, wanted in ((Fraction(0), "go on"), (Fraction(1, 10**9), "do not buy")):
        got = pilot.found(limit + more)
        require("a_spread_at_the_limit_goes_on", got["result"] == wanted, (more, got["reason"]))
    for passed, fails in ((14, False), (15, False), (16, True)):
        for pair in (((passed, 100), (0, 50)), ((100 - passed, 100), (50, 50))):
            got = spread.image_fails(*pair)
            require("exactly_15_points_pass_the_image_check", got == fails, pair)
    for total, wanted in ((34, "go on"), (33, "no result"), (62, "go on"), (63, "no result")):
        original = [total // 12 + (place < total % 12) for place in range(12)]
        found = Pilot([0, 16] * 12, EVEN, original).found()
        good = found["result"] == wanted
        require("the_image_limit_on_both_sides", good, (total, found["reason"]))
    clean = Pilot(CLEAN, EVEN, [4] * 12).found()
    means = [clean["groups"][name]["mean_d"][0] for name in (*FAMILIES, BOTH)]
    good = means == [Fraction(1, 4), Fraction(-1, 4), 0] and clean["result"] == "do not buy"
    require("each_family_mean_has_its_sign", good and ends(clean) == (0.0, 0.0), means)


def identity_cases(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.identity", invariant, good, detail)

    pilot = Pilot(NEAR, EVEN, [4] * 12)
    row = pilot.runs(pilot.keeps[0], 0)[0]
    pilot.recover(row)
    short = Pilot(NEAR, EVEN, [4] * 12)
    short.rows = pilot.rows[:-1]
    require(
        "a_repeat_that_is_cut_never_reverses", short.found()["result"] in ("go on", "no result")
    )
    text = is_refused(pilot.design, text_of(pilot.rows[:671]))
    require("a_cut_export_is_refused", "1 planned runs have no row" in text, text)
    clean = Pilot(CLEAN, EVEN, [4] * 12)
    places = [(r["block"], r["slot"]) for r in clean.design["schedule"]]
    good = len(set(places)) == 672 and {block for block, _ in places} == set(range(1, 9))
    require("the_schedule_has_8_blocks_of_84", good and max(places) == (8, 84))
    same = build_design(clean.design["tasks"], 1) == clean.design
    other = build_design(clean.design["tasks"], 2)
    good = same and other["schedule"] != clean.design["schedule"]
    require("a_seed_makes_the_schedule", good)


def block_cases(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.blocks", invariant, good, detail)

    pilot = Pilot(NEAR, EVEN, [4] * 12)
    found = {}
    for name in ("equal pairs", "mixed pairs"):
        for state in {row["state"] for row in pilot.rows if row["start"] == "snapshot"}:
            mine = sorted((r for r in pilot.rows if r["state"] == state), key=lambda r: r["block"])
            passed = sum(row["reward"] for row in mine)
            if name == "mixed pairs":
                mine = [*mine[::2], *mine[1::2]]
            for place, row in enumerate(mine):
                row["reward"] = int(place < passed)
        found[name] = pilot.found()
    results = [found[name]["result"] for name in found]
    require("block_noise_never_changes_the_result", results == ["go on"] * 2, results)
    notes = [found[name]["noise_note"] for name in found]
    want = "the 2 noise estimates disagree (10.04 against 0.00)"
    good = notes[1] is None and str(notes[0]).startswith(want)
    require("equal_pairs_give_a_note", good, notes)
    pilot.lose_runs(pilot.runs(pilot.origins[0], 0)[:1])
    lost = pilot.found()
    good = lost["noise_note"] is None and lost["groups"][BOTH]["spread_with_block_noise"] is None
    require("an_unresolved_run_gives_no_second_number", good, lost["noise_note"])


def number_cases(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("spread.numbers", invariant, good, detail)

    pilot = Pilot(NEAR, EVEN, [4] * 12)
    row = pilot.runs(pilot.keeps[1], 0)[0]
    before = json.dumps(row)
    whole = text_of(pilot.rows)
    for text, wanted in (
        ("0.99999999999999999", "go on"),
        ("1.0", "do not buy"),
        ("10e-1", "do not buy"),
        ("1e-400", "go on"),
        ("1.00000000000000001", ""),
        ('0, "reward": 1', ""),
        ('1, "reward": 0', ""),
        ("1e400", ""),
        ("1e99999999999999999999", ""),
        ("-0.1", ""),
        ("true", ""),
        ("Infinity", ""),
    ):
        changed = whole.replace(before, before.replace('"reward": 0', f'"reward": {text}'))
        assert changed != whole
        refused = is_refused(pilot.design, changed)
        got = "" if refused else spread.report(pilot.design, read_lines(changed.encode()))["result"]
        require("a_reward_is_read_exactly", got == wanted, (text, got, refused))
    lose(pilot.rng, row)
    row["reward"] = 0
    before, whole = json.dumps(row), text_of(pilot.rows)
    for text in ("2", "1e400", "1.00000000000000001", "NaN", '"0"'):
        changed = whole.replace(before, before.replace('"reward": 0', f'"reward": {text}'))
        refused = is_refused(pilot.design, changed)
        require("a_lost_run_has_no_wrong_reward", bool(refused), text)


def tool_cases(result: Result) -> None:
    pilot = Pilot([0] * 24, [0] * 12, [0] * 12)
    for place in range(17):
        pilot.lose_runs(pilot.runs(pilot.keeps[place // 6], 0)[:1])
    with tempfile.TemporaryDirectory(prefix="midgame-spread-") as home:
        path, plan = Path(home) / "pilot.jsonl", Path(home) / "design.json"
        plan.write_text(json.dumps(pilot.design), encoding="utf-8")
        write_export(path, plan, text_of(pilot.rows))
        code, lines, errors = run_tool(["check", str(path), "--design", str(plan)])
        good = code == 0 and lines[-2].startswith("RESULT: no result: the unresolved runs decide: ")
        good = good and lines[-1].startswith("FAMILY STOP: repair lost 17 of 336 planned runs")
        result.require("spread.tool", "the_stop_comes_after_the_result", good, (lines[-2:], errors))


def spread_cases(result: Result) -> None:
    cases = (loss_cases, bound_cases, edge_cases, identity_cases, block_cases, number_cases)
    for case in (*cases, tool_cases):
        case(result)
    result.scenarios += len(cases) + 1

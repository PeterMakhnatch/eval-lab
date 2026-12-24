import contextlib
import io
import itertools
import json
import math
import random
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from midgame import early
from midgame import early_stats as stats
from midgame._sim_fakes import Result, patched
from midgame.early import Report, Row
from midgame.early_stats import Null, Run, Table

DRAWS = 99
STAT_DRAWS = 199
STAT_RUNS = 48
STAT_COMMANDS = 4
BUG_WORLDS = 100
DECISION_RUNS = 48
DECISION_COMMANDS = 3
DECISION_DRAWS = 400
P_ERROR_MAX = 0.10
SMALL_MAX = 300
KNOWN_PLACEMENTS, KNOWN_TAIL, KNOWN_EXTREMES = 495, 30, 99
TRUE_P = "the_p_values_are_true"
FALSE_FIND_MAX = 0.10
FOUND_MIN = 0.85
WORLDS = {"null": 600, "confound": 300, "length": 300, "stops": 300, "weak": 200, "strong": 200}
STRATA = (("original", False), ("original", True), ("snapshot", False), ("snapshot", True))
PLAIN = (
    "ls -la /app",
    "cat /app/notes.txt",
    "python3 -c 'print(1)'",
    "pip install -q wheel",
    "grep -n key /app/readme.md | head -3",
    "echo done > /tmp/out.log",
    "make test",
)
MARK = "sqlite3 /srv/store.db .tables"
SIGNS = {
    "": "",
    "cd /app && ls": "names app|runs cd|runs ls",
    "FOO=1 sudo timeout 20 /usr/bin/python3.11 -I -c 'x'": "names python3.11|runs inline code|runs python",
    "cat > a.py <<'EOF'\nrm x; make\nEOF\nwc a.py": "names a.py|reads a file|runs cat|runs wc|writes a file",
    "make 2>&1 >/dev/null | tail -3": "runs make|runs tail",
    "sed -i 's/a/b/' m.txt": "names m.txt|reads a file|runs sed|writes a file",
    "python3 -m pip install x # rm y": "installs a package|runs python",
    'echo "a; rm b': "runs echo",
    "if true; then make; fi": "runs make|runs true",
    "wc -l < in.txt": "names in.txt|reads a file|runs wc",
    "sh <<A <<B\nmake\nA\nls\nB\ncut": "runs cut|runs inline code|runs sh",
}


def record_of(run: Run) -> dict[str, Any]:
    reward = None if run.passed is None else float(run.passed)
    row: dict[str, Any] = {"run": run.name, "task": run.task, "image": run.image}
    row |= {"record": run.record, "exception": False, "reward": reward}
    return {**row, "steps": len(run.commands), "commands": list(run.commands)}


def plan_runs(rng: random.Random, kind: str, runs: int, commands: int) -> tuple[list[Run], int]:
    planted = rng.randint(2, commands - 1)
    rates = [rng.uniform(0.1, 0.9) for _ in STRATA]
    if kind == "confound":
        rates = [0.9, 0.9, 0.1, 0.1]
    plan = []
    for number in range(runs):
        place = number % len(STRATA)
        length = commands if kind == "strong" else rng.randint(1, commands)
        length = max(length, planted) if kind == "weak" else length
        chosen = [rng.choice(PLAIN) for _ in range(length)]
        odds = rates[place]
        if kind == "confound":
            own = MARK if place < 2 else PLAIN[-1]
            chosen = [own if rng.random() < 0.9 else word for word in chosen]
        if kind == "length":
            odds = 0.9 if length <= commands // 2 else 0.1
        if kind == "stops":
            odds = 0.9
        if kind in ("weak", "strong"):
            marked = rng.random() < 0.5
            chosen[planted - 1] = MARK if marked else chosen[planted - 1]
            low, high = (0.4, 0.6) if kind == "weak" else (0.03, 0.97)
            odds = high if marked else low
        image, record = STRATA[0 if kind == "stops" else place]
        passed = rng.random() < odds
        if kind == "stops":
            size = 1 if passed and rng.random() < 0.9 else commands
            chosen = [PLAIN[0], *(rng.choice(PLAIN[-2:]) for _ in range(size - 1))]
        plan.append(Run(f"run{number:03}", "task", image, record, passed, tuple(chosen)))
    return plan, planted


def find_in(runs: list[Run], seed: str) -> list[int | None]:
    table, most = stats.build_table(runs, STAT_COMMANDS), min(stats.PLACEMENTS_MAX, SMALL_MAX)
    with patched((stats, "PLACEMENTS_MAX", most)):
        choices = stats.choices_of(table, stats.null_of(table, STAT_DRAWS, random.Random(seed)))
    low = [c.index for c in choices if c.p_search and c.p_search <= stats.LEVEL]
    nested = [c.index for c in choices if c.p_to_index and c.p_to_index <= stats.LEVEL]
    return [stats.first_find(choices), min(low, default=None), min(nested, default=None)]


def shares(seed: int, kind: str, worlds: int) -> dict[str, float]:
    counts = dict.fromkeys(("found", "low_p", "low_p_to_index", "earlier", "exact"), 0)
    for world in range(worlds):
        name = f"midgame-early/{seed}/{kind}/{world}"
        runs, planted = plan_runs(random.Random(name), kind, STAT_RUNS, STAT_COMMANDS)
        whole, low, nested = find_in(runs, f"{name}/draws")
        counts["found"] += whole is not None
        counts["low_p"] += low is not None
        counts["low_p_to_index"] += nested is not None
        counts["earlier"] += low is not None and low < planted
        counts["exact"] += whole == planted
    return {name: round(count / worlds, 4) for name, count in counts.items()}


def naive_z(runs: list[Run], having: set[str]) -> float:
    excess = variance = 0.0
    for stratum in {(run.image, run.record) for run in runs}:
        mine = [run for run in runs if (run.image, run.record) == stratum]
        size, passed = len(mine), sum(bool(run.passed) for run in mine)
        marked = [run for run in mine if run.name in having]
        share = passed / size
        excess += sum(bool(run.passed) - share for run in marked)
        if size > 1:
            rest = size - len(marked)
            variance += share * (1 - share) * len(marked) * rest / (size - 1)
    return excess / math.sqrt(variance) if variance > 1e-12 else 0.0


def naive_splits(runs: list[Run], index: int) -> dict[frozenset[str], float]:
    live = [run for run in runs if len(run.commands) >= index]
    groups: dict[tuple[str, bool], set[str]] = {}
    for run in live:
        for place, command in enumerate(run.commands[:index], 1):
            for sign in stats.signs_of(command):
                groups.setdefault((sign, True), set()).add(run.name)
                if place == index:
                    groups.setdefault((sign, False), set()).add(run.name)
    sizes = range(stats.SIDE_MIN, len(live) - stats.SIDE_MIN + 1)
    return {
        frozenset(names): naive_z(live, names) for names in groups.values() if len(names) in sizes
    }


def naive_guess(runs: list[Run], left: Run, index: int) -> set[bool]:
    live = [run for run in runs if len(run.commands) >= index]
    others = [run for run in live if run.name != left.name]
    usual = 2 * sum(bool(run.passed) for run in others) > len(others)
    strengths = {names: abs(z) for names, z in naive_splits(others, index).items()}
    best, guesses = max(strengths.values(), default=0.0), set()
    if best < 1e-7:
        return {usual}
    for names in naive_splits(runs, index):
        if strengths.get(names - {left.name}, 0.0) > best - 1e-7:
            side = [run for run in others if (run.name in names) == (left.name in names)]
            passed = sum(bool(run.passed) for run in side)
            guesses.add(usual if 2 * passed == len(side) else 2 * passed > len(side))
    return guesses


def check_oracle(result: Result, runs: list[Run], report: Report) -> None:
    for row in report.rows:
        splits, step = naive_splits(runs, row.index), f"early.command{row.index}"
        most = max((abs(z) for z in splits.values()), default=0.0)
        good = abs(most - abs(row.z)) < 1e-6 and row.splits_tested == len(splits)
        result.require(step, "the_best_split_is_the_strongest", good, (most, row))
        live = [run for run in runs if len(run.commands) >= row.index]
        if row.sign is not None:
            counts = (row.with_passed, row.with_runs, row.without_passed, row.without_runs)
            pairs = [(names, z) for names, z in splits.items() if abs(z - row.z) < 1e-6]
            wanted = []
            for names, _ in pairs:
                inside = [bool(run.passed) for run in live if run.name in names]
                outside = [bool(run.passed) for run in live if run.name not in names]
                wanted.append((sum(inside), len(inside), sum(outside), len(outside)))
            result.require(step, "the_counts_are_true", counts in wanted, (counts, wanted))
        groups = [[run for run in live if (run.image, run.record) == place] for place in STRATA]
        ready = any(
            len({run.name in names for run in group}) == 2 == len({run.passed for run in group})
            for names in splits
            for group in groups
        )
        check_left_out(result, runs, row, ready)


def check_left_out(result: Result, runs: list[Run], row: Row, tested: bool) -> None:
    step, right = f"early.command{row.index}", row.left_out_right
    result.require(step, "no_comparison_has_no_accuracy", (right is not None) == tested, row)
    if right is None:
        return
    low = high = 0
    live = [run for run in runs if len(run.commands) >= row.index]
    for run in live:
        guesses = naive_guess(runs, run, row.index)
        low += guesses == {bool(run.passed)}
        high += bool(run.passed) in guesses
    good = low <= right <= high
    result.require(step, "the_left_out_run_is_never_used", good, (low, right, high))
    passed = sum(bool(run.passed) for run in live)
    good = row.left_out_base == max(passed, len(live) - passed) and row.runs == len(live)
    good = good and (row.sign is None or row.with_runs + row.without_runs == row.runs)
    result.require(step, "counts_and_accuracy_have_1_population", good, row)


def check_shuffle(result: Result, runs: list[Run], table: Table, rng: random.Random) -> None:
    strata, classes = {}, {}
    for bit, run in enumerate(runs):
        stratum = (run.image, run.record)
        strata.setdefault(stratum, []).append(bit)
        classes.setdefault((stratum, len(run.commands)), []).append(bit)
    count, drawns = stats.placements_of(table), [stats.shuffled(table, rng) for _ in range(10)]
    if count <= SMALL_MAX:
        whole = set(stats.every_placement(table))
        good = len(whole) == count and {table.rewards, *drawns} <= whole
        result.require("early.shuffle", "each_placement_is_there_1_time", good, count)
        drawns += whole
    for drawn in drawns:
        for name, groups in (("stratum", strata), ("reach_class", classes)):
            good = all(
                sum(drawn >> bit & 1 for bit in bits) == sum(bool(runs[bit].passed) for bit in bits)
                for bits in groups.values()
            )
            result.require("early.shuffle", f"a_shuffle_keeps_the_passes_of_each_{name}", good)


def until(report: Report, index: int) -> list:
    return [replace(row, p_search=None, p_bound=None) for row in report.rows[:index]]


def check_later(result: Result, runs: list[Run], report: Report, commands: int) -> None:
    for index in range(1, commands):
        changed = [
            replace(run, commands=(*run.commands[:index], *(MARK for _ in run.commands[index:])))
            if run.passed
            else run
            for run in runs
        ]
        again = early.analyse("task", changed, commands, DRAWS, 1)
        good = until(again, index) == until(report, index)
        result.require("early.later", "a_later_command_changes_nothing", good, index)


def check_text(result: Result, report: Report) -> None:
    text = "\n".join(early.show(report)).lower()
    good = not any(word in text for word in ("cause", "decide", "predict", "because"))
    result.require("early.text", "the_tool_never_names_a_cause", good, text)
    low = [row for row in report.rows if row.p_search and row.p_search <= stats.LEVEL]
    found = [row.index for row in low if row.p_bound is None or row.p_bound <= stats.LEVEL]
    bounded = low if "draws, seed" in text else []
    good = [row for row in report.rows if row.p_bound is not None] == bounded
    result.require("early.text", "each_low_estimate_has_its_bound", good, report.method)
    first = min(found, default=None)
    good = report.first_index == first and (first is not None) == ("goes with a" in text)
    result.require("early.text", "the_first_index_is_the_earliest_find", good, report.sentence)


def refusal(path: Path, options: tuple[str, ...] = ()) -> tuple[int, str, str]:
    out, problem = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(problem):
        try:
            code = early.main([str(path), *options])
        except SystemExit as stop:
            code = stop.code if isinstance(stop.code, int) else -1
    return code, out.getvalue(), problem.getvalue()


def damages(rng: random.Random, row: dict[str, Any]) -> dict[str, str]:
    text = json.dumps(row)
    gone = rng.choice([name for name in row if name != "job"])
    changes: dict[str, dict[str, Any]] = {
        "reward_half": {"reward": 0.5},
        "reward_true": {"reward": True},
        "record_text": {"record": "yes"},
        "commands_number": {"commands": [1], "steps": 1},
        "steps_low": {"steps": 0, "commands": ["ls"]},
        "commands_cut": {"steps": len(row["commands"]) + 1},
        "task_empty": {"task": ""},
    }
    return {
        "line_cut": text[: rng.randrange(1, len(text) - 1)],
        "line_empty": "",
        "line_list": "[]",
        "reward_nan": text.replace('"reward": ', '"reward": NaN, "old": '),
        "field_gone": json.dumps({name: value for name, value in row.items() if name != gone}),
        **{name: json.dumps(row | change) for name, change in changes.items()},
    }


def check_faults(result: Result, rng: random.Random, runs: list[Run], folder: Path) -> None:
    path, rows = folder / "runs.jsonl", [record_of(run) for run in runs]
    at = rng.randrange(len(rows))
    cases = {**damages(rng, rows[at]), "run_twice": json.dumps(rows[at - 1])}
    for name, line in cases.items():
        lines = [json.dumps(row) for row in rows]
        lines[at] = line
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        code, out, problem = refusal(path, ("--commands-max", "24", "--draws", str(DRAWS)))
        places = (at + 1, len(rows) if at == 0 else at + 1)
        good = code == 2 and not out and any(f"line {place}:" in problem for place in places)
        result.require("early.input", "a_damaged_line_is_refused", good, (name, code, problem))
        result.faults[f"early_{name}"] += 1
    for data in (b"", b"\xff\n"):
        path.write_bytes(data)
        result.require("early.input", "a_damaged_file_is_refused", refusal(path)[0] == 2, data)
    result.require("early.input", "no_file_is_refused", refusal(folder / "none")[0] == 2)
    for option in (("--draws", "98"), ("--commands-max", "0"), ("--seed", "-1")):
        result.require("early.input", "a_wrong_option_is_refused", refusal(path, option)[0] == 2)


def check_few(result: Result, runs: list[Run], folder: Path) -> None:
    path, few = folder / "few.jsonl", early.RUNS_MIN - 1
    rows = [record_of(run) for run in runs[: few + 2]]
    rows[-1]["exception"], rows[-2]["reward"] = True, None
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    code, out, _ = refusal(path, ("--json", "--draws", str(DRAWS)))
    task = json.loads(out)["tasks"][0]
    good = code == 0 and task["verdict"] == "too few runs" and task["graded"] == few
    good = good and task["passed"] == sum(bool(run.passed) for run in runs[:few])
    good = good and task["pass_rate"] is None and not task["rows"]
    good = good and task["first_index"] is None and "%" not in refusal(path)[1]
    result.require("early.few", "too_few_runs_give_no_number", good, task)


def check_print(result: Result, runs: list[Run], report: Report, folder: Path) -> None:
    path = folder / "order.jsonl"
    text = "\n".join(json.dumps(record_of(run)) for run in reversed(runs))
    path.write_text(text, encoding="utf-8")
    options = ("--commands-max", str(len(report.rows)), "--draws", str(DRAWS))
    plain, coded = refusal(path, options), refusal(path, (*options, "--json"))
    good = plain[0] == 0 and "\n".join(early.show(report)) + "\n\nNote: " in plain[1]
    result.require("early.print", "the_order_of_lines_changes_nothing", good, plain)
    task = json.loads(coded[1])["tasks"][0]
    good = (coded[0], task["sentence"], task["method"]) == (0, report.sentence, report.method)
    result.require("early.print", "json_has_the_same_content", good, task)
    notes = json.loads(coded[1])["notes"]
    words = ("are 1 class", "Tasks tested: 1.", "exchangeable")
    good = all(word in " ".join(notes) for word in words) and all(n in plain[1] for n in notes)
    result.require("early.print", "the_limits_of_the_test_are_disclosed", good, notes)
    for end in ("\r", "\r\n"):
        path.write_bytes(text.replace("\n", end).encode())
        result.require("early.input", "each_line_end_is_read", refusal(path, options) == plain)


def check_world(result: Result, rng: random.Random, kind: str) -> tuple[list[Run], Report]:
    commands = 3
    runs, _ = plan_runs(rng, kind, rng.randint(early.RUNS_MIN + 1, 24), commands)
    table = stats.build_table(runs, commands)
    report = early.analyse("task", runs, commands, DRAWS, 1)
    check_oracle(result, runs, report)
    check_shuffle(result, runs, table, rng)
    check_later(result, runs, report, commands)
    check_text(result, report)
    result.scenarios += 1
    return runs, report


def early_world(result: Result) -> None:
    rng = random.Random(f"midgame-early-world/{result.seed}")
    for command, wanted in SIGNS.items():
        found = "|".join(sorted(stats.signs_of(command)))
        result.require("early.signs", "the_signs_are_the_known_signs", found == wanted, found)
    noise = "".join(rng.choice("ab/.-<>|&;()'\"\\\n #$=1") for _ in range(400))
    good = all(sign.isprintable() for sign in stats.signs_of(noise))
    result.require("early.signs", "any_text_has_an_answer", good, noise)
    small = patched((stats, "PLACEMENTS_MAX", SMALL_MAX))
    with small, tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        for kind in ("null", "confound", "stops", "strong"):
            runs, report = check_world(result, rng, kind)
            result.events.append([kind, report.sentence])
        folder = Path(raw).resolve()
        check_print(result, runs, report, folder)
        check_faults(result, rng, runs, folder)
        check_few(result, runs, folder)


def ignores_strata(run: Run, commands_max: int) -> tuple[str, int]:
    return "all", min(len(run.commands), commands_max)


def ignores_reach(run: Run, commands_max: int) -> tuple[str, int]:
    return stats.stratum_of(run), 0


def p_to_the_index(z: float, index: int, null: Null) -> tuple[float, float, float | None]:
    return P_VALUES(z, index, replace(null, maxima=null.maxima[:index]))


def drops_the_data(reached: int, null: Null) -> float:
    return max(1, reached) / null.count


def hides_the_choice(row: Row) -> str:
    return LEFT_OUT_LINE(row).split(" All runs")[0]


def reads_ahead(run: Run, index: int) -> dict[str, frozenset[str]]:
    each = [stats.signs_of(command) for command in run.commands[: index + 1]]
    return {stats.HERE: each[-1], stats.SO_FAR: frozenset().union(*each)}


def uses_the_left_out(table: Table, index: int) -> int:
    split, reach = stats.strongest(table, index, 0)[1], table.reach[index - 1]
    sides = [reach] if split is None else [split.mask, reach & ~split.mask]
    passed = [(side & table.rewards).bit_count() for side in sides]
    pairs = zip(passed, sides, strict=True)
    return sum(max(count, side.bit_count() - count) for count, side in pairs)


def tests_1_split(table: Table, placements: Iterable[int]) -> list[list[float]]:
    return MAXIMA_OF(replace(table, splits=tuple(few[:1] for few in table.splits)), placements)


MAXIMA_OF, P_VALUES, LEFT_OUT_LINE = stats.maxima_of, stats.p_values, early.left_out_line


def check_calibration(result: Result) -> dict[str, float]:
    marked, table = (0, 1, 2, 3, 6, 10), {}
    others = [n for n in range(12) if n not in marked]
    drawn_p = (1 + KNOWN_EXTREMES) / (1 + early.DRAWS_DEFAULT)
    for name, most, wanted in (
        ("exact", stats.PLACEMENTS_MAX, KNOWN_TAIL / KNOWN_PLACEMENTS),
        ("drawn", 0, drawn_p),
    ):
        finds, extremes = 0, []
        for size in range(5):
            passing = {*marked[:size], *others[: 4 - size]}
            runs = [
                Run(f"r{n:02}", "task", "original", False, n in passing, (word,))
                for n, word in enumerate("ls" if n in marked else "pwd" for n in range(12))
            ]
            with patched((stats, "PLACEMENTS_MAX", most)):
                report = early.analyse("task", runs, 1, early.DRAWS_DEFAULT, 1)
            finds += (report.first_index is not None) * math.comb(6, size) * math.comb(6, 4 - size)
            extremes += [report.rows[0].p_search] if size in (0, 4) else []
            named = "is not a find" in "\n".join(early.show(report))
            good = named == (name == "drawn" and size in (0, 4))
            result.require("early.known", "a_p_over_its_bound_is_named", good, size)
        good = all(math.isclose(p or 0.0, wanted) for p in extremes)
        result.require("early.known", "the_known_p_is_printed", good, (name, extremes))
        result.require("early.known", "the_495_placements_give_no_find", finds == 0, (name, finds))
        table[name] = round(finds / KNOWN_PLACEMENTS, 4)
    return table


def stopped_finds(seed: int) -> float:
    finds, placements = 0, list(itertools.combinations(range(40, 48), 2))
    commands = [("make test", MARK)[: 1 + (n >= 40)] for n in range(44)]
    commands += [("make test", "make test")] * 4
    for failed in placements:
        runs = [
            Run(f"run{n:03}", "task", "original", False, n not in failed, words)
            for n, words in enumerate(commands)
        ]
        finds += early.analyse("task", runs, 2, STAT_DRAWS, seed).first_index is not None
    return round(finds / len(placements), 4)


def decision_runs() -> list[Run]:
    rng = random.Random("midgame-early/decision")
    runs = []
    for number in range(DECISION_RUNS):
        marked, passed = number % 2 == 0, number % 24 < 12
        passed = passed != (rng.random() < 0.5) if number % 3 else marked
        later = tuple(rng.choice(PLAIN) for _ in range(DECISION_COMMANDS - 1))
        commands = (MARK if marked else "ls", *later)
        runs.append(Run(f"run{number:03}", "task", "original", False, passed, commands))
    return runs


def naive_p_values(runs: list[Run], rng: random.Random) -> list[tuple[float, float]]:
    indexes = range(1, DECISION_COMMANDS + 1)
    best = [max(abs(z) for z in naive_splits(runs, index).values()) for index in indexes]
    counts = [[0, 0] for _ in indexes]
    for _ in range(DECISION_DRAWS):
        rewards = [run.passed for run in runs]
        rng.shuffle(rewards)
        mixed = [replace(run, passed=passed) for run, passed in zip(runs, rewards, strict=True)]
        tops = [max(abs(z) for z in naive_splits(mixed, index).values()) for index in indexes]
        for place, top in enumerate(best):
            counts[place][0] += max(tops[: place + 1]) >= top - 1e-6
            counts[place][1] += max(tops) >= top - 1e-6
    return [(a / DECISION_DRAWS, b / DECISION_DRAWS) for a, b in counts]


def check_decision(result: Result, wanted: list[tuple[float, float]]) -> None:
    gap = wanted[0][1] - wanted[0][0]
    result.require("early.decision", "the_2_p_values_are_far_apart", gap > 0.15, wanted)
    report = early.analyse("task", decision_runs(), DECISION_COMMANDS, STAT_DRAWS * 10, 1)
    for row, pair in zip(report.rows, wanted, strict=True):
        found = (row.p_to_index, row.p_search)
        good = all(abs((a or 0.0) - b) <= P_ERROR_MAX for a, b in zip(found, pair, strict=True))
        result.require("early.decision", TRUE_P, good, (row.index, found, pair))
    first = min((n for n, pair in enumerate(wanted, 1) if pair[1] <= stats.LEVEL), default=None)
    result.require("early.decision", "the_whole_search_counts", report.first_index == first, first)


def check_reports(result: Result) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        result.require("early.report", invariant, good, detail)

    plan = ((0, True, 19, 20), (0, False, 48, 80), (1, True, 8, 80), (1, False, 0, 20))
    runs = []
    for place, marked, passed, size in plan:
        for number in range(size):
            name = f"run{place}{marked}{number:03}"
            command = (MARK if marked else "zip",)
            image, record = STRATA[place]
            runs.append(Run(name, "task", image, record, number < passed, command))
    report = early.analyse("task", runs, 1, STAT_DRAWS, 1)
    row, text = report.rows[0], "\n".join(early.show(report))
    good = report.first_index == 1 and row.goes_with == "pass" and row.pooled == "opposite"
    require("the_direction_is_that_of_the_strata", good, row)
    require("opposite_pooled_rates_are_named", "point the other way" in text, text)
    require("the_chosen_index_is_disclosed", "together chose this command index" in text, text)
    even = [
        Run(f"run{n:03}", "task", "original", False, n % 2 == 0, (MARK if n % 4 < 2 else "ls",))
        for n in range(16)
    ]
    plain = [replace(run, commands=("ls",)) for run in even]
    apart = [replace(run, record=run.commands[0] == MARK) for run in even]
    groups = (even, plain, apart)
    states = [early.analyse("task", group, 1, DRAWS, 1).rows[0].state for group in groups]
    wanted = ["splits tested, zero association", "no split to test"]
    wanted.append("no comparison inside the strata")
    require("each_state_has_its_name", states == wanted, states)
    large = [replace(run, name=f"{run.name}-{n}") for run in even for n in range(3)]
    texts = [early.analyse("task", group, 1, DRAWS, 1).sentence for group in (even, large)]
    good = "Limit: with only 16 graded runs" in texts[0] and "Limit" not in texts[1]
    require("a_small_sample_has_a_limit_line", good, texts)


def check_bugs(seed: int, result: Result, pairs: list[tuple[float, float]]) -> dict[str, float]:
    def world(scratch: Result) -> None:
        with patched((stats, "PLACEMENTS_MAX", SMALL_MAX)):
            check_world(scratch, random.Random(f"midgame-early-bug/{seed}"), "null")

    known = "the_495_placements_give_no_find"
    bugs: tuple[tuple[Any, str, Callable, Callable[[Result], object], str], ...] = (
        (stats, "cell_of", ignores_strata, world, "a_shuffle_keeps_the_passes_of_each_stratum"),
        (stats, "cell_of", ignores_reach, world, "a_shuffle_keeps_the_passes_of_each_reach_class"),
        (stats, "signs_at", reads_ahead, world, "a_later_command_changes_nothing"),
        (early, "left_out_right", uses_the_left_out, world, "the_left_out_run_is_never_used"),
        (stats, "p_values", p_to_the_index, partial(check_decision, wanted=pairs), TRUE_P),
        (early, "left_out_line", hides_the_choice, check_reports, "the_chosen_index_is_disclosed"),
        (stats, "p_value", drops_the_data, check_calibration, "the_known_p_is_printed"),
        (stats, "upper_bound", lambda reached, draws: reached / draws, check_calibration, known),
        (stats, "has_comparison", lambda *_: True, check_reports, "each_state_has_its_name"),
    )
    for module, name, bug, check, invariant in bugs:
        scratch = Result(seed)
        with patched((module, name, bug)):
            check(scratch)
        caught = {violation.invariant for violation in scratch.violations}
        result.require("early.bugs", "a_planted_bug_is_caught", invariant in caught, invariant)
    table = {}
    for name, bug, kind in (
        ("maxima_of", tests_1_split, "null"),
        ("stratum_of", lambda run: "all", "confound"),
        ("cell_of", ignores_reach, "stops"),
    ):
        with patched((stats, name, bug), (stats, "PLACEMENTS_MAX", 0)):
            share = shares(seed, kind, BUG_WORLDS)["low_p"]
        result.require("early.bugs", "a_planted_bug_is_caught", share > FALSE_FIND_MAX, share)
        table[f"{name}_{kind}"] = share
    with patched((stats, "cell_of", ignores_reach)):
        share = stopped_finds(seed)
    result.require("early.bugs", "a_planted_bug_is_caught", share > FALSE_FIND_MAX, share)
    table["cell_of_48_runs"] = share
    return table


def measure_early(seed: int, result: Result) -> dict[str, dict[str, float]]:
    table = {}
    for kind, worlds in WORLDS.items():
        table[kind] = shares(seed, kind, worlds)
        result.scenarios += worlds
        key, invariant = "low_p", "false_finds_are_rare"
        if kind in ("weak", "strong"):
            key, invariant = "earlier", "no_find_before_the_planted_command"
        share = table[kind][key]
        result.require(f"early.{kind}", invariant, share <= FALSE_FIND_MAX, share)
    share = table["strong"]["exact"]
    result.require("early.strong", "the_planted_command_is_found", share >= FOUND_MIN, share)
    share = stopped_finds(seed)
    result.require("early.stopped", "early_stops_make_no_find", share == 0, share)
    pairs = naive_p_values(decision_runs(), random.Random(f"midgame-early/{seed}/decision"))
    check_decision(result, pairs)
    check_reports(result)
    table["stopped_48_runs"] = {"found": share}
    table["known_495_placements"] = check_calibration(result)
    table["bugs"] = check_bugs(seed, result, pairs)
    return table

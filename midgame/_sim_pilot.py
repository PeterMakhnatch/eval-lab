import json
import random
import shutil
import tempfile
from fractions import Fraction
from pathlib import Path

from midgame import spread
from midgame._sim_fakes import Result
from midgame._sim_pilot_world import PilotLab
from midgame._sim_spread import fill, places_of, second_outcome, second_spread
from midgame.export_mark import mark_of, write_mark
from midgame.pilot_ledger import job_name, locked
from midgame.pilot_rows import EXPORT
from midgame.spread_design import ATTEMPTS_MAX, BLOCKS, FAMILIES, PASSES_KEY, SLOTS

REFUSED = "RESULT: no result: the input is refused"
EARLY = (
    "ledger_edit",
    "design_change",
    "job_change",
    "never_ran",
    "interrupted_plan",
    "2_commands",
)
LATE = ("double_start", "dead_job", "quota_stop", "ledger_cut", "extra_trial", "reward_over_1")
ENDS = ("cut_repeat", "cut_row", "cut_bytes", "other_block", "late_grade", "open_block")
PILOT_FAULTS = tuple(f"pilot: {name}" for name in (*EARLY, *LATE, *ENDS, "lost_repeat"))


def note(lab: PilotLab, fault: str) -> None:
    assert f"pilot: {fault}" in PILOT_FAULTS
    lab.result.faults[f"pilot: {fault}"] += 1


def edited(lab: PilotLab, lines: list[str]) -> list[str]:
    place = lab.rng.randrange(1, len(lines))
    entry, kind = json.loads(lines[place]), lab.rng.choice(("change", "drop", "twice", "swap"))
    if kind == "drop" and place + 1 < len(lines):
        return [*lines[:place], *lines[place + 1 :]]
    if kind == "twice":
        return [*lines[: place + 1], *lines[place:]]
    if kind == "swap" and place > 1:
        return [*lines[: place - 1], lines[place], lines[place - 1], *lines[place + 1 :]]
    key = lab.rng.choice(sorted(set(entry) - {"seal", "event"}))
    value = entry[key]
    if isinstance(value, list):
        value = value[1:] or [value[0] % SLOTS + 1]
    else:
        value = value % 3 + 1 if isinstance(value, int) else value[:-1] + "x"
    return [*lines[:place], json.dumps({**entry, key: value}), *lines[place + 1 :]]


def edit_ledger(lab: PilotLab, block: int, attempt: int) -> None:
    kept = lab.ledger.read_text()
    for _ in range(3):
        lab.ledger.write_text("\n".join(edited(lab, kept.splitlines())) + "\n")
        for words in (("start", str(block), str(attempt)), ("next",), ("export",)):
            lab.refuse("pilot-ledger.jsonl, line ", *words)
    lab.ledger.write_text(kept)


def hurt_early(lab: PilotLab, fault: str, block: int, attempt: int) -> None:
    place, path = (str(block), str(attempt)), lab.job(block, attempt)
    if fault == "ledger_edit":
        edit_ledger(lab, block, attempt)
    elif fault in ("design_change", "job_change"):
        target = path if fault == "job_change" else lab.design_path
        kept = target.read_text()
        target.write_text(kept + "\n")
        text = "is not the one of the ledger"
        lab.refuse(text, "start", *place)
        target.write_text(kept)
    elif fault == "never_ran":
        lab.refuse("has no start in the ledger", "withdraw", *place)
        lab.expect("start", *place)
        lab.refuse("never ran", "dead", *place)
        lab.expect("withdraw", *place)
    elif fault == "2_commands":
        with locked(lab.ledger.parent):
            lab.refuse("another pilot command runs", "start", *place)
    else:
        assert fault == "interrupted_plan", fault
        text, before = path.read_text(), lab.ledger.read_text().splitlines(keepends=True)
        lab.ledger.write_text("".join(before[:-1]))
        lab.expect("plan", *place)
        good = path.read_text() == text and lab.ledger.read_text() == "".join(before)
        lab.sure("an_interrupted_plan_goes_on", good, fault)
    lab.refuse("is planned already", "plan", *place)


def play(lab: PilotLab, fault: str, block: int, attempt: int) -> None:
    path, runs, rate = lab.job(block, attempt), lab.runs, lab.fault_rate
    size = len(json.loads(path.read_text())["tasks"])
    if attempt == 2 and lab.rng.random() < 0.5:
        rate = 0.6
        note(lab, "lost_repeat")
    if fault == "quota_stop":
        lab.login_from = runs + lab.rng.randint(1, size)
    count = lab.rng.randint(0, size - 1) if fault == "dead_job" else None
    lab.play_trials(path, rate, count)
    lab.login_from = None
    if fault != "dead_job":
        lab.sure("a_running_job_is_not_read", lab.expect("next") == f"wait {block} {attempt}")
        lab.finish(path)


def hurt_late(lab: PilotLab, fault: str, block: int, attempt: int) -> None:
    place, job = (str(block), str(attempt)), job_name(block, attempt)
    if fault == "double_start":
        lab.refuse("no second start", "start", *place)
        lab.refuse("it ran", "withdraw", *place)
    elif fault == "dead_job":
        if attempt < ATTEMPTS_MAX:
            lab.refuse(f"not finished: {job}", "plan", str(block), str(attempt + 1))
        lab.sure("a_dead_job_is_waited_for", lab.expect("next") == f"wait {block} {attempt}")
        lab.expect("dead", *place)
        lab.refuse("has ended", "dead", *place)
    elif fault == "ledger_cut":
        kept = lab.ledger.read_text()
        lab.ledger.write_text("".join(kept.splitlines(keepends=True)[:-1]))
        for words in (("next",), ("start", *place), ("export",)):
            lab.refuse(f"{job} has no start in the ledger", *words)
        lab.ledger.write_text(kept)
    elif fault == "extra_trial" and lab.trials(block, attempt):
        trial = lab.trials(block, attempt)[0]
        extra = trial.with_name(f"{trial.name}x")
        shutil.copytree(trial, extra)
        code, _, err = lab.run("next")
        lab.sure("an_extra_trial_is_refused", code == 1 and bool(err), err)
        shutil.rmtree(extra)
    elif fault == "reward_over_1":
        rows = lab.true_rows()
        graded = [row for (b, _, a), row in rows.items() if (b, a) == (block, attempt)]
        chosen = lab.rng.choice([row for row in graded if row["graded"]] or [None])
        if chosen is not None:
            result = lab.home / "jobs" / job / chosen["trial"] / "result.json"
            told = json.loads(result.read_text())
            told["verifier_result"]["rewards"]["reward"] = lab.rng.choice((2.0, -1.0))
            result.write_text(json.dumps(told))
            lab.changed[chosen["trial"]] = {"reason": "reward_invalid", "reward": None}


def play_block(lab: PilotLab, block: int, early: str, late: str) -> None:
    for attempt in range(1, ATTEMPTS_MAX + 1):
        if not lab.is_open(block, attempt):
            break
        place = (str(block), str(attempt))
        lab.sure_step = f"b{block}-a{attempt}"
        lab.sure("the_next_step_is_told", lab.expect("next") == f"plan {block} {attempt}")
        lab.refuse("is not planned", "start", *place)
        lab.expect("plan", *place)
        lab.check_job(block, attempt)
        mine = attempt == 1 or lab.rng.random() < 0.3
        if mine:
            note(lab, early)
            hurt_early(lab, early, block, attempt)
        lab.sure("a_planned_job_waits", lab.expect("next") == f"start {block} {attempt}")
        lab.expect("start", *place)
        if mine:
            note(lab, late)
        play(lab, late if mine else "", block, attempt)
        if mine:
            hurt_late(lab, late, block, attempt)
        if block < BLOCKS and lab.true_lost(block, attempt) and attempt < ATTEMPTS_MAX:
            lab.refuse(f"block {block} is not closed", "plan", str(block + 1), "1")
            lab.refuse("block", "export")
            note(lab, "open_block")
    if not lab.true_lost(block, 1):
        lab.refuse("a graded run has no repeat", "plan", str(block), "2")


def check_rows(lab: PilotLab, rows: list[dict], told: dict[str, bool] | None) -> None:
    truth = lab.true_rows()
    seen = {(row["block"], row["slot"], row["attempt"]): row for row in rows}
    lab.sure("each_run_has_1_row", len(seen) == len(rows) and set(seen) == set(truth), len(rows))
    for place, row in truth.items():
        got = seen.get(place, {})
        keys = ("task", "state", "move", "start", "family", "graded", "trial")
        same = all(got.get(key) == row[key] for key in keys)
        same = same and (got["unmeasured_reason"] or "") == row["reason"]
        same = same and (not row["graded"] or got["reward"] == row["reward"])
        lab.sure("a_row_is_its_run", same, (place, row, got))
        passes = told[row["state"]] if told and row["move"] == "keep" else None
        lab.sure("a_keep_row_tells_its_moment", got.get(PASSES_KEY) == passes, place)
        good = got.get("job") == job_name(place[0], place[2])
        lab.sure("a_row_names_its_job", good, got.get("job"))


def check(lab: PilotLab, path: Path, *more: str) -> tuple[int, list[str], str]:
    words = ("check", str(path), "--design", str(lab.design_path), *more)
    code, out, err = lab.tool(spread.main, *words)
    return code, out.splitlines(), err


def check_result(lab: PilotLab, path: Path) -> str:
    code, lines, errors = check(lab, path, "--out")
    lab.sure("the_checker_accepts_the_export", code == 0, errors)
    saved = json.loads(path.with_name(f"{path.name}.spread.json").read_text())
    rows = [row | {PASSES_KEY: None} for row in lab.true_rows().values()]
    places, rng = places_of(rows, FAMILIES, False), random.Random(lab.result.seed)
    found = saved["groups"]["both"]["spread"]
    seen = set()
    for side in (0, 1, None, None):
        passed = fill(rng, rows, side)
        seen.add(second_outcome(passed, places))
        wanted = second_spread(passed, places)
        assert wanted is not None
        low, high = (Fraction(end) for end in found["V_minus_N"]) if found else (wanted, wanted)
        lab.sure("the_numbers_are_those_of_the_runs", low <= wanted <= high, (wanted, found))
    result, last = saved["result"], {}
    for (block, slot, _), row in sorted(lab.true_rows().items()):
        last[block, slot] = row
    lost = sum(not row["graded"] for row in last.values())
    if not lost and found:
        exact = found["completions"] == 1 and len(set(found["V_minus_N"])) == 1
        lab.sure("a_clean_pilot_has_1_number", exact, found)
        wanted = next(iter(seen))
        good = result == (wanted if wanted in (spread.GO, spread.STOP) else spread.NONE)
        lab.sure("a_clean_pilot_has_its_word", good and len(seen) == 1, (result, seen))
    safe = result == spread.NONE or seen == {result}
    lab.sure("a_word_holds_for_each_unresolved_run", safe, (result, seen))
    lab.sure("the_result_line_is_there", any(f"RESULT: {result}" in line for line in lines))
    return f"{result}, {lost} unresolved"


def refuse_export(lab: PilotLab, fault: str, path: Path, data: bytes, *, mark: bool) -> None:
    kept, told = path.read_bytes(), mark_of(path).read_bytes()
    path.write_bytes(data)
    if mark:
        write_mark(path, lab.design_path.read_bytes(), lab.ledger)
    code, lines, errors = check(lab, path)
    good = code == 1 and lines == [REFUSED] and bool(errors)
    lab.sure("a_broken_export_has_no_result", good, (fault, lines[-1:], errors))
    note(lab, fault)
    path.write_bytes(kept)
    mark_of(path).write_bytes(told)


def hurt_export(lab: PilotLab, path: Path) -> None:
    lines = path.read_bytes().splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    last = {(row["block"], row["slot"]): number for number, row in enumerate(rows)}
    repeats = [number for number in last.values() if rows[number]["attempt"] > 1]
    for fault, number in (("cut_repeat", lab.rng.choice(repeats or [len(rows) - 1])),):
        data = b"".join(line for place, line in enumerate(lines) if place != number)
        refuse_export(lab, fault, path, data, mark=False)
    single = lab.rng.choice([n for n in last.values() if rows[n]["attempt"] == 1])
    data = b"".join(line for place, line in enumerate(lines) if place != single)
    refuse_export(lab, "cut_row", path, data, mark=True)
    whole = b"".join(lines)
    refuse_export(lab, "cut_bytes", path, whole[: lab.rng.randrange(len(whole))], mark=False)
    moved = {**rows[single], "block": rows[single]["block"] % BLOCKS + 1}
    changed = [*lines[:single], json.dumps(moved).encode() + b"\n", *lines[single + 1 :]]
    refuse_export(lab, "other_block", path, b"".join(changed), mark=True)


def grade_late(lab: PilotLab) -> None:
    rows, whole = lab.true_rows(), ("exception", "reward_invalid", "no_reward")
    again = {(b, slot) for (b, slot, attempt) in rows if attempt == 2}
    lost = [
        (place, row)
        for place, row in rows.items()
        if place[2] == 1 and place[:2] in again and row["reason"] in whole
    ]
    lost = [(place, row) for place, row in lost if row["trial"] not in lab.cut]
    if not lost:
        return
    (block, _, attempt), row = lab.rng.choice(lost)
    path = lab.home / "jobs" / job_name(block, attempt) / row["trial"] / "result.json"
    told = json.loads(path.read_text())
    good = {"exception_info": None, "reward_valid": True}
    good["verifier_result"] = {"rewards": {"reward": 1.0}}
    path.write_text(json.dumps({**told, **good}))
    code, _, err = lab.run("export")
    refused = code == 1 and "does not repeat the lost runs" in err
    lab.sure("a_grade_after_its_repeat_is_refused", refused, err)
    left = lab.ledger.with_name(EXPORT)
    lab.sure("a_refused_export_has_no_mark", not mark_of(left).exists())
    note(lab, "late_grade")


def pilot_world(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-pilot-") as raw:
        lab = PilotLab(result, Path(raw).resolve())
        lab.refuse("open the pilot first", "next")
        lab.expect("open")
        lab.refuse("is open already", "open")
        lab.refuse("block 1 is not closed", "plan", "2", "1")
        early = [*EARLY, *lab.rng.sample(EARLY, BLOCKS - len(EARLY))]
        late = [*LATE, *lab.rng.sample(LATE, BLOCKS - len(LATE))]
        lab.rng.shuffle(early)
        lab.rng.shuffle(late)
        for block in range(1, BLOCKS + 1):
            play_block(lab, block, early[block - 1], late[block - 1])
        lab.sure_step = "end"
        lab.sure("the_pilot_is_done", lab.expect("next").startswith("export "))
        lab.check_history()
        told, words = None, ()
        if lab.rng.random() < 0.6:
            keeps = [state for task in lab.table.values() for state in task["keep"]]
            told = {state: lab.rng.random() < 0.3 for state in keeps}
            passes = lab.root / "passes.json"
            passes.write_text(json.dumps(dict(list(told.items())[1:])))
            lab.refuse("does not name each KEEP state", "export", "--passes", str(passes))
            passes.write_text(json.dumps(told))
            words = ("--passes", str(passes))
        path = Path(lab.expect("export", *words))
        check_rows(lab, [json.loads(line) for line in path.read_text().splitlines()], told)
        word = check_result(lab, path)
        hurt_export(lab, path)
        grade_late(lab)
        result.events.append(["pilot", lab.fault_rate, len(lab.true_rows()), word])
        result.scenarios += 1

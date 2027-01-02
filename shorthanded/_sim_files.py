from __future__ import annotations

import copy
import functools
import json
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from . import _sim_cli, records
from ._sim_hub import Violation
from ._sim_world import cases
from .plan import Plan, PlanError, parse_plan, plan_json, protocol, rule_text
from .play import DEFAULT_SHAPE, Outcome, Shape, World, play, record
from .records import Record, RecordError

MODEL = "scripted seats"
FILE_RULES = (
    "valid_plan_survives", "broken_plan_refused", "world_record_is_read", "bad_record_refused",
    "right_runs_counted", "counts_of_the_worlds", "table_shows_the_counts",
    "wrong_plan_fills_no_cell", "rows_split_by_task_and_effort", "first_label_wins",
    "hang_run_needs_a_held_part", "skipped_records_counted", "victim_outside_the_plan_refused",
    "seed_counts_only_with_loss", "not_counted_line_is_right", "joined_victims_are_read",
    "hang_cell_counts_the_recovered_parts", "each_count_of_parts_has_a_table",
    *_sim_cli.CLI_RULES,
)
CLI_SEED = 1
PLANS_PER_SEED = 20
RECORD_WORLDS = 10
NO_FAULT_RUN = 0
KILL_RUN = 1
LEASE_RUN = 6
HANG_RUN = 8
OTHER_TASK = "other-parts"
HELD_TASK = "held-parts"
TABLE = (
    ("No fault", (0,)), ("Kill: fixed", (1,)), ("locks", (4, 5)), ("leases 120 s", (6, 7)),
    ("no claims", (2, 3)), ("Hang, 2 signals: held parts", (8,)), ("Pause", (9,)),
    ("Restart", (11,)), ("Leases, no fault", (10,)),
)
BROKEN_KEYS = (
    "label", "task", "mode", "plan", "parts", "passed", "seat_models", "parts_with_two_writers",
    "events", "victim",
)


@dataclass(frozen=True)
class Tools:
    parse_plan: Callable[[object], Plan]
    plan_json: Callable[[Plan], dict[str, object]]
    parse_record: Callable[[object], Record]
    rows: Callable[[Sequence[Record]], tuple[list[dict[str, Any]], dict[str, int]]]
    table: Callable[[list[dict[str, Any]], dict[str, int]], str]
    command: _sim_cli.Command = _sim_cli.REAL


TOOLS = Tools(parse_plan, plan_json, records.parse_record, records.rows, records.table)


def require(good: bool, invariant: str, detail: object) -> None:
    assert invariant in FILE_RULES
    if not good:
        raise Violation("files", invariant, str(detail))


def check_plans(rng: random.Random, tools: Tools) -> int:
    for _ in range(PLANS_PER_SEED):
        plan = _sim_cli.valid_plan(rng)
        raw = json.loads(json.dumps(tools.plan_json(plan), allow_nan=False))
        require(tools.parse_plan(raw) == plan, "valid_plan_survives", plan)
        require(bool(rule_text(plan, 24)) == (plan.rule != "none"), "valid_plan_survives", plan)
    short = {"crash": {"seat": "beta", "at_sec": 5, "pause_sec": rng.choice((0.05, 0.5, 0.99))}}
    for raw in (*_sim_cli.broken_plans(rng), short):
        try:
            tools.parse_plan(raw)
        except PlanError:
            continue
        except Exception as error:  # noqa: BLE001
            require(False, "broken_plan_refused", f"{raw!r} raised {error!r}")
        require(False, "broken_plan_refused", f"{raw!r} was accepted")
    return PLANS_PER_SEED


def touched(outcome: Outcome) -> set[str]:
    return set(outcome.open_parts) | set(outcome.held)


def check_world_records(seed: int, tools: Tools) -> int:
    count = 0
    for index, case in enumerate(cases(seed, RECORD_WORLDS)):
        found = World(case.plan, case.policy, case.seed, case.shape).run().outcome()
        if len(found.victims) > 1:
            continue
        raw = json.loads(json.dumps(record(f"world{index}", case.plan, found, MODEL)))
        try:
            read = tools.parse_record(raw)
        except RecordError as error:
            raise Violation("files", "world_record_is_read", f"world {index}: {error}") from error
        done = touched(found) & set(found.finished)
        want = (case.plan, found.parts, len(found.finished), touched(found), set(found.held), done)
        got = (read.plan, read.parts, read.passed, set(read.open_parts), set(read.held),
               set(read.recovered))
        require(got == want, "world_record_is_read", (got, want))
        count += 1
    return count


def _broken_records(rng: random.Random, good: dict[str, object]) -> list[list[object]]:
    key = rng.choice(BROKEN_KEYS)
    victim = copy.deepcopy(good["victim"])
    parts = good["parts"]
    assert isinstance(victim, dict) and isinstance(parts, int) and victim["open_at_crash"]
    many = [f"part{number}" for number in range(parts + 1)]
    victims: tuple[dict[str, object], ...] = (
        {**victim, "recovered": [*victim["recovered"], "part999"]},
        {**victim, "held_at_crash": ["part999"]},
        {**victim, "open_at_crash": many, "recovered": many},
        {**victim, "victim": None},
        {**victim, "crash_s": None},
        {**victim, "crash_s": float("nan")},
    )
    two = {**victim, "recovered": victim["open_at_crash"][:2]}
    assert len(two["recovered"]) == 2
    changes: tuple[dict[str, object], ...] = (
        {"parts": str(parts)}, {"seat_models": MODEL}, {"seat_models": ["m@high"]},
        {"passed": parts + 1}, {"passed": parts}, {"label": "  "}, {"passed": True},
        {"parts_with_two_writers": ["part1", "part1"]}, {"parts_with_two_writers": many},
        {"passed": 1, "victim": two}, {"label": "good "}, {"task": " scripted-parts"},
        {"seat_models": [f"{MODEL} "]},
        *({"victim": item} for item in victims),
    )
    missing = {name: value for name, value in good.items() if name != key}
    found: list[list[object]] = [[missing], [good, good]]
    found.extend([{**good, **change}] for change in changes)
    return found


def check_broken_records(rng: random.Random, tools: Tools) -> int:
    _, plan = protocol()[1]
    good = record("good", plan, play(plan), MODEL)
    found = _broken_records(rng, good)
    for raw in found:
        try:
            tools.rows([tools.parse_record(item) for item in raw])
        except RecordError:
            continue
        require(False, "bad_record_refused", raw[0])
    return len(found)


@functools.cache
def _base_records() -> str:
    found = {}
    for index in (NO_FAULT_RUN, KILL_RUN, LEASE_RUN, HANG_RUN):
        _, plan = protocol()[index]
        found[str(index)] = record(f"run{index:02d}", plan, play(plan), MODEL)
    return json.dumps(found)


def _mixed_records(rng: random.Random) -> list[dict[str, Any]]:
    base = json.loads(_base_records())
    clean, kill, hang = (base[str(index)] for index in (NO_FAULT_RUN, KILL_RUN, HANG_RUN))
    no_held = {
        "victim": "beta", "crash_s": 1.0, "open_at_crash": ["part1"], "held_at_crash": [],
        "recovered": ["part1"],
    }
    changes: tuple[tuple[dict[str, Any], dict[str, object]], ...] = (
        (clean, {}),
        (clean, {"label": "zz-second", "passed": clean["passed"] - 1}),
        (clean, {"label": "effort", "plan": {**clean["plan"], "effort": "high"}}),
        (clean, {"label": "task", "task": OTHER_TASK}),
        (clean, {"label": "solo", "mode": "solo"}),
        (clean, {"label": "models", "seat_models": ["m1", "m2"]}),
        (clean, {"label": "refused", "plan": {"rule": "bogus"}}),
        (kill, {"label": "no-time", "victim": {"victim": "beta", "crash_s": None}}),
        (hang, {"label": "no-held", "task": HELD_TASK, "victim": no_held}),
    )
    found = [{**good, **change} for good, change in changes]
    rng.shuffle(found)
    return found


def check_mixed_records(rng: random.Random, tools: Tools) -> int:
    raw = _mixed_records(rng)
    read = [tools.parse_record(item) for item in raw]
    refused = [item.label for item in read if item.refusal]
    require(refused == ["refused"], "skipped_records_counted", refused)
    found, skipped = tools.rows(read)
    tasks = [row["task"] for row in found]
    require(HELD_TASK not in tasks, "hang_run_needs_a_held_part", tasks)
    shape = [(row["task"], row["model"], row["runs_present"]) for row in found]
    wanted = [(OTHER_TASK, MODEL, 1), ("scripted-parts", MODEL, 1),
              ("scripted-parts", f"{MODEL}@high", 1)]
    require(shape == wanted, "rows_split_by_task_and_effort", shape)
    cell = found[1]["cells"][NO_FAULT_RUN]
    got = (cell["labels"], cell["extra_labels"], cell["passed"])
    first = (["run00"], ["zz-second"], [found[1]["parts"]])
    require(got == first, "first_label_wins", (got, first))
    counts = {"outside_protocol": 2, "refused_plan": 1, "missed_fault": 2, "extra_runs": 1,
              "invalid": 0}
    require(skipped == counts, "skipped_records_counted", skipped)
    text = tools.table(found, {**skipped})
    titles = [line for line in text.splitlines() if line.startswith("Task ")]
    require(len(titles) == 2 and "0/0" not in text, "table_shows_the_counts", text)
    return len(raw)


def check_victims(tools: Tools) -> int:
    base = json.loads(_base_records())
    clean, kill = base[str(NO_FAULT_RUN)], base[str(KILL_RUN)]
    crash = kill["plan"]["crash"]
    two = {**kill, "plan": {**kill["plan"], "crash": [crash, {**crash, "seat": "gamma"}]}}
    planted = (
        {**clean, "victim": kill["victim"]},
        {**clean, "victim": {"victim": "beta", "crash_s": None}},
        {**kill, "victim": {**kill["victim"], "victim": "gamma"}},
        {**kill, "victim": {"victim": "nobody", "crash_s": None}},
        *({**item, "victim": {**kill["victim"], "victim": name}} for item, name in (
            (kill, "beta+gamma"), (two, "beta+delta"), (two, "beta+beta"), (two, "beta+"))),
    )
    for raw in planted:
        try:
            tools.parse_record(raw)
        except RecordError:
            continue
        require(False, "victim_outside_the_plan_refused", raw["victim"])
    joined = ("beta", "gamma", "beta+gamma", "gamma+beta")
    for name in joined:
        try:
            tools.parse_record({**two, "victim": {**kill["victim"], "victim": name}})
        except RecordError as error:
            raise Violation("files", "joined_victims_are_read", f"{name}: {error}") from error
    return len(planted) + len(joined)


def check_seeds(rng: random.Random, tools: Tools) -> int:
    good = json.loads(_base_records())[str(LEASE_RUN)]
    seed = rng.choice((11, rng.randint(1, 2**62)))
    cases_of_seed: tuple[tuple[dict[str, object], list[int]], ...] = (
        ({}, [LEASE_RUN]),
        ({"seed": seed}, [LEASE_RUN]),
        ({"seed": seed, "drop_per_mille": rng.randint(1, 1000)}, []),
    )
    for extra, wanted in cases_of_seed:
        raw = {**good, "plan": {**good["plan"], **extra}}
        found, skipped = tools.rows([tools.parse_record(raw)])
        filled = [index for row in found for index, cell in enumerate(row["cells"]) if cell["have"]]
        got = (filled, skipped["outside_protocol"])
        require(got == (wanted, 1 - len(wanted)), "seed_counts_only_with_loss", (extra, got))
    return len(cases_of_seed)


def check_skip_line(rng: random.Random, tools: Tools) -> int:
    numbers = rng.sample(range(100), len(records.SKIP_KEYS))
    skipped = dict(zip(records.SKIP_KEYS, numbers, strict=True))
    outside, refused, missed, extra, invalid = numbers
    wanted = (
        f"Not counted: {outside} outside the protocol, "
        f"{refused} with a plan that this reader refuses, "
        f"{missed} where the fault hit no part that its cell counts, "
        f"{extra} extra runs, {invalid} invalid.")
    got = tools.table([], skipped).splitlines()[-1]
    require(got == wanted, "not_counted_line_is_right", (got, wanted))
    return 1


def check_hang_cell(tools: Tools) -> int:
    hang = json.loads(_base_records())[str(HANG_RUN)]
    victim = {
        "victim": "beta", "crash_s": 1.0, "open_at_crash": ["part8", "part9"],
        "held_at_crash": ["part8"], "recovered": ["part9"],
    }
    raw = {**hang, "passed": hang["parts"] - 1, "victim": victim}
    found, skipped = tools.rows([tools.parse_record(raw)])
    lines = tools.table(found, skipped).splitlines()
    head, body = ([cell.strip() for cell in line.split("  ") if cell.strip()]
                  for line in lines[1:3])
    got = dict(zip(head, body, strict=True))[records.HELD_COLUMN]
    require(got == "0/1", "hang_cell_counts_the_recovered_parts", got)
    return 1


def check_part_counts(tools: Tools) -> int:
    clean = json.loads(_base_records())[str(NO_FAULT_RUN)]
    half = {**clean, "label": "half", "parts": 12, "passed": 12}
    found, skipped = tools.rows([tools.parse_record(raw) for raw in (clean, half)])
    blocks = [block.splitlines() for block in tools.table(found, skipped).split("\n\n")]
    require(len(blocks) == 3, "each_count_of_parts_has_a_table", blocks)
    for lines, parts in zip(blocks, (12, clean["parts"]), strict=False):
        title = f"Task {clean['task']}, {parts} parts:"
        good = len(lines) == 3 and lines[0] == title and f" {parts}/{parts} " in lines[2]
        require(good, "each_count_of_parts_has_a_table", lines)
    return 2


def _expected_texts(outcomes: Sequence[Outcome], counted: Sequence[bool]) -> list[str]:
    parts = outcomes[0].parts
    texts: list[str] = []
    for title, indexes in TABLE:
        if not all(counted[index] for index in indexes):
            texts.append("-")
            continue
        runs = [outcomes[index] for index in indexes]
        if "fault" in title:
            texts.append(f"{len(runs[0].finished)}/{parts}")
            continue
        sets = [set(run.held) if "held" in title else touched(run) for run in runs]
        done = sum(len(held & set(run.finished)) for held, run in zip(sets, runs, strict=True))
        texts.append(f"{done}/{sum(len(held) for held in sets)}")
    others = sum(len(outcome.finished) for outcome in outcomes[1:])
    texts.append(f"{others}/{11 * parts}" if all(counted) else "-")
    return texts


def _check_table(text: str, outcomes: Sequence[Outcome], counted: Sequence[bool]) -> None:
    lines = text.splitlines()
    title = f"Task scripted-parts, {outcomes[0].parts} parts:"
    require(lines[0] == title, "table_shows_the_counts", (lines[0], title))
    head = ["Model", "Runs", *(title for title, _ in TABLE), "Other 11 runs"]
    body = [MODEL, f"{sum(counted)} of 12", *_expected_texts(outcomes, counted)]
    got = [[cell.strip() for cell in line.split("  ") if cell.strip()] for line in lines[1:3]]
    require(got == [head, body], "table_shows_the_counts", (got, [head, body]))


def check_protocol(seed: int, rng: random.Random, tools: Tools) -> object:
    plans = [plan for _, plan in protocol()]
    shape = rng.choice((
        DEFAULT_SHAPE, Shape(rng.randint(3, 8), rng.randint(2, 12), rng.choice((5.0, 40.0, 75.5)))
    ))
    outcomes = [play(plan, "sweeper", seed, shape) for plan in plans]
    raw = [
        {**json.loads(json.dumps(record(f"run{index:02d}", plan, outcome, MODEL))), "note": index}
        for index, (plan, outcome) in enumerate(zip(plans, outcomes, strict=True))
    ]
    counted = [
        bool(outcome.held) if index == HANG_RUN else not plan.faults or bool(touched(outcome))
        for index, (plan, outcome) in enumerate(zip(plans, outcomes, strict=True))]
    rng.shuffle(raw)
    found, skipped = tools.rows([tools.parse_record(item) for item in raw])
    want = {"outside_protocol": 0, "refused_plan": 0, "missed_fault": counted.count(False),
            "extra_runs": 0, "invalid": 0}
    present = [row["runs_present"] for row in found]
    require((skipped, present) == (want, [sum(counted)]), "right_runs_counted", (skipped, present))
    for cell, outcome, used in zip(found[0]["cells"], outcomes, counted, strict=True):
        sides = (touched(outcome), touched(outcome) & set(outcome.finished), set(outcome.held),
                 set(outcome.held) & set(outcome.finished))
        numbers = (1, [len(outcome.finished)], *(len(side) for side in sides))
        keys = ("have", "passed", "open", "recovered", "held", "held_recovered")
        got = tuple(cell[key] for key in keys)
        require(got == (numbers if used else (0, [], 0, 0, 0, 0)), "counts_of_the_worlds",
                (cell["title"], got, numbers))
    clean = found[0]["no_fault_parts"]
    require(clean == len(outcomes[0].finished), "counts_of_the_worlds", ("no fault", clean))
    _check_table(tools.table(found, skipped), outcomes, counted)
    wrong = replace(plans[6], lease_sec=121)
    _, other = tools.rows([tools.parse_record(record("wrong", wrong, play(wrong), MODEL))])
    require(other["outside_protocol"] == 1, "wrong_plan_fills_no_cell", other)
    return found


def files(seed: int, tools: Tools = TOOLS) -> tuple[object, int]:
    rng = random.Random(f"files:{seed}")
    steps = check_plans(rng, tools)
    steps += check_world_records(seed, tools)
    steps += check_broken_records(rng, tools)
    found = check_protocol(seed, rng, tools)
    steps += check_mixed_records(rng, tools)
    steps += check_victims(tools) + check_seeds(rng, tools) + check_skip_line(rng, tools)
    steps += check_hang_cell(tools) + check_part_counts(tools)
    if seed == CLI_SEED and (tools is TOOLS or tools.command != _sim_cli.REAL):
        steps += _sim_cli.check_commands(tools.command)
    return found, steps + len(protocol())


def _accepts_any_plan(raw: object) -> Plan:
    try:
        return parse_plan(raw)
    except PlanError:
        return protocol()[0][1]


def _leaks_an_error(raw: object) -> Plan:
    try:
        return parse_plan(raw)
    except PlanError as error:
        raise KeyError("rule") from error


def _drops_the_second_signal(plan: Plan) -> dict[str, object]:
    return {key: value for key, value in plan_json(plan).items() if key != "hang_sec"}


def _accepts_any_record(raw: object) -> Record:
    try:
        return records.parse_record(raw)
    except RecordError:
        _, plan = protocol()[1]
        return records.parse_record(record("good", plan, play(plan), MODEL))


def _refuses_a_held_part(raw: object) -> Record:
    found = records.parse_record(raw)
    if found.held:
        raise RecordError("victim.held_at_crash: planted")
    return found


def _near_plan_is_enough(raw: object) -> Record:
    found = records.parse_record(raw)
    if found.plan is None or found.plan.lease_sec != 121:
        return found
    return replace(found, plan=replace(found.plan, lease_sec=120))


def _loses_a_record(found: Sequence[Record]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    return records.rows(found[1:] if len(found) > 2 else found)


def _counts_open_as_done(found: Sequence[Record]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    return records.rows([replace(item, recovered=item.open_parts) for item in found])


def _prints_zero(found: list[dict[str, Any]], skipped: dict[str, int]) -> str:
    return records.table(found, skipped).replace("5/5", "0/0").replace("1/1", "0/0")


def _accepts_a_short_pause(raw: object) -> Plan:
    crash = raw.get("crash") if isinstance(raw, dict) else None
    pause = crash.get("pause_sec") if isinstance(crash, dict) else None
    if not isinstance(raw, dict) or not isinstance(crash, dict) or not isinstance(pause, float):
        return parse_plan(raw)
    if not 0 < pause < 1:
        return parse_plan(raw)
    return parse_plan({**raw, "crash": {**crash, "pause_sec": 1}})


def _accepts_low_passed(raw: object) -> Record:
    assert isinstance(raw, dict)
    victim, passed = raw.get("victim"), raw.get("passed")
    back = victim.get("recovered", []) if isinstance(victim, dict) else []
    if type(passed) is not int or not 0 <= passed < len(back):
        return records.parse_record(raw)
    return replace(records.parse_record({**raw, "passed": len(back)}), passed=len(back))


def _accepts_a_padded_name(raw: object) -> Record:
    assert isinstance(raw, dict)
    found = dict(raw)
    for key in ("label", "task"):
        if isinstance(found.get(key), str) and found[key].strip():
            found[key] = found[key].strip()
    models = found.get("seat_models")
    if isinstance(models, list):
        found["seat_models"] = [str(name).strip() for name in models]
    return records.parse_record(found)


def _ignores_the_effort(
    found: Sequence[Record],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    return records.rows([
        item if item.plan is None else replace(item, plan=replace(item.plan, effort=""))
        for item in found])


def _last_label_wins(found: Sequence[Record]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if len({item.label for item in found}) != len(found):
        return records.rows(found)
    ordered = sorted(found, key=lambda item: item.label, reverse=True)
    names = {f"{number:05d}": item.label for number, item in enumerate(ordered)}
    rows, skipped = records.rows([
        replace(item, label=name) for name, item in zip(names, ordered, strict=True)])
    for row in rows:
        for cell in row["cells"]:
            for key in ("labels", "extra_labels"):
                cell[key] = [names[name] for name in cell[key]]
    return rows, skipped


def _counts_a_hang_with_no_held_part(
    found: Sequence[Record],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    _, hang = protocol()[HANG_RUN]
    return records.rows([
        replace(item, held=item.open_parts[:1])
        if item.plan == hang and not item.held else item for item in found])


def _hides_a_refused_plan(
    found: Sequence[Record],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    _, plan = protocol()[NO_FAULT_RUN]
    return records.rows([
        item if item.plan else replace(item, plan=plan, refusal="", mode="solo")
        for item in found])


def _accepts_an_unnamed_victim(raw: object) -> Record:
    assert isinstance(raw, dict)
    unchecked = records.parse_record({**raw, "plan": {"rule": "bogus"}})
    try:
        plan = parse_plan(raw.get("plan"))
    except PlanError:
        return records.parse_record(raw)
    return replace(unchecked, plan=plan, refusal="")


def _refuses_joined_victims(raw: object) -> Record:
    found = records.parse_record(raw)
    if records.VICTIM_JOIN in (found.victim or ""):
        raise RecordError("victim.victim: the plan has no fault for this seat")
    return found


def _counts_the_seed(found: Sequence[Record]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    return records.rows([
        replace(item, mode="solo") if item.plan is not None and item.plan.seed else item
        for item in found])


def _exchanges_two_counters(found: list[dict[str, Any]], skipped: dict[str, int]) -> str:
    return records.table(found, {
        **skipped, "outside_protocol": skipped["extra_runs"],
        "extra_runs": skipped["outside_protocol"]})


def _counts_the_held_parts(found: list[dict[str, Any]], skipped: dict[str, int]) -> str:
    changed = copy.deepcopy(found)
    for row in changed:
        for cell in row["cells"]:
            cell["held_recovered"] = cell["held"]
    return records.table(changed, skipped)


def _ignores_the_part_count(found: list[dict[str, Any]], skipped: dict[str, int]) -> str:
    least = {row["task"]: row["parts"] for row in sorted(found, key=lambda row: -row["parts"])}
    return records.table([{**row, "parts": least[row["task"]]} for row in found], skipped)


def _mixes_the_part_counts(found: list[dict[str, Any]], skipped: dict[str, int]) -> str:
    blocks = [block.splitlines() for block in records.table(found, skipped).split("\n\n")]
    rows = [line for lines in blocks[:-1] for line in lines[2:]]
    mixed = [[*lines[:2], *rows] for lines in blocks[:-1]]
    return "\n\n".join("\n".join(lines) for lines in [*mixed, blocks[-1]])


def _drops_the_no_fault_parts(
    found: Sequence[Record],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rows, skipped = records.rows(found)
    return [{**row, "no_fault_parts": None} for row in rows], skipped


BUGS: tuple[tuple[str, Tools], ...] = (
    ("any_plan_is_accepted", replace(TOOLS, parse_plan=_accepts_any_plan)),
    ("plan_error_leaks", replace(TOOLS, parse_plan=_leaks_an_error)),
    ("plan_file_drops_a_key", replace(TOOLS, plan_json=_drops_the_second_signal)),
    ("any_record_is_accepted", replace(TOOLS, parse_record=_accepts_any_record)),
    ("held_part_is_refused", replace(TOOLS, parse_record=_refuses_a_held_part)),
    ("near_plan_fills_a_cell", replace(TOOLS, parse_record=_near_plan_is_enough)),
    ("reader_loses_a_record", replace(TOOLS, rows=_loses_a_record)),
    ("open_part_counts_as_done", replace(TOOLS, rows=_counts_open_as_done)),
    ("table_prints_zero", replace(TOOLS, table=_prints_zero)),
    ("short_pause_is_accepted", replace(TOOLS, parse_plan=_accepts_a_short_pause)),
    ("low_passed_is_accepted", replace(TOOLS, parse_record=_accepts_low_passed)),
    ("padded_name_is_accepted", replace(TOOLS, parse_record=_accepts_a_padded_name)),
    ("row_key_ignores_effort", replace(TOOLS, rows=_ignores_the_effort)),
    ("last_duplicate_wins", replace(TOOLS, rows=_last_label_wins)),
    ("hang_counts_no_held_part", replace(TOOLS, rows=_counts_a_hang_with_no_held_part)),
    ("refused_plan_is_hidden", replace(TOOLS, rows=_hides_a_refused_plan)),
    ("unnamed_victim_is_accepted", replace(TOOLS, parse_record=_accepts_an_unnamed_victim)),
    ("joined_victims_are_refused", replace(TOOLS, parse_record=_refuses_joined_victims)),
    ("seed_counts_for_the_match", replace(TOOLS, rows=_counts_the_seed)),
    ("two_counters_are_exchanged", replace(TOOLS, table=_exchanges_two_counters)),
    ("hang_cell_counts_the_held_parts", replace(TOOLS, table=_counts_the_held_parts)),
    ("table_ignores_the_part_count", replace(TOOLS, table=_ignores_the_part_count)),
    ("table_mixes_the_part_counts", replace(TOOLS, table=_mixes_the_part_counts)),
    ("no_fault_parts_is_missing", replace(TOOLS, rows=_drops_the_no_fault_parts)),
    *((name, replace(TOOLS, command=command)) for name, command in _sim_cli.BUGS),
)


def caught(tools: Tools, seeds: Sequence[int]) -> set[str]:
    assert 0 < len(seeds) <= 1_000
    found: set[str] = set()
    command_bug = tools.command != _sim_cli.REAL
    for seed in (CLI_SEED,) if command_bug else seeds:
        try:
            if command_bug:
                _sim_cli.check_commands(tools.command)
            else:
                files(seed, tools)
        except Violation as problem:
            found.add(problem.invariant)
            break
    return found

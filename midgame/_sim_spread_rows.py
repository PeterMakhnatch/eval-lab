import copy
import json
import random
from collections.abc import Callable
from pathlib import Path

from midgame.export_mark import write_mark
from midgame.spread_design import FAMILIES, PASSES_KEY, TASKS

SPAN = 0.207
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


def planned_tasks(rng: random.Random, names: list[str]) -> dict[str, dict]:
    tasks = {}
    for name in names:
        steps = rng.sample(range(1, 13), 2)
        tasks[name] = {
            "family": name.split("-")[0],
            "keep": [f"{name}-run{place}-s{step}" for place, step in enumerate(steps)],
            "restart": f"{name}-run0-s0",
            "original": f"{name}-origin-s0",
        }
    return tasks


def make_row(design: dict, run: dict, reward: int) -> dict:
    block, slot = run["block"], run["slot"]
    row = {"job": f"pilot-b{block}", "attempt": 1, "trial": f"{run['state']}__{block}x{slot}"}
    row |= {**run, "family": design["tasks"][run["task"]]["family"], "reward": reward}
    return row | {"graded": True, "unmeasured_reason": None, "exception_type": None}


def make_rows(rng: random.Random, design: dict, rates: Rates, told: bool) -> Rows:
    rows, odds, solved = [], {}, {}
    for name, task in design["tasks"].items():
        states = (*task["keep"], task["restart"], task["original"])
        odds |= dict(zip(states, (*rates[name], rates[name][2]), strict=True))
        solved |= {state: rng.random() < 0.25 for state in task["keep"]}
    for run in design["schedule"]:
        row = make_row(design, run, int(rng.random() < odds[run["state"]]))
        rows.append(row | ({PASSES_KEY: solved.get(run["state"])} if told else {}))
    return rows


def count_rows(design: dict, passed: dict[str, int]) -> Rows:
    left, rows = dict(passed), []
    for run in design["schedule"]:
        rows.append(make_row(design, run, int(left[run["state"]] > 0)))
        left[run["state"]] -= left[run["state"]] > 0
    assert not any(left.values()), left
    return rows


def text_of(rows: Rows) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


def write_export(path: Path, plan: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    ledger = path.with_name("ledger.jsonl")
    ledger.write_text("the ledger of this export\n", encoding="utf-8")
    write_mark(path, plan.read_bytes(), ledger)


def lose(rng: random.Random, row: dict) -> None:
    row |= {"graded": False, "reward": rng.choice((0, 0, 1, None))}
    row |= rng.choice(
        (
            {"unmeasured_reason": "exception", "exception_type": "AgentTimeoutError"},
            {"unmeasured_reason": "disk", "exception_type": None},
            {"unmeasured_reason": "missing", "exception_type": None, "trial": None},
        )
    )


def repeat_of(row: dict, attempt: int) -> dict:
    trial = f"{row['state']}__{row['block']}x{row['slot']}again{attempt}"
    return {**row, "job": f"pilot-b{row['block']}-again", "attempt": attempt, "trial": trial}


def plant_losses(rng: random.Random, rows: Rows) -> int:
    left = 0
    for row in rng.sample(rows, rng.randint(1, 10)):
        good, end = copy.deepcopy(row), rng.choice((1, 2, 2, 3, 3))
        lose(rng, row)
        for attempt in range(2, end + 1):
            again = repeat_of(good, attempt)
            if attempt < end or left < 5 and rng.random() < 0.4:
                lose(rng, again)
            rows.append(again)
        left += not rows[-1]["graded"] if end > 1 else 1
    return left


def drop(rows: Rows, unwanted: Callable[[dict], bool]) -> None:
    rows[:] = [row for row in rows if not unwanted(row)]


def bad_repeat(kind: str, rng: random.Random, rows: Rows, row: dict) -> None:
    good, state = dict(row), row["state"]
    if kind == "repeat_of_a_grade":
        rows.append(repeat_of(good, 2))
        return
    lose(rng, row)
    if kind == "skipped_attempt":
        rows.append(repeat_of(good, 3))
    elif kind == "fourth_attempt":
        for attempt in (2, 3, 4):
            rows.append(repeat_of(good, attempt))
            lose(rng, rows[-1])
    elif kind == "repeat_in_other_block":
        rows.append({**repeat_of(good, 2), "block": good["block"] % 8 + 1})
    else:
        assert kind == "repeat_in_other_slot", kind
        near = [r for r in rows if (r["state"], r["block"]) == (state, good["block"])]
        other = next(r for r in near if r["slot"] != good["slot"])
        rows.append(repeat_of(other, 2))


def bad_rows(kind: str, rng: random.Random, rows: Rows) -> None:
    row = rng.choice([row for row in rows if row["move"] == "keep"])
    task, state, family = row["task"], row["state"], row["family"]
    other = next(name for name in FAMILIES if name != family)
    changes: dict[str, dict] = {
        "extra_run": {"slot": 85},
        "unknown_move": {"move": rng.choice(("clear", "pool", "as it is", "KEEP"))},
        "unknown_family": {"family": "cobol"},
        "other_family": {"family": other},
        "keep_from_original": {"start": "original"},
        "graded_without_reward": {"reward": None},
        "lost_run_as_graded_fail": {"reward": 0, "unmeasured_reason": "exception"},
        "other_state": {"state": next(r["state"] for r in rows if r["state"] != state)},
        "other_block": {"block": row["block"] % 8 + 1},
        "bad_flag": {PASSES_KEY: "yes"},
        "reward_over_1": {"reward": 2},
        "reward_as_text": {"reward": "1"},
        "lost_run_with_reward_2": {"graded": False, "reward": 2, "unmeasured_reason": "disk"},
    }
    if kind == "duplicate_row":
        rows.insert(rng.randrange(len(rows)), dict(row))
    elif kind in ("missing_run", "missing_cell", "missing_task", "missing_family"):
        key = {"cell": "state", "task": "task", "family": "family"}.get(kind[8:])
        drop(rows, lambda r: r is row if key is None else r[key] == row[key])
    elif kind == "missing_key":
        del row[rng.choice(("start", "family", "graded", "attempt", "block", "slot", "trial"))]
    elif kind == "exchanged_families":
        pair = {task: other, f"{other}-level0": family}
        for mine in rows:
            mine["family"] = pair.get(mine["task"], mine["family"])
    elif kind == "origin_as_snapshot":
        for mine in rows:
            if mine["state"].endswith("-run0-s0"):
                mine["state"] = f"{mine['task']}-origin-s0"
    elif kind in changes:
        row |= changes[kind]
    else:
        bad_repeat(kind, rng, rows, row)


def bad_design(kind: str, rng: random.Random, design: dict) -> None:
    name = rng.choice(sorted(design["tasks"]))
    task, run = design["tasks"][name], rng.choice(design["schedule"])
    if kind == "other_family":
        task["family"] = next(family for family in FAMILIES if family != task["family"])
    elif kind == "missing_run":
        design["schedule"].remove(run)
    elif kind == "same_slot":
        run["slot"] = run["slot"] % 84 + 1
    elif kind == "other_block":
        mine = next(r for r in design["schedule"] if r["block"] == 1 and r["start"] == "original")
        other = next(r for r in design["schedule"] if r["block"] == 2 and r["move"] == "keep")
        mine["block"], other["block"] = 2, 1
        mine["slot"], other["slot"] = other["slot"], mine["slot"]
    elif kind == "origin_restart":
        task["restart"], task["original"] = f"{name}-origin-s0", name
    elif kind == "late_step":
        task["keep"][0] = f"{name}-run0-s13"
    elif kind == "five_tasks":
        del design["tasks"][name]
    elif kind == "same_state":
        task["keep"][1] = task["keep"][0]
    elif kind == "extra_key":
        run["reward"] = 1
    else:
        assert kind == "slot_as_text", kind
        run["slot"] = str(run["slot"])

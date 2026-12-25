import contextlib
import io
import json
import random
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from midgame import pilot_pool, spread
from midgame._sim_fakes import Result, patched
from midgame.spread_design import FAMILIES, read_strict

POOLS = 6
DRAWS = 13_200
WAVES_MAX = 200
BAD_POOLS = ("other_step", "unasked_run", "unknown_task", "same_name", "early_reserve", "text_flag")
BAD_POOLS += ("fifth_run", "other_seed", "list_as_task")
POOL_FAULTS = tuple(f"pool: {name}" for name in (*BAD_POOLS, "task_left", "broken_family"))
Hits = dict[str, list[bool]]


def make_lists(rng: random.Random) -> dict[str, dict]:
    names = [f"task-{number:02d}" for number in range(16)]
    rng.shuffle(names)
    halves = zip(FAMILIES, (names[:8], names[8:]), strict=True)
    return {family: {"level": mine[:6], "reserve": mine[6:]} for family, mine in halves}


def succeeds(hits: list[bool]) -> bool:
    first, later = sum(hits[:2]), sum(hits[2:4])
    return first + later >= 2 if first < 2 else True


def expected(lists: dict[str, dict], hits: Hits) -> tuple[dict[str, list[str]], list[str]]:
    stay: dict[str, list[str]] = {}
    broken = []
    for family, mine in lists.items():
        good = [task for task in (*mine["level"], *mine["reserve"]) if succeeds(hits[task])]
        stay[family] = good[:6]
        broken += [family] if len(good) < 6 else []
    return stay, broken


def tool(*words: str) -> tuple[int, list[str], str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = pilot_pool.main(list(words))
    return code, out.getvalue().splitlines(), err.getvalue()


def play_pool(result: Result, rng: random.Random, plan: dict, hits: Hits) -> list[dict]:
    rows: list[dict] = []
    for _ in range(WAVES_MAX):
        asked = list(pilot_pool.read_pool(plan, rows).asked)
        if not asked:
            break
        for run in rng.sample(asked, rng.randint(1, len(asked))):
            mine = [row for row in rows if row["task"] == run.task]
            fresh = run.run not in {row["run"] for row in mine}
            result.require("pool", "a_run_number_is_new", fresh, run)
            again = any(row["usable"] and row["step"] == run.step for row in mine)
            result.require("pool", "a_step_with_a_moment_is_not_asked", not again, run)
            result.require("pool", "a_step_is_a_drawn_step", run.step in plan["steps"][run.task])
            row = {"task": run.task, "run": run.run, "step": run.step}
            name = f"r{run.run}x{rng.randrange(10**6):06d}"
            rows.append({**row, "name": name, "usable": hits[run.task][run.run - 1]})
    counts = Counter(row["task"] for row in rows)
    result.require("pool", "a_task_has_at_most_4_pool_runs", max(counts.values()) <= 4, counts)
    result.require("pool", "the_pool_has_at_most_64_runs", len(rows) <= 64, len(rows))
    return rows


def check_pool(result: Result, plan: dict, hits: Hits, rows: list[dict]) -> None:
    lists, found = plan["lists"], pilot_pool.read_pool(plan, rows)
    stay, broken = expected(lists, hits)
    same = set(found.broken) <= set(broken) and bool(found.broken) == bool(broken)
    result.require("pool", "a_family_without_6_tasks_stops", same, (found, broken))
    result.require("pool", "no_run_is_asked_at_the_end", not found.asked)
    result.require("pool", "a_broken_pool_has_no_table", (found.tasks is None) == bool(broken))
    result.faults["pool: task_left"] += bool(found.left)
    result.faults["pool: broken_family"] += bool(broken)
    if found.tasks is None:
        return
    for family in FAMILIES:
        mine = {task for task, row in found.tasks.items() if row["family"] == family}
        same = mine == set(stay[family])
        result.require("pool", "a_reserve_task_takes_the_place", same, (mine, stay))
    for task, row in found.tasks.items():
        good = [r for r in rows if r["task"] == task and r["usable"]]
        states = {f"{task}-{r['name']}-s{r['step']}" for r in good}
        steps = {r["step"] for r in good}
        same = set(row["keep"]) == states and steps == set(plan["steps"][task])
        result.require("pool", "the_moments_are_the_drawn_steps", same, (row, good))
        first = min(good, key=lambda r: r["run"])["name"]
        result.require("pool", "the_first_run_gives_step_0", row["restart"] == f"{task}-{first}-s0")
    design = spread.build_design(found.tasks, 1)
    result.require("pool", "the_table_gives_a_design", len(design["schedule"]) == 672)


def bad_pool(rng: random.Random, kind: str, plan: dict, rows: list[dict]) -> None:
    row, task = rng.choice(rows), rng.choice(rows)["task"]
    if kind == "other_step":
        row["step"] = row["step"] % 12 + 1
    elif kind == "unasked_run":
        mine = max((r for r in rows if r["task"] == task), key=lambda r: r["run"])
        rows.remove(mine)
        rows.append({**mine, "run": 4 if mine["run"] < 4 else 5})
    elif kind == "unknown_task":
        row["task"] = "task-99"
    elif kind == "same_name":
        rows.append({**row, "run": row["run"] + 1})
    elif kind == "early_reserve":
        name = plan["lists"][FAMILIES[0]]["reserve"][1]
        rows[:] = [r for r in rows if r["task"] != name]
        gone = plan["lists"][FAMILIES[0]]["level"][0]
        rows[:] = [r for r in rows if r["task"] != gone]
        step = plan["steps"][name][0]
        rows.append({"task": name, "run": 1, "step": step, "name": "early", "usable": True})
        for mine in rows:
            mine["usable"] = True
    elif kind == "list_as_task":
        row["task"] = [row["task"]]
    elif kind == "text_flag":
        row["usable"] = "yes"
    elif kind == "fifth_run":
        rows.append({**row, "run": 5, "name": "fifth"})
    else:
        assert kind == "other_seed", kind
        plan["seed"] += 1


def check_bad(result: Result, rng: random.Random, plan: dict, rows: list[dict]) -> None:
    for kind in BAD_POOLS:
        changed, mine = json.loads(json.dumps([plan, rows]))
        bad_pool(rng, kind, changed, mine)
        result.faults[f"pool: {kind}"] += 1
        try:
            pilot_pool.read_pool(changed, mine)
        except ValueError as error:
            result.require("pool.refuse", "a_refusal_names_its_reason", bool(str(error)), kind)
            continue
        result.require("pool.refuse", "a_wrong_pool_is_refused", False, kind)


def check_files(result: Result, plan: dict, rows: list[dict], home: Path) -> None:
    lists, path, table, done = (home / name for name in ("lists", "pool", "table", "outcomes"))
    lists.write_text(json.dumps(plan["lists"]))
    seed = plan["seed"]
    for more, wanted in ((0, 0), (0, 0), (1, 1)):
        code, _, err = tool("plan", str(lists), str(path), "--seed", str(seed + more))
        result.require("pool.tool", "a_pool_plan_is_not_replaced", code == wanted, err)
    result.require("pool.tool", "a_seed_gives_1_plan", json.loads(path.read_text()) == plan)
    done.write_text("".join(json.dumps(row) + "\n" for row in rows))
    found = pilot_pool.read_pool(plan, rows)
    code, lines, err = tool("next", str(path), str(done))
    told = [f"RESULT: no result: the family {name} is repaired first" for name in found.broken]
    good = code == 0 and [line for line in lines if line.startswith("RESULT")] == told
    result.require("pool.tool", "a_broken_family_is_told", good, (lines, err))
    many = home / "many"
    many.write_text("not read\n" * 65)
    code, _, err = tool("next", str(path), str(many))
    good = code == 1 and "many has more than 64 pool runs" in err
    result.require("pool.tool", "the_limit_comes_before_the_lines", good, err)
    code, _, err = tool("tasks", str(path), str(done), str(table))
    good = code == int(found.tasks is None) and table.exists() == (code == 0)
    result.require("pool.tool", "only_a_whole_pool_has_a_table", good, err)
    if table.exists():
        same = read_strict(table.read_text()) == found.tasks
        result.require("pool.tool", "the_table_is_the_pool", same)


def redraw(seed: int, task: str) -> list[int]:
    return random.Random(f"midgame-pilot-pool/{seed}/{task}").sample(list(range(1, 13)), 2)


def check_spread(result: Result) -> None:
    pairs: Counter[tuple[int, ...]] = Counter()
    for seed in range(DRAWS):
        pairs[tuple(pilot_pool.steps_of(seed, "task-00"))] += 1
    mean = DRAWS / 132
    good = len(pairs) == 132 and all(abs(n - mean) < 6 * mean**0.5 for n in pairs.values())
    result.require("pool", "each_pair_of_steps_is_equally_likely", good, sorted(pairs.items())[:9])


def pool_world(result: Result) -> None:
    rng = random.Random(f"midgame-pool-world/{result.seed}")
    for _ in range(POOLS):
        lists, odds = make_lists(rng), rng.choice((0.5, 0.8, 0.95))
        plan = pilot_pool.build_pool(lists, rng.getrandbits(32))
        good = all(len(set(s)) == 2 and set(s) <= set(range(1, 13)) for s in plan["steps"].values())
        result.require("pool", "2_steps_from_1_to_12", good and len(plan["steps"]) == 16)
        drawn = {name: redraw(plan["seed"], name) for name in plan["steps"]}
        result.require("pool", "the_steps_are_the_draw_of_the_seed", drawn == plan["steps"], plan)
        hits = {task: [rng.random() < odds for _ in range(6)] for task in plan["steps"]}
        rows = play_pool(result, rng, plan, hits)
        check_pool(result, plan, hits, rows)
        check_bad(result, rng, plan, rows)
        with tempfile.TemporaryDirectory(prefix="midgame-pool-") as home:
            check_files(result, plan, rows, Path(home))
        result.events.append(["pool", odds, len(rows)])
    result.scenarios += POOLS


def last_run_name(real: Any) -> Any:
    def row_of(family: str, task: str, moments: tuple[dict, ...]) -> dict:
        last = max(moments, key=lambda row: row["run"])["name"]
        return {**real(family, task, moments), "restart": f"{task}-{last}-s0"}

    return row_of


def early_steps(seed: int, task: str) -> list[int]:
    return random.Random(f"midgame-pilot-pool/{seed}/{task}").sample(range(1, 7), 2)


def pool_cases(result: Result) -> None:
    check_spread(result)
    bugs: tuple[tuple[Any, str, Any, str], ...] = (
        (pilot_pool, "RUNS_MAX", 5, "a_task_has_at_most_4_pool_runs"),
        (pilot_pool.Progress, "leaves", False, "the_world_ends"),
        (pilot_pool, "table_row", last_run_name(pilot_pool.table_row), "the_first_run_gives"),
        (pilot_pool, "steps_of", early_steps, "the_steps_are_the_draw_of_the_seed"),
        (pilot_pool, "check_pool", lambda plan: plan, "a_wrong_pool_is_refused"),
    )
    for target, name, bug, wanted in bugs:
        scratch = Result(result.seed)
        with patched((target, name, bug)):
            try:
                pool_world(scratch)
            except (AssertionError, ValueError, KeyError, IndexError) as error:
                scratch.require("pool", "the_world_ends", False, error)
        caught = [violation.format() for violation in scratch.violations]
        good = any(wanted in text for text in caught)
        result.require("pool.bugs", "a_planted_bug_is_caught", good, (wanted, caught[:2]))
    result.scenarios += len(bugs)

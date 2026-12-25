import argparse
import json
import random
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from midgame.desk import (
    AGAIN,
    FINAL_JOBS_MAX,
    SEED,
    Dead,
    Desk,
    check_dead,
    files,
    missing_retries,
    new_job,
    pool_agent,
    pool_kind,
    read_pool,
    rows_of,
    run_name,
    test_tasks,
    write_again,
)
from midgame.disk import words_line
from midgame.export import CHECK_KEY, refuse_free_text, refuse_private, scan
from midgame.gate_sizes import keep_sizes, read_sizes, started_jobs
from midgame.play import START_FILE
from midgame.points import (
    IMAGE_LINE,
    check_moment,
    moment_problem,
    write_final,
    write_origin,
    write_state,
    write_whole,
)
from midgame.runs import IN_BAND_ENOUGH, IN_BAND_GO, band_limits, in_band, next_job
from midgame.screen_files import read_screen_files, signs_line
from midgame.settings import BATCH_SIGN_KEY, RECORD_KEY

RUNS = 8
MOMENTS = {IN_BAND_GO: 4, IN_BAND_ENOUGH: 3}
STATE_BYTES_MAX = 300_000_000
MB = 1_000_000
STATE_MB_FROZEN, STATE_MB_TOP = STATE_BYTES_MAX // MB, 5000
DOCKER_TIMEOUT_SEC = 180
IMAGE = re.compile(r"midgame/([a-z0-9._-]+):(step-[0-9]+|final)")
PASS, FAIL, UNMEASURED = "pass", "fail", "unmeasured"
Trial = tuple[Path, dict]
RAISED = re.compile(r" \(limit ([0-9]+) MB, frozen value [0-9]+ MB\)$")
GATES = ("final_state", "stored_state", "tokens")


def choose_tasks(desk: Desk, ledger: Path, without: tuple[str, ...]) -> dict:
    order, rows = read_screen_files(desk.experiment / "allowlist.json", ledger)
    settings, design = desk.settings, desk.design
    line = signs_line(desk.experiment / "allowlist.json", ledger, settings.get(BATCH_SIGN_KEY))
    if line:
        print(line, file=sys.stderr)
    enough, least = band_limits(design)
    if next_job(order, rows, enough) is not None:
        raise ValueError("the screen is not finished")
    if not set(without) <= set(order):
        raise ValueError("a task that leaves is not in the allowlist")
    band = in_band(order, rows)
    size = enough if len(band) >= enough else least
    left = [task for task in band if task not in without]
    tasks = left[:size] if len(band) >= least else []
    chosen = {
        "in_band": band,
        "without": list(without),
        "design_tasks": size,
        "moments_per_task": design["moments"] if design else MOMENTS[size],
        "tasks": tasks,
    }
    return chosen | ({RECORD_KEY: settings} if settings else {})


def possible_images(path: Path, record: dict) -> list[str]:
    head = f"midgame/{run_name(path.name)}"
    if record["image_problems"]:
        steps = range(1, len(record["steps"]) + 2)
        return [*(f"{head}:step-{step}" for step in steps), f"{head}:final"]
    named = [record["kept_image"], record["final_image"]]
    assert all(name.startswith(f"{head}:") for name in named if name), "an image of another run"
    return [name for name in named if name]


def usable(row: dict, record: dict) -> bool:
    good = row["graded"] and row["replies"] >= 2 and not record["image_problems"]
    assert not good or record["kept_step"] is not None, "a run with 2 replies kept a step"
    return good


def gives_moment(path: Path, record: dict) -> bool:
    problem = moment_problem(record, record["kept_step"])
    if problem:
        print(f"{path.name}: {problem}", file=sys.stderr)
    return not problem


def clear_states(desk: Desk, task: str, chosen: list[tuple[str, int]]) -> None:
    form = re.compile(rf"{re.escape(task)}-(?:[a-z0-9]+-s[0-9]+|[a-z0-9]+-final)")
    wanted = {f"{task}-{trial.rsplit('__', 1)[-1].lower()}-s{step}" for trial, step in chosen}
    wanted |= {f"{task}-origin-s0"} if chosen else set()
    for folder in (desk.states, desk.finals):
        found = [entry for entry in scan(folder) if form.fullmatch(entry.name)]
        strange = [entry.name for entry in found if entry.name not in wanted]
        if strange and folder == desk.states:
            raise ValueError(f"an earlier draw of {task} chose another moment: {strange[0]}")
        for entry in found:
            print(f"{entry.name}: left by an interrupted draw, made again", file=sys.stderr)
            shutil.rmtree(entry)


def choose_moments(
    desk: Desk, task: str, good: list[Trial], count: int
) -> tuple[list[Trial], Trial | None]:
    chosen = random.Random(f"{SEED}/{task}").sample(good, count)
    finals = [item for item in good if item[1]["final_image"]]
    names = [[path.name, record["kept_step"]] for path, record in chosen]
    choice: dict[str, Any] = {"moments": names, "final": finals[0][0].name if finals else ""}
    if (desk.work / f"choice-{task}.json").exists():
        choice = desk.read(f"choice-{task}")
        print(f"{task}: an interrupted draw goes on with its saved choice", file=sys.stderr)
    else:
        desk.write(f"choice-{task}", choice)
    found = {path.name: (path, record) for path, record in good}
    lost = {name for name, _ in choice["moments"]} | {choice["final"]} - {""}
    if not lost <= set(found):
        raise ValueError(f"{task}: a run of the saved choice has no usable record now")
    chosen = [found[name] for name, _ in choice["moments"]]
    if [record["kept_step"] for _, record in chosen] != [step for _, step in choice["moments"]]:
        raise ValueError(f"{task}: a run of the saved choice has another kept step now")
    return chosen, found[choice["final"]] if choice["final"] else None


def draw(desk: Desk, task: str, dead: Dead) -> dict:
    count = desk.read("tasks")["moments_per_task"]
    if (desk.work / f"draw-{task}.json").exists():
        raise ValueError(f"the moments of {task} are drawn already")
    kind = pool_kind(desk, task)
    missing = missing_retries(desk, kind, dead)
    if missing:
        raise ValueError(f"lost runs of {kind} must run again before the draw: {missing[0]}")
    pool = read_pool(desk, kind, dead)
    good = [(path, record) for path, row, record in pool if usable(row, record)]
    good = [(path, record) for path, record in good if gives_moment(path, record)]
    enough = len(good) >= count
    chosen, first = choose_moments(desk, task, good, count) if enough else ([], None)
    for path, record in chosen:
        check_moment(path, desk.task(task), record["kept_step"], record)
    clear_states(desk, task, [(path.name, record["kept_step"]) for path, record in chosen])
    moments, keep = [], set()
    for path, record in chosen:
        step = record["kept_step"]
        state = write_state(path, desk.task(task), step, desk.states, record)
        moments.append({"state": state.name, "trial": path.name, "image": record["kept_image"]})
        keep.add(record["kept_image"])
    final: dict = {}
    if first is not None:
        state = write_final(first[0], desk.task(task), desk.finals, first[1])
        image = f"midgame/{run_name(first[0].name)}:final"
        reward = next(row["reward"] for path, row, _ in pool if path == first[0])
        final = {"state": state.name, "trial": first[0].name, "image": image, "reward": reward}
        keep.add(image)
    origin = write_origin(desk.task(task), desk.states).name if enough else ""
    names = [name for path, _, record in pool for name in possible_images(path, record)]
    drawn = {
        "task": task,
        "leaves": "" if enough else f"{len(good)} usable pool runs, {count} are necessary",
        "moments": moments,
        "origin": origin,
        "final": final,
        "remove": [name for name in names if name not in keep],
    }
    desk.write(f"draw-{task}", drawn)
    return drawn


def draws(desk: Desk) -> dict[str, dict]:
    return {task: desk.read(f"draw-{task}") for task in test_tasks(desk)}


def docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=DOCKER_TIMEOUT_SEC,
        check=False,
    )


def own_images(desk: Desk) -> list[str]:
    names, kept = [], set()
    for path in files(desk.work, "draw-"):
        drawn = json.loads(path.read_text(encoding="utf-8"))
        kept |= {moment["image"] for moment in drawn["moments"]}
        kept |= {drawn["final"]["image"]} if drawn["final"] else set()
        kind = f"pool-{drawn['task']}"
        pool = read_pool(desk, kind, frozenset(job.stem for job in desk.jobs(kind)))
        own = {name for trial, _, record in pool for name in possible_images(trial, record)}
        for name in drawn["remove"]:
            if not IMAGE.fullmatch(name) or name not in own:
                raise ValueError(f"{name} belongs to no pool run of {drawn['task']}")
            names.append(name)
    if kept & set(names):
        raise ValueError(f"an image in use is listed for removal: {sorted(kept & set(names))}")
    return names


def remove_images(desk: Desk, really: bool) -> int:
    failed = 0
    for name in own_images(desk):
        if not really:
            print(f"would remove {name}")
            continue
        try:
            seen = docker("image", "ls", "--quiet", name)
            present = seen.returncode != 0 or bool(seen.stdout.strip())
            done = docker("image", "rm", name) if present else seen
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"NOT removed {name}: {type(error).__name__}", file=sys.stderr)
            failed += 1
            continue
        failed += done.returncode != 0
        state = "is not there" if not present else "removed"
        text = f"NOT removed {name}: {done.stderr.strip()[:200]}" if done.returncode else ""
        print(text or f"{name} {state}", file=sys.stderr if text else sys.stdout)
    return failed


def base_image(desk: Desk, task: str) -> str:
    found = IMAGE_LINE.search((desk.task(task) / "task.toml").read_text(encoding="utf-8"))
    assert found, f"{task} names no image"
    return found[0].split('"')[1]


def final_gate(rows: list[dict], final: dict) -> tuple[str, str]:
    graded = [row for row in rows if final and row["state"] == final["state"] and row["graded"]]
    if not graded:
        return UNMEASURED, "no graded replay of the final state"
    same = all(row["reward"] == final["reward"] for row in graded)
    seen = [row["reward"] for row in graded]
    return (PASS if same else FAIL), f"recorded {final['reward']}, again {seen}"


def state_mb(text: str) -> int:
    if not text.isdecimal() or not STATE_MB_FROZEN <= int(text) <= STATE_MB_TOP:
        wanted = f"a whole number of MB from {STATE_MB_FROZEN} to {STATE_MB_TOP}"
        raise argparse.ArgumentTypeError(f"use {wanted}, not {text}")
    return int(text)


def saved_state_mb(desk: Desk) -> int | None:
    path = desk.home / "runner" / "state.json"
    if not path.exists():
        return None
    state = json.loads(path.read_text(encoding="utf-8"))
    limit = state.get("state_mb_max", STATE_MB_FROZEN) if isinstance(state, dict) else None
    if type(limit) is not int or not STATE_MB_FROZEN <= limit <= STATE_MB_TOP:
        raise ValueError(f"{path} has a wrong size limit: {limit}")
    return limit


def gates_mb(desk: Desk) -> int | None:
    return table_mb(desk.read("gates")) if (desk.work / "gates.json").exists() else None


def table_mb(table: dict[str, dict]) -> int | None:
    measured = [row["stored_state"] for row in table.values() if "stored_state" in row]
    texts = [text for state, text in measured if state in (PASS, FAIL)]
    limits = {
        int(found[1]) if (found := RAISED.search(text)) else STATE_MB_FROZEN for text in texts
    }
    if len(limits) > 1:
        raise ValueError(f"gates.json has more than 1 size limit: {sorted(limits)}")
    return limits.pop() if limits else None


def recorded_limit(desk: Desk, saved: int | None) -> int | None:
    made, played = gates_mb(desk), desk.job("a").exists()
    if played and saved is None and made is None:
        text = "batch a exists, but no runner state and no gates.json names its size limit"
        way = "driver gates --sizes FILE --state-mb-max N"
        note = "N is the limit of the gates that batch a used"
        raise ValueError(f"{text}: bring gates.json back, or run {way} ({note})")
    if played and None not in (saved, made) and saved != made:
        text = f"the runner remembers the limit {saved} MB, but gates.json was made with {made} MB"
        raise ValueError(f"batch a exists and {text}: bring the right file back")
    return made if saved is None else saved


def check_table(desk: Desk, limit: int) -> None:
    made = gates_mb(desk)
    if made not in (None, limit):
        text = f"gates.json was made with {made} MB, but the limit is {limit} MB"
        raise ValueError(f"{text}: measure the gates again before batch a (start without --fewer)")


def gates_limit(desk: Desk, given: int | None) -> int:
    saved, played = saved_state_mb(desk), desk.job("a").exists()
    if saved is None and (not played or (given is not None and gates_mb(desk) is None)):
        return given or STATE_MB_FROZEN
    limit = recorded_limit(desk, saved)
    assert limit is not None
    if given not in (None, limit):
        owner = "gates.json of batch a was made with" if saved is None else "the runner remembers"
        raise ValueError(f"--state-mb-max {given}: {owner} the limit {limit} MB, give no other")
    return limit


def size_gate(
    sizes: dict[str, int], base: str, images: list[str], limit_mb: int
) -> tuple[str, str]:
    assert STATE_MB_FROZEN <= limit_mb <= STATE_MB_TOP
    missing = [name for name in (base, *images) if name not in sizes]
    if missing:
        return UNMEASURED, f"no size for {', '.join(missing)}"
    extra = {name: sizes[name] - sizes[base] for name in images}
    largest = max(extra, key=lambda name: extra[name])
    good = extra[largest] <= limit_mb * MB
    raised = f" (limit {limit_mb} MB, frozen value {STATE_MB_FROZEN} MB)"
    text = f"largest {extra[largest] / MB:.0f} MB: {largest}"
    return (PASS if good else FAIL), text + (raised if limit_mb != STATE_MB_FROZEN else "")


def token_gate(desk: Desk, rows: list[dict], task: str) -> tuple[str, str]:
    keep = [row for row in rows if row["task"] == task and row["move"] == "keep"]
    failed = []
    for row in keep:
        text = (desk.states / row["state"] / "environment" / START_FILE).read_text(encoding="utf-8")
        wanted, seen = json.loads(text)["next_input_tokens"], row["first_input_tokens"]
        assert seen is not None or not row["graded"], "a graded KEEP run has its first count"
        told = row.get(CHECK_KEY, {}).get("outcome")
        if row["token_check_failed"] or told == "bad" or seen not in (None, wanted):
            failed.append(f"{row['trial']} of {row['job']}")
    if failed:
        return FAIL, f"wrong number of tokens in {', '.join(failed)}"
    asked = [row for row in keep if row["graded"]]
    return (PASS if asked else UNMEASURED), f"{len(asked)} graded KEEP runs, no wrong count"


def gates(desk: Desk, sizes: Path, dead: Dead, limit_mb: int) -> dict:
    measured = read_sizes(sizes)
    finals = [row for kind in desk.final_kinds() for row in rows_of(desk, kind, dead)]
    batches = started_jobs(desk)
    paths = [path for started in batches.values() for path in started]
    batch = [run.row for path in paths for run in desk.runs(path, dead)]
    table: dict[str, dict] = {}
    for task, drawn in draws(desk).items():
        if drawn["leaves"]:
            table[task] = {"leaves": drawn["leaves"]}
            continue
        images = [moment["image"] for moment in drawn["moments"]]
        found = {
            "final_state": final_gate(finals, drawn["final"]),
            "stored_state": size_gate(measured, base_image(desk, task), images, limit_mb),
            "tokens": token_gate(desk, batch, task),
        }
        failed = [name for name in GATES if found[name][0] == FAIL]
        if found["tokens"][0] == FAIL:
            text = f"{task} fails the token gate after batch {' and '.join(batches)}"
            print(f"{text}; no automatic replacement after batch a", file=sys.stderr)
        table[task] = {name: list(value) for name, value in found.items()}
        table[task]["leaves"] = f"gate failed: {', '.join(failed)}" if failed else ""
    check_record(desk, table)
    gates_seen = [row["stored_state"][0] for row in table.values() if "stored_state" in row]
    keep_sizes(desk, sizes, measured, UNMEASURED not in gates_seen)
    desk.write("gates", table, again=True)
    return table


def check_record(desk: Desk, table: dict[str, dict]) -> None:
    if not desk.job("a").exists():
        return
    if table_mb(table) is None:
        text = "no size is measured, so the new gates.json names no size limit for batch a"
        raise ValueError(f"{text}: give the sizes of its images with --sizes")
    states = {task: row["stored_state"] for task, row in table.items() if "stored_state" in row}
    unknown = [f"{task} ({why})" for task, (state, why) in states.items() if state == UNMEASURED]
    if unknown:
        text = f"no limit is written, these tasks have no size: {'; '.join(unknown)}"
        raise ValueError(f"{text}: give the sizes of all their images with --sizes")
    drawn = draws(desk)
    passed = [
        task
        for task, row in table.items()
        if "stored_state" in row
        and all(row[gate][0] == PASS for gate in ("final_state", "stored_state"))
    ]
    wanted = {str(path) for path in batch_states(desk, {task: drawn[task] for task in passed})}
    played = {
        task["path"] for task in json.loads(desk.job("a").read_text(encoding="utf-8"))["tasks"]
    }
    if wanted != played:
        text = f"with this limit {len(wanted)} states pass the gates, batch a has {len(played)}"
        why = "this is not the limit that batch a used, or these are not its sizes"
        raise ValueError(f"{text}, not the same: {why}")


def batch_states(desk: Desk, drawn: dict[str, dict]) -> list[Path]:
    moved = [desk.states / m["state"] for item in drawn.values() for m in item["moments"]]
    return moved + [desk.states / item["origin"] for item in drawn.values()]


def finals_left(desk: Desk) -> list[Path]:
    kinds = desk.final_kinds()
    jobs = [json.loads(desk.job(kind).read_text(encoding="utf-8")) for kind in kinds]
    played = {Path(task["path"]).name for job in jobs for task in job["tasks"]}
    states = [drawn["final"]["state"] for drawn in draws(desk).values() if drawn["final"]]
    return [desk.finals / name for name in states if name not in played]


def write_finals(desk: Desk) -> Path:
    kinds, finals = desk.final_kinds(), finals_left(desk)
    if not finals:
        raise ValueError("no task has a final state without a replay job")
    assert len(kinds) < FINAL_JOBS_MAX
    kind = f"final-{len(kinds) + 1}" if kinds else "final"
    return new_job(desk, kind, finals, [{"name": "nop"}], 1)


def spare_tasks(chosen: dict) -> list[str]:
    gone = {*chosen["tasks"], *chosen["without"]}
    return [task for task in chosen["in_band"] if task not in gone]


def check_design(desk: Desk, table: dict, fewer: bool) -> None:
    chosen = desk.read("tasks")
    if not set(chosen["tasks"]) <= set(table):
        raise ValueError("gates.json does not have each test task, make it again")
    leaving = [task for task in chosen["tasks"] if table[task]["leaves"]]
    stay, size = len(chosen["tasks"]) - len(leaving), chosen["design_tasks"]
    if stay == size:
        return
    text = f"{stay} of {size} test tasks stay, {', '.join(leaving) or 'no task'} leaves"
    spare = spare_tasks(chosen)
    if spare:
        raise ValueError(f"{text}: replace with tasks --without, {len(spare)} in band are left")
    if not fewer:
        raise ValueError(f"{text} and no task in band is left: --fewer goes on")
    print(f"FEWER TASKS: {text}")


def write_batch(desk: Desk, batch: str, fewer: bool = False) -> Path:
    assert batch in ("a", "b")
    agents, runs = desk.agents("keep", "fresh"), (desk.design or {}).get("runs", RUNS)
    if batch == "b":
        first = json.loads(desk.job("a").read_text(encoding="utf-8"))
        assert first["agents"] == agents and first["n_samples"] == runs
        return new_job(desk, "b", [Path(task["path"]) for task in first["tasks"]], agents, runs)
    table, staying = desk.read("gates"), {}
    saved = saved_state_mb(desk)
    if saved is not None:
        check_table(desk, saved)
    check_design(desk, table, fewer)
    for task, drawn in draws(desk).items():
        if table[task]["leaves"]:
            print(f"{task} leaves the test: {table[task]['leaves']}")
            continue
        for gate in ("final_state", "stored_state"):
            if table[task][gate][0] != PASS:
                raise ValueError(f"{task}: gate {gate} is {table[task][gate][0]}")
        staying[task] = drawn
    if not staying:
        raise ValueError("no task is left")
    return new_job(desk, "a", batch_states(desk, staying), agents, runs)


def export(desk: Desk, kind: str, dead: Dead, names: tuple[str, ...]) -> Path:
    pools = [path.stem.removeprefix("st-") for path in files(desk.home, "st-pool-")]
    pools = [name for name in pools if AGAIN not in name]
    kinds = {"pool": pools, "final": desk.final_kinds()}.get(kind, [kind])
    if not kinds:
        raise ValueError(f"there is no {kind} job")
    rows = [row for part in kinds for row in rows_of(desk, part, dead)]
    paths = [path for part in kinds for path in desk.jobs(part)]
    shown = sum(run.disk_words for path in paths for run in desk.runs(path, dead))
    if shown:
        print(words_line(kind, shown), file=sys.stderr)
    refuse_free_text(rows)
    settings = desk.settings
    rows = [row | {RECORD_KEY: settings} for row in rows] if settings else rows
    text = "".join(json.dumps(row) + "\n" for row in rows)
    refuse_private(text, (Path.home().name, *names))
    for part in kinds:
        missing = missing_retries(desk, part, dead)
        if missing:
            raise ValueError(f"lost runs did not run again: use again {part} ({missing[0]})")
    path = desk.work / f"export-{kind}.jsonl"
    done = path.with_name(f"{path.name}.done")
    done.unlink(missing_ok=True)
    write_whole(path, text)
    write_whole(done, f"{len(rows)}\n")
    return path


def show(value: object) -> int:
    print(json.dumps(value, indent=1) if isinstance(value, dict) else value)
    return 0


def act(desk: Desk, args: argparse.Namespace) -> int:
    def tasks() -> int:
        chosen = choose_tasks(desk, args.ledger, tuple(args.without))
        desk.write("tasks", chosen, again=bool(args.without))
        return show(chosen)

    def pool() -> int:
        kind = pool_kind(desk, args.task)
        return show(new_job(desk, kind, [desk.task(args.task)], [pool_agent(desk)], RUNS))

    actions: dict[str, Callable[[], int]] = {
        "tasks": tasks,
        "pool": pool,
        "again": lambda: show(
            [str(path) for path in write_again(desk, args.kind, frozenset(args.ended))]
        ),
        "draw": lambda: show(draw(desk, args.task, frozenset(args.ended))),
        "final": lambda: show(write_finals(desk)),
        "gates": lambda: show(
            gates(desk, args.sizes, frozenset(args.ended), gates_limit(desk, args.state_mb_max))
        ),
        "batch": lambda: show(write_batch(desk, args.batch, args.fewer)),
        "export": lambda: show(export(desk, args.kind, frozenset(args.ended), tuple(args.forbid))),
        "remove": lambda: int(remove_images(desk, args.really) > 0),
    }
    if "ended" in args:
        check_dead(desk, frozenset(args.ended))
    return actions[args.command]()


def add_state_mb(command: argparse.ArgumentParser) -> None:
    text = f"size limit of a stored state, {STATE_MB_FROZEN} (the frozen value) to {STATE_MB_TOP};"
    text += " without it: the limit that the runner remembers, else the frozen value"
    command.add_argument("--state-mb-max", type=state_mb, metavar="N", help=text)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python -m midgame.driver")
    top.add_argument("--home", type=Path, default=Path("/root/midgame"))
    top.add_argument("--experiment", type=Path, required=True, help="folder with frozen.json")
    commands = top.add_subparsers(dest="command", required=True)
    tasks = commands.add_parser("tasks", help="choose the test tasks from the screen ledger")
    tasks.add_argument("--ledger", type=Path, required=True)
    tasks.add_argument("--without", nargs="+", default=[], help="tasks that left the test")
    commands.add_parser("pool", help="write the pool job of 1 task").add_argument("task")
    again = commands.add_parser("again", help="write the jobs that run the lost runs again once")
    again.add_argument("kind", help="pool-TASK, final, final-2, a or b")
    one = commands.add_parser("draw", help="draw the moments of 1 task and write its states")
    one.add_argument("task")
    commands.add_parser("final", help="write the job that grades the final states again")
    gate = commands.add_parser("gates", help="write gates.json")
    gate.add_argument("--sizes", type=Path, required=True, help="docker image inspect output")
    add_state_mb(gate)
    batch = commands.add_parser("batch", help="write the job of batch a or b")
    batch.add_argument("batch", choices=("a", "b"))
    batch.add_argument("--fewer", action="store_true", help="go on when no task in band is left")
    rows = commands.add_parser("export", help="write 1 line for each run, without chat text")
    rows.add_argument("kind", choices=("pool", "final", "a", "b"))
    rows.add_argument("--forbid", nargs="+", default=[], help="more names that must not occur")
    for command in (again, one, gate, rows):
        text = "names of dead jobs (st-...): count the trials that they finished"
        command.add_argument("--ended", nargs="+", default=[], metavar="JOB", help=text)
    remove = commands.add_parser("remove", help="print the images that are not used")
    remove.add_argument("--really", action="store_true", help="remove them")
    return top


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    try:
        return act(Desk(args.home.resolve(), args.experiment.resolve()), args)
    except (OSError, ValueError, KeyError) as error:
        print(f"driver: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

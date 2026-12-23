import argparse
import json
import random
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from midgame import freeze
from midgame.export import (
    AS_IT_IS,
    job_ended,
    job_rows,
    read_text,
    refuse_free_text,
    refuse_private,
)
from midgame.play import RECORD_FILE, START_FILE
from midgame.points import (
    IMAGE_LINE,
    move_agents,
    read_moment,
    write_final,
    write_job,
    write_origin,
    write_state,
    write_whole,
)
from midgame.runs import IN_BAND_ENOUGH, IN_BAND_GO, in_band, next_job, parse, read_screen

SEED = "midgame-supervisor-test-1"
MODEL = "claude-haiku-5-5"
STEPS_MAX = 24
RUNS = 8
AT_ONCE = 3
MOMENTS = {IN_BAND_GO: 4, IN_BAND_ENOUGH: 3}
STATE_BYTES_MAX = 300_000_000
DOCKER_TIMEOUT_SEC = 180
IMAGE = re.compile(r"midgame/([a-z0-9._-]+):(step-[0-9]+|final)")
PASS, FAIL, UNMEASURED = "pass", "fail", "unmeasured"
AGAIN = "-again-"
FINAL_JOBS_MAX = 30
RECORD_KEYS = {"steps", "calls", "kept_step", "kept_image", "final_image", "image_problems"}
Dead = frozenset[str]
GATES = ("final_state", "stored_state", "tokens")


@dataclass(frozen=True)
class Desk:
    home: Path
    experiment: Path

    @property
    def work(self) -> Path:
        return self.home / "supervisor-test"

    @property
    def states(self) -> Path:
        return self.home / "states-st"

    @property
    def finals(self) -> Path:
        return self.home / "states-st-final"

    def task(self, name: str) -> Path:
        return self.home / "tasks" / name

    def job(self, kind: str) -> Path:
        return self.home / f"st-{kind}.json"

    def jobs(self, kind: str) -> list[Path]:
        first = self.job(kind)
        if not first.exists():
            raise ValueError(f"the job file {first.name} does not exist")
        return [first, *sorted(self.home.glob(f"st-{kind}{AGAIN}*.json"))]

    def final_kinds(self) -> list[str]:
        kinds = ["final", *(f"final-{number}" for number in range(2, FINAL_JOBS_MAX + 1))]
        return [kind for kind in kinds if self.job(kind).exists()]

    def read(self, name: str) -> dict:
        path = self.work / f"{name}.json"
        if not path.exists():
            raise ValueError(f"{path.name} does not exist, make it first")
        return json.loads(path.read_text(encoding="utf-8"))

    def write(self, name: str, value: dict, *, again: bool = False) -> Path:
        path = self.work / f"{name}.json"
        if path.exists() and not again:
            raise ValueError(f"{path.name} exists already")
        write_whole(path, json.dumps(value, indent=1) + "\n")
        return path


def new_job(desk: Desk, kind: str, states: list[Path], agents: list[dict], runs: int) -> Path:
    problems = freeze.check(desk.experiment)
    if problems:
        raise ValueError(f"the freeze check fails: {'; '.join(problems)}")
    name = f"st-{kind}"
    if (desk.home / f"{name}.json").exists() or (desk.home / "jobs" / name).exists():
        raise ValueError(f"the job {name} exists already")
    return write_job(desk.home, name, states, agents, runs=runs, at_once=AT_ONCE)


def pool_agent() -> dict:
    agent = move_agents(MODEL, STEPS_MAX, ("fresh",))[0]
    return {
        **agent,
        "kwargs": {"steps_max": STEPS_MAX, "record_one": SEED, "record_final": True},
    }


def choose_tasks(desk: Desk, ledger: Path, without: tuple[str, ...]) -> dict:
    listed = (desk.experiment / "allowlist.json").read_text(encoding="utf-8")
    order, rows = read_screen(listed, ledger.read_text(encoding="utf-8"))
    if next_job(order, rows) is not None:
        raise ValueError("the screen is not finished")
    if not set(without) <= set(order):
        raise ValueError("a task that leaves is not in the allowlist")
    band = in_band(order, rows)
    size = IN_BAND_ENOUGH if len(band) >= IN_BAND_ENOUGH else IN_BAND_GO
    left = [task for task in band if task not in without]
    tasks = left[:size] if len(band) >= IN_BAND_GO else []
    return {
        "in_band": band,
        "without": list(without),
        "design_tasks": size,
        "moments_per_task": MOMENTS[size],
        "tasks": tasks,
    }


def test_tasks(desk: Desk) -> list[str]:
    return desk.read("tasks")["tasks"]


def pool_kind(desk: Desk, task: str) -> str:
    if task not in test_tasks(desk):
        raise ValueError(f"{task} is not a test task")
    return f"pool-{task}"


def ended_rows(path: Path, dead: Dead) -> list[dict]:
    if not job_ended(path) and path.stem not in dead:
        raise ValueError(f"not finished: {path.stem} (--ended {path.stem} when it is dead)")
    return job_rows(path)


def check_dead(desk: Desk, dead: Dead) -> None:
    for name in sorted(dead):
        if not (desk.home / f"{name}.json").exists():
            raise ValueError(f"--ended {name}: there is no such job file")
        if not (desk.home / "jobs" / name).is_dir():
            raise ValueError(f"--ended {name}: this job never started, start it")


def rows_of(desk: Desk, kind: str, dead: Dead) -> list[dict]:
    return [row for path in desk.jobs(kind) for row in ended_rows(path, dead)]


def retry_groups(desk: Desk, kind: str, dead: Dead) -> dict[Path, tuple[list[Path], dict, int]]:
    path = desk.job(kind)
    first = json.loads(path.read_text(encoding="utf-8"))
    places = {Path(task["path"]).name: Path(task["path"]) for task in first["tasks"]}
    lost: dict[tuple[str, str], int] = defaultdict(int)
    for row in ended_rows(path, dead):
        lost[row["state"], row["move"]] += not row["graded"]
    groups: dict[tuple[str, int], list[Path]] = defaultdict(list)
    for (state, move), count in sorted(lost.items()):
        if count:
            groups["fresh" if move in ("clear", "restart") else move, count].append(places[state])
    special = {"pool": pool_agent(), AS_IT_IS: {"name": "nop"}}
    jobs = {}
    for (move, count), states in sorted(groups.items()):
        agent = special.get(move) or move_agents(MODEL, STEPS_MAX, (move,))[0]
        name = f"{kind}{AGAIN}{move.replace(' ', '-')}-n{count}"
        jobs[desk.job(name)] = states, agent, count
    strange = set(desk.jobs(kind)[1:]) - set(jobs)
    if strange:
        raise ValueError(f"{kind} has a retry job that fits no lost run: {sorted(strange)[0].name}")
    return jobs


def missing_retries(desk: Desk, kind: str, dead: Dead) -> list[str]:
    return [path.stem for path in retry_groups(desk, kind, dead) if not path.exists()]


def write_again(desk: Desk, kind: str, dead: Dead) -> list[Path]:
    if AGAIN in kind:
        raise ValueError(f"{kind} is a retry, a lost run runs again only once")
    desk.jobs(kind)
    groups = retry_groups(desk, kind, dead)
    fresh = [path for path in groups if not path.exists()]
    if groups and not fresh:
        raise ValueError(f"the lost runs of {kind} ran again once already")
    for path in fresh:
        states, agent, count = groups[path]
        new_job(desk, path.stem.removeprefix("st-"), states, [agent], count)
    return fresh


def run_name(trial: str) -> str:
    return trial.lower().replace("__", "-")


def read_pool(desk: Desk, kind: str, dead: Dead) -> list[tuple[Path, dict, dict]]:
    jobs, trials = desk.home / "jobs", []
    for row in rows_of(desk, kind, dead):
        if row["trial"] is None:
            continue
        path = jobs / row["job"] / row["trial"]
        record = parse(read_text(path / "agent" / RECORD_FILE))
        if isinstance(record, dict) and set(record) >= RECORD_KEYS:
            trials.append((path, row, record))
            continue
        state = "graded" if row["graded"] else f"unmeasured: {row['unmeasured_reason']}"
        text = f"{path.name} ({state}) has no readable record: no moment, its images stay"
        print(text, file=sys.stderr)
    return sorted(trials, key=lambda item: item[0].name)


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


def clear_states(desk: Desk, task: str, chosen: list[tuple[str, int]]) -> None:
    form = re.compile(rf"{re.escape(task)}-(?:[a-z0-9]+-s[0-9]+|[a-z0-9]+-final)")
    wanted = {f"{task}-{trial.rsplit('__', 1)[-1].lower()}-s{step}" for trial, step in chosen}
    wanted |= {f"{task}-origin-s0"} if chosen else set()
    for folder in (desk.states, desk.finals):
        entries = sorted(folder.iterdir()) if folder.is_dir() else []
        found = [entry for entry in entries if form.fullmatch(entry.name)]
        strange = [entry.name for entry in found if entry.name not in wanted]
        if strange and folder == desk.states:
            raise ValueError(f"an earlier draw of {task} chose another moment: {strange[0]}")
        for entry in found:
            print(f"{entry.name}: left by an interrupted draw, made again", file=sys.stderr)
            shutil.rmtree(entry)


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
    enough = len(good) >= count
    chosen = random.Random(f"{SEED}/{task}").sample(good, count) if enough else []
    finals = [path for path, row, record in pool if usable(row, record) and record["final_image"]]
    first = finals[0] if finals and enough else None
    for path, record in chosen:
        read_moment(path, desk.task(task), record["kept_step"])
    clear_states(desk, task, [(path.name, record["kept_step"]) for path, record in chosen])
    moments, keep = [], set()
    for path, record in chosen:
        state = write_state(path, desk.task(task), record["kept_step"], desk.states)
        moments.append({"state": state.name, "trial": path.name, "image": record["kept_image"]})
        keep.add(record["kept_image"])
    final: dict = {}
    if first is not None:
        state = write_final(first, desk.task(task), desk.finals)
        image = f"midgame/{run_name(first.name)}:final"
        reward = next(row["reward"] for path, row, _ in pool if path == first)
        final = {"state": state.name, "trial": first.name, "image": image, "reward": reward}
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
    for path in sorted(desk.work.glob("draw-*.json")):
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


def size_gate(sizes: dict[str, int], base: str, images: list[str]) -> tuple[str, str]:
    missing = [name for name in (base, *images) if name not in sizes]
    if missing:
        return UNMEASURED, f"no size for {', '.join(missing)}"
    extra = {name: sizes[name] - sizes[base] for name in images}
    largest = max(extra, key=lambda name: extra[name])
    good = extra[largest] <= STATE_BYTES_MAX
    return (PASS if good else FAIL), f"largest {extra[largest] / 1e6:.0f} MB: {largest}"


def token_gate(desk: Desk, rows: list[dict], task: str) -> tuple[str, str]:
    keep = [row for row in rows if row["task"] == task and row["move"] == "keep"]
    failed = []
    for row in keep:
        text = (desk.states / row["state"] / "environment" / START_FILE).read_text(encoding="utf-8")
        wanted, seen = json.loads(text)["next_input_tokens"], row["first_input_tokens"]
        if row["token_check_failed"] or seen not in (None, wanted):
            failed.append(f"{row['trial']} of {row['job']}")
    if failed:
        return FAIL, f"wrong number of tokens in {', '.join(failed)}"
    asked = [row for row in keep if row["graded"]]
    return (PASS if asked else UNMEASURED), f"{len(asked)} graded KEEP runs, no wrong count"


def read_sizes(path: Path) -> dict[str, int]:
    sizes = {}
    for image in json.loads(path.read_text(encoding="utf-8")):
        for name in image.get("RepoTags") or []:
            sizes[name] = int(image["Size"])
    return sizes


def gates(desk: Desk, sizes: Path, dead: Dead) -> dict:
    measured = read_sizes(sizes)
    finals = [row for kind in desk.final_kinds() for row in rows_of(desk, kind, dead)]
    batches = [kind for kind in ("a", "b") if desk.job(kind).exists()]
    batch = [row for kind in batches for row in rows_of(desk, kind, dead)]
    table: dict[str, dict] = {}
    for task, drawn in draws(desk).items():
        if drawn["leaves"]:
            table[task] = {"leaves": drawn["leaves"]}
            continue
        images = [moment["image"] for moment in drawn["moments"]]
        found = {
            "final_state": final_gate(finals, drawn["final"]),
            "stored_state": size_gate(measured, base_image(desk, task), images),
            "tokens": token_gate(desk, batch, task),
        }
        failed = [name for name in GATES if found[name][0] == FAIL]
        if found["tokens"][0] == FAIL:
            text = f"{task} fails the token gate after batch {' and '.join(batches)}"
            print(f"{text}; no automatic replacement after batch a", file=sys.stderr)
        table[task] = {name: list(value) for name, value in found.items()}
        table[task]["leaves"] = f"gate failed: {', '.join(failed)}" if failed else ""
    desk.write("gates", table, again=True)
    return table


def write_finals(desk: Desk) -> Path:
    kinds = desk.final_kinds()
    jobs = [json.loads(desk.job(kind).read_text(encoding="utf-8")) for kind in kinds]
    played = {Path(task["path"]).name for job in jobs for task in job["tasks"]}
    states = [drawn["final"]["state"] for drawn in draws(desk).values() if drawn["final"]]
    finals = [desk.finals / name for name in states if name not in played]
    if not finals:
        raise ValueError("no task has a final state without a replay job")
    assert len(kinds) < FINAL_JOBS_MAX
    kind = f"final-{len(kinds) + 1}" if kinds else "final"
    return new_job(desk, kind, finals, [{"name": "nop"}], 1)


def check_design(desk: Desk, table: dict, fewer: bool) -> None:
    chosen = desk.read("tasks")
    if not set(chosen["tasks"]) <= set(table):
        raise ValueError("gates.json does not have each test task, make it again")
    leaving = [task for task in chosen["tasks"] if table[task]["leaves"]]
    stay, size = len(chosen["tasks"]) - len(leaving), chosen["design_tasks"]
    if stay == size:
        return
    text = f"{stay} of {size} test tasks stay, {', '.join(leaving) or 'no task'} leaves"
    spare = set(chosen["in_band"]) - set(chosen["tasks"]) - set(chosen["without"])
    if spare:
        raise ValueError(f"{text}: replace with tasks --without, {len(spare)} in band are left")
    if not fewer:
        raise ValueError(f"{text} and no task in band is left: --fewer goes on")
    print(f"FEWER TASKS: {text}")


def write_batch(desk: Desk, batch: str, fewer: bool = False) -> Path:
    assert batch in ("a", "b")
    agents = move_agents(MODEL, STEPS_MAX, ("keep", "fresh"))
    if batch == "b":
        first = json.loads(desk.job("a").read_text(encoding="utf-8"))
        assert first["agents"] == agents and first["n_samples"] == RUNS
        return new_job(desk, "b", [Path(task["path"]) for task in first["tasks"]], agents, RUNS)
    table, moved, starts = desk.read("gates"), [], []
    check_design(desk, table, fewer)
    for task, drawn in draws(desk).items():
        if table[task]["leaves"]:
            print(f"{task} leaves the test: {table[task]['leaves']}")
            continue
        for gate in ("final_state", "stored_state"):
            if table[task][gate][0] != PASS:
                raise ValueError(f"{task}: gate {gate} is {table[task][gate][0]}")
        moved += [desk.states / moment["state"] for moment in drawn["moments"]]
        starts.append(desk.states / drawn["origin"])
    if not moved:
        raise ValueError("no task is left")
    return new_job(desk, "a", moved + starts, agents, RUNS)


def export(desk: Desk, kind: str, dead: Dead, names: tuple[str, ...]) -> Path:
    pools = [path.stem.removeprefix("st-") for path in sorted(desk.home.glob("st-pool-*.json"))]
    pools = [name for name in pools if AGAIN not in name]
    kinds = {"pool": pools, "final": desk.final_kinds()}.get(kind, [kind])
    rows = []
    for part in kinds:
        for path in desk.jobs(part):
            if AGAIN in path.stem and not (desk.home / "jobs" / path.stem).exists():
                print(f"{path.stem} did not start yet: its runs are not here", file=sys.stderr)
                continue
            rows += ended_rows(path, dead)
    refuse_free_text(rows)
    text = "".join(json.dumps(row) + "\n" for row in rows)
    refuse_private(text, (Path.home().name, *names))
    for part in kinds:
        missing = missing_retries(desk, part, dead)
        if missing:
            raise ValueError(f"lost runs did not run again: use again {part} ({missing[0]})")
    path = desk.work / f"export-{kind}.jsonl"
    write_whole(path, text)
    write_whole(path.with_name(f"{path.name}.done"), f"{len(rows)}\n")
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
        return show(new_job(desk, kind, [desk.task(args.task)], [pool_agent()], RUNS))

    actions: dict[str, Callable[[], int]] = {
        "tasks": tasks,
        "pool": pool,
        "again": lambda: show(
            [str(path) for path in write_again(desk, args.kind, frozenset(args.ended))]
        ),
        "draw": lambda: show(draw(desk, args.task, frozenset(args.ended))),
        "final": lambda: show(write_finals(desk)),
        "gates": lambda: show(gates(desk, args.sizes, frozenset(args.ended))),
        "batch": lambda: show(write_batch(desk, args.batch, args.fewer)),
        "export": lambda: show(export(desk, args.kind, frozenset(args.ended), tuple(args.forbid))),
        "remove": lambda: int(remove_images(desk, args.really) > 0),
    }
    if "ended" in args:
        check_dead(desk, frozenset(args.ended))
    return actions[args.command]()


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

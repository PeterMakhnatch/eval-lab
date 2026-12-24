import json
import random
import shutil
import tempfile
import tomllib
from collections import defaultdict
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from harbor.models.agent.context import AgentContext

from midgame import points
from midgame._sim_fakes import (
    FAULTS,
    MODEL,
    SNAPSHOT_FAULTS,
    Container,
    FakeEnvironment,
    Result,
    Trial,
    VirtualLoop,
    fake_services,
    patched,
)
from midgame.harbor_agent import MidgameAgent
from midgame.play import RECORD_FILE, REMINDER, START_FILE
from midgame.table import row_of
from midgame.verdict import build_points

TASKS = ("alpha-task", "beta-task")
STEPS_MAX = 6
POOL_RUNS = 5
MOVE_RUNS = 3
RESTART_RUNS = 4
FAULT_RATE = 0.4


class Lab:
    def __init__(self, result: Result, root: Path) -> None:
        self.result = result
        self.root = root
        self.home = root / "home"
        self.rng = random.Random(f"midgame-lab/{result.seed}")
        self.images: dict[str, list[str]] = {}
        self.odds: dict[tuple[str, str], float] = {}
        self.grades: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
        self.trials = 0
        self.keeps_one = self.rng.random() < 0.5
        for name in TASKS:
            folder = root / "tasks" / name
            (folder / "environment").mkdir(parents=True)
            (folder / "task.toml").write_text(
                f'[task]\nname = "sim/{name}"\n[environment]\ndocker_image = "base/{name}:1"\n'
            )
            self.images[f"base/{name}:1"] = []
            self.odds[name, "restart"] = self.rng.uniform(0.2, 0.8)

    def new_trial(self, state: Path, move: str, record: bool, loop: VirtualLoop) -> Trial:
        self.trials += 1
        rng = random.Random(self.rng.getrandbits(64))
        name = f"{state.name[:26]}__{rng.getrandbits(28):07x}"
        config = tomllib.loads((state / "task.toml").read_text())
        log = list(self.images[config["environment"]["docker_image"]])
        kinds = sorted(set(FAULTS) - set(SNAPSHOT_FAULTS)) + 4 * sorted(SNAPSHOT_FAULTS) * record
        fault = rng.choice(kinds) if rng.random() < FAULT_RATE else ""
        first = 0 if fault in SNAPSHOT_FAULTS else 1
        if move == "keep" and rng.random() < 0.1:
            fault = "wrong_tokens"
        container = Container(f"{rng.getrandbits(48):012x}", log)
        odds = (
            self.odds[state.name, move] if move != "restart" else self.odds[task_name(state), move]
        )
        trial = Trial(name, rng, self.result, loop, self.images, container, STEPS_MAX, odds)
        trial.keeps_one = record and self.keeps_one
        trial.fault, trial.fault_at = fault, 1 if fault == "wrong_tokens" else rng.randint(first, 3)
        return trial


def task_name(state: Path) -> str:
    match = points.STATE_NAME.fullmatch(state.name)
    return match[1] if match else state.name


async def drive(agent: MidgameAgent, trial: Trial, state: Path, context: AgentContext) -> None:
    environment: Any = FakeEnvironment(trial, state / "environment")
    await agent.setup(environment)
    await agent.run("Do the work.", environment, context)


def run_trial(lab: Lab, job: Path, state: Path, config: dict, move: str) -> dict:
    loop = VirtualLoop()
    recorded = bool({"record", "record_one"} & set(config["kwargs"]))
    trial = lab.new_trial(state, move, recorded, loop)
    folder, context, error = job / trial.name, AgentContext(), None
    (folder / "agent").mkdir(parents=True)
    with fake_services(trial, lab.home):
        agent = MidgameAgent(folder / "agent", model_name=config["model_name"], **config["kwargs"])
        try:
            loop.run_until_complete(drive(agent, trial, state, context))
        except Exception as caught:
            error = {"exception_type": type(caught).__name__, "exception_message": str(caught)}
        finally:
            loop.close()
    passed = trial.container.grade == "pass"
    result = {
        "config": {"task": {"path": str(state)}, "agent": {"name": None, **config}},
        "exception_info": error,
        "verifier_result": {"rewards": {"reward": float(passed)}},
        "agent_result": context.model_dump(mode="json"),
    }
    (folder / "result.json").write_text(json.dumps(result))
    run = row_of(folder)
    known = "clear" if run["move"] == "pool" else run["move"]
    reward = run["reward"] if run["graded"] else None
    check_trial(lab, trial, folder, error, run, state)
    lab.result.events.append([trial.name, known, reward, error, loop.time()])
    measured = reward is not None
    lab.grades[task_name(state) if move == "restart" else state.name, move][1] += not trial.injected
    lab.grades[task_name(state) if move == "restart" else state.name, move][0] += (
        passed and not trial.injected
    )
    return {
        "trial": trial.name,
        "task": state.name,
        "point": state.name,
        "move": known,
        "measured": measured,
        "passed": reward == 1 if measured else None,
    }


def check_trial(
    lab: Lab, trial: Trial, folder: Path, error: dict | None, run: dict, state: Path
) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        lab.result.require(f"{trial.name}.end", invariant, good, detail)

    trial.check_step("end")
    text = (error or {}).get("exception_message", "")
    if trial.injected:
        require("a_fault_is_not_measured", not run["graded"], trial.injected)
        require("a_fault_has_its_problem_text", FAULTS[trial.injected] in text, text)
    else:
        require("a_run_without_a_fault_is_measured", run["graded"], error)
        require("the_grade_is_kept", run["reward"] == float(trial.container.grade == "pass"))
        require("calls_are_reported", run["replies"] == trial.replies, run["replies"])
    if trial.injected == "silent":
        waited = trial.loop.time() - trial.injected_at
        require("a_silent_service_ends_in_time", 200 <= waited <= 320, waited)
    require("no_process_is_left", all(p.returncode is not None for p in trial.processes))
    path = folder / "agent" / RECORD_FILE
    if not path.exists():
        require("a_started_run_has_a_record", trial.asked == 0)
        return
    record = json.loads(path.read_text())
    require("a_saved_call_for_each_reply", len(record["calls"]) == trial.replies)
    ran = [step for step in record["steps"] if step["code"] is not None]
    require("saved_commands_within_steps_max", len(ran) <= trial.executed <= trial.steps_max)
    silent = [step for step in record["steps"] if step["code"] is None]
    require("no_command_runs_nothing", all(s["observation"] == REMINDER for s in silent))
    if not trial.injected:
        require("each_malformed_reply_is_a_step", len(silent) == trial.malformed, len(silent))
        require(
            "the_cap_is_reported",
            (record["outcome"] == "cap") == (len(ran) + len(silent) == STEPS_MAX),
        )
    start = state / "environment" / START_FILE
    if run["move"] == "keep" and run["graded"]:
        expected = json.loads(start.read_text())["next_input_tokens"]
        check, first = record["token_check"], record["calls"][0]
        seen = first["input_tokens"]
        if check["mode"] == "first_request":
            seen = first["signs"]["first_input_tokens"]
        require("restored_tokens_are_exact", seen == expected and check["outcome"] == "good")


def run_job(lab: Lab, path: Path, moves: tuple[str, ...]) -> list[dict]:
    job, rows = json.loads(path.read_text()), []
    assert len(moves) == len(job["agents"])
    for task in job["tasks"]:
        for agent, move in zip(job["agents"], moves, strict=True):
            for _ in range(job["n_samples"]):
                folder = Path(job["jobs_dir"]) / job["job_name"]
                rows.append(run_trial(lab, folder, Path(task["path"]), agent, move))
                lab.result.require(
                    rows[-1]["trial"], "the_move_is_read_back", rows[-1]["move"] == move
                )
    return rows


def make_pool(lab: Lab) -> list[dict]:
    states = [lab.root / "tasks" / name for name in TASKS]
    agent = {**points.move_agents(MODEL, STEPS_MAX, ("fresh",))[0]}
    mode = {"record_one": f"pool/{lab.result.seed}"} if lab.keeps_one else {"record": True}
    agent["kwargs"] = {**agent["kwargs"], **mode}
    path = points.write_job(lab.root, "pool", states, [agent], runs=POOL_RUNS, at_once=1)
    job, rows = json.loads(path.read_text()), []
    for task in job["tasks"]:
        for _ in range(job["n_samples"]):
            folder = Path(job["jobs_dir"]) / "pool"
            rows.append(run_trial(lab, folder, Path(task["path"]), job["agents"][0], "restart"))
    return rows


def check_kept_only(lab: Lab, trial: Path, task: Path) -> int:
    record, out = json.loads((trial / "agent" / RECORD_FILE).read_text()), lab.root / "never"
    kept = record["kept_step"]
    for step in range(len(record["steps"]) + 1):
        if step != kept:
            write = partial(points.write_state, trial, task, step, out)
            good = refused(write, ValueError, f"kept only step {kept}") and not out.exists()
            lab.result.require(trial.name, "only_the_kept_step_is_a_state", good, step)
    return kept


def freeze(lab: Lab, pool: list[dict]) -> tuple[list[dict], list[Path], list[Path]]:
    frozen, moved, starts, out = [], [], [], lab.root / "states"
    for name in TASKS:
        task, usable = lab.root / "tasks" / name, []
        for row in pool:
            trial = lab.root / "jobs" / "pool" / row["trial"]
            if row["measured"] and row["task"] == name:
                calls = json.loads((trial / "agent" / RECORD_FILE).read_text())["calls"]
                usable += [(trial, len(calls))] if len(calls) >= 2 else []
        for trial, calls in lab.rng.sample(usable, min(2, len(usable))):
            step = lab.rng.randint(1, calls - 1)
            if lab.keeps_one:
                step = check_kept_only(lab, trial, task)
            state = points.write_state(trial, task, step, out)
            commands = [
                s["command"]
                for s in json.loads((trial / "agent" / RECORD_FILE).read_text())["steps"][:step]
            ]
            image = tomllib.loads((state / "task.toml").read_text())["environment"]["docker_image"]
            files = [line for line in lab.images[image] if line]
            good = files == [line for line in commands if line]
            lab.result.require(state.name, "restored_files_are_those_of_the_step", good, files)
            for move in ("keep", "clear"):
                lab.odds[state.name, move] = lab.rng.random()
            frozen.append({"point": state.name, "trial": trial.name})
            moved.append(state)
            if not any(task_name(start) == name for start in starts):
                start = out / f"{state.name.rsplit('-', 1)[0]}-s0"
                if lab.keeps_one:
                    shutil.copytree(task, start)
                starts.append(start if lab.keeps_one else points.write_state(trial, task, 0, out))
    return frozen, moved, starts


def move_batch(lab: Lab, tag: str, moved: list[Path], starts: list[Path]) -> list[dict]:
    agents = points.move_agents(MODEL, STEPS_MAX, ("keep", "fresh"))
    path = points.write_job(lab.root, f"moves-{tag}", moved, agents, runs=MOVE_RUNS, at_once=1)
    rows = run_job(lab, path, ("keep", "clear"))
    if tag == "b":
        path = points.write_job(
            lab.root, "restart", starts, agents[1:], runs=RESTART_RUNS, at_once=1
        )
        rows += run_job(lab, path, ("restart",))
    return rows


def compare_counts(lab: Lab, frozen: list[dict], pool: list[dict], batches: list[Any]) -> None:
    (rows_a, truth_a), (rows_b, truth_b), pool_truth = *batches, defaultdict(lambda: [0, 0])
    for row in pool:
        pool_truth[row["task"]][0] += bool(row["passed"])
        pool_truth[row["task"]][1] += row["measured"]
    wanted, base = {}, {row["trial"]: row for row in pool}
    for entry in frozen:
        name, task = entry["point"], entry["point"].rsplit("-", 2)[0]
        passed, measured = pool_truth[task]
        others = (passed - bool(base[entry["trial"]]["passed"]), measured - 1)
        a = {move: tuple(truth_a[name, move]) for move in ("keep", "clear")} | {"restart": others}
        b = {move: tuple(truth_b[name, move]) for move in ("keep", "clear")}
        wanted[name] = (a, b | {"restart": tuple(truth_b[task, "restart"])})
    empty = any(cell[1] == 0 for pair in wanted.values() for part in pair for cell in part.values())
    try:
        found = {p.name: (p.a, p.b) for p in build_points(frozen, pool, rows_a, rows_b)}
    except ValueError as error:
        lab.result.require("counts", "only_an_empty_cell_stops_the_count", empty, error)
        return
    lab.result.require("counts", "an_empty_cell_stops_the_count", not empty)
    lab.result.require("counts", "counts_are_the_true_grades", found == wanted, (found, wanted))


def refused(action: Callable[[], object], error: type[Exception], text: str) -> bool:
    try:
        action()
    except error as caught:
        return text in str(caught)
    return False


def check_excluded(lab: Lab, trial: Path) -> None:
    result, name, allowed = lab.result, TASKS[0], TASKS[1]
    listed, out, agents = lab.root / "excluded.txt", lab.root / "never", [{"name": "nop"}]
    listed.write_text(f"\n{name.upper()}\n\n{allowed}-longer\n")
    task, copy = lab.root / "tasks" / name, lab.root / "renamed"
    copy.mkdir()
    (copy / "task.toml").write_text((task / "task.toml").read_text())
    state = lab.root / "states" / f"{name}-abc1234-s3"
    with patched((points, "EXCLUDED_FILE", listed)):
        blocked = refused(
            lambda: points.write_state(trial, task, 0, out), points.ExcludedTaskError, name
        )
        result.require("excluded", "no_state_of_an_excluded_task", blocked and not out.exists())
        for folder in (task, copy, state):
            write = partial(points.write_job, lab.root, "no", [folder], agents, runs=1, at_once=1)
            blocked = refused(write, points.ExcludedTaskError, name)
            good = blocked and not (lab.root / "no.json").exists()
            result.require("excluded", "no_job_of_an_excluded_task", good, folder.name)
        points.write_job(lab.root, "yes", [lab.root / "tasks" / allowed], agents, runs=1, at_once=1)
        result.require("excluded", "other_tasks_are_accepted", (lab.root / "yes.json").exists())
    for line in ("two words", "# note", "a/b"):
        listed.write_text(f"{name}\n{line}\n")
        blocked = refused(lambda: points.excluded_tasks(listed), ValueError, "is not a task ID")
        result.require("excluded", "no_other_syntax", blocked, line)
    result.require(
        "excluded", "the_real_list_loads", len(points.excluded_tasks(points.EXCLUDED_FILE)) >= 0
    )


def agent_world(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        lab = Lab(result, Path(raw).resolve())
        (lab.home / "empty").mkdir(parents=True)
        pool = make_pool(lab)
        frozen, moved, starts = freeze(lab, pool)
        check_excluded(lab, lab.root / "jobs" / "pool" / pool[0]["trial"])
        if moved:
            if lab.rng.random() < 0.5:
                for saved in (lab.home / ".claude").rglob("*.jsonl"):
                    saved.unlink()
            batches = []
            for tag in ("a", "b"):
                lab.grades.clear()
                rows = move_batch(lab, tag, moved, starts)
                batches.append((rows, {key: list(value) for key, value in lab.grades.items()}))
            compare_counts(lab, frozen, pool, batches)
        result.scenarios += lab.trials

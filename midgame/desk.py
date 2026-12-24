import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from midgame import freeze
from midgame.disk import rule_of
from midgame.export import AS_IT_IS, Run, job_ended, job_runs, scan
from midgame.points import move_agents, write_job, write_whole
from midgame.screen_sign import AGENT_KEY, DESIGN_KEY
from midgame.settings import BATCH_SIGN_KEY, Settings, check_agents, set_agent, test_settings

SEED = "midgame-supervisor-test-1"
MODEL = "claude-haiku-5-5"
STEPS_MAX = 24
AT_ONCE = 3
AGAIN = "-again-"
FINAL_JOBS_MAX = 30
RECORD_KEYS = {"steps", "calls", "kept_step", "kept_image", "final_image", "image_problems"}
Dead = frozenset[str]


def files(folder: Path, head: str) -> list[Path]:
    return [
        path for path in scan(folder) if path.name.startswith(head) and path.name.endswith(".json")
    ]


@dataclass(frozen=True)
class Desk:
    home: Path
    experiment: Path
    seen: dict[Path, list[Run]] = field(default_factory=dict, compare=False)

    def runs(self, path: Path, dead: Dead) -> list[Run]:
        if path not in self.seen:
            if not job_ended(path) and path.stem not in dead:
                name = path.stem
                raise ValueError(f"not finished: {name} (--ended {name} when it is dead)")
            self.check_agents(path)
            rule = rule_of(self.home, path.stem, self.experiment / "allowlist.json")
            self.seen[path] = job_runs(path, self.settings.get(BATCH_SIGN_KEY), rule)
        return self.seen[path]

    @property
    def work(self) -> Path:
        return self.home / "supervisor-test"

    @property
    def settings(self) -> Settings:
        return test_settings(self.experiment, self.work)

    def check_agents(self, path: Path) -> None:
        check_agents(path.stem, json.loads(path.read_text(encoding="utf-8")), self.settings)

    def agents(self, *moves: str) -> list[dict]:
        options = self.settings.get(AGENT_KEY)
        return [set_agent(agent, options) for agent in move_agents(MODEL, STEPS_MAX, moves)]

    @property
    def design(self) -> dict | None:
        return self.settings.get(DESIGN_KEY)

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
        return [first, *files(self.home, f"st-{kind}{AGAIN}")]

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
    assert isinstance(desk.settings, dict)
    problems = freeze.check(desk.experiment)
    if problems:
        raise ValueError(f"the freeze check fails: {'; '.join(problems)}")
    name = f"st-{kind}"
    if (desk.home / f"{name}.json").exists() or (desk.home / "jobs" / name).exists():
        raise ValueError(f"the job {name} exists already")
    return write_job(desk.home, name, states, agents, runs=runs, at_once=AT_ONCE)


def pool_agent(desk: Desk) -> dict:
    agent = move_agents(MODEL, STEPS_MAX, ("fresh",))[0]
    given = {"steps_max": STEPS_MAX, "record_one": SEED, "record_final": True}
    return set_agent({**agent, "kwargs": given}, desk.settings.get(AGENT_KEY))


def test_tasks(desk: Desk) -> list[str]:
    return desk.read("tasks")["tasks"]


def pool_kind(desk: Desk, task: str) -> str:
    if task not in test_tasks(desk):
        raise ValueError(f"{task} is not a test task")
    return f"pool-{task}"


def check_dead(desk: Desk, dead: Dead) -> None:
    for name in sorted(dead):
        if not (desk.home / f"{name}.json").exists():
            raise ValueError(f"--ended {name}: there is no such job file")
        if not (desk.home / "jobs" / name).is_dir():
            raise ValueError(f"--ended {name}: this job never started, start it")


def rows_of(desk: Desk, kind: str, dead: Dead) -> list[dict]:
    return [run.row for path in desk.jobs(kind) for run in desk.runs(path, dead)]


def retry_groups(desk: Desk, kind: str, dead: Dead) -> dict[Path, tuple[list[Path], dict, int]]:
    path = desk.job(kind)
    first = json.loads(path.read_text(encoding="utf-8"))
    places = {Path(task["path"]).name: Path(task["path"]) for task in first["tasks"]}
    lost: dict[tuple[str, str], int] = defaultdict(int)
    for run in desk.runs(path, dead):
        lost[run.row["state"], run.row["move"]] += not run.row["graded"]
    groups: dict[tuple[str, int], list[Path]] = defaultdict(list)
    for (state, move), count in sorted(lost.items()):
        if count:
            groups["fresh" if move in ("clear", "restart") else move, count].append(places[state])
    special = {"pool": pool_agent(desk), AS_IT_IS: {"name": "nop"}}
    jobs = {}
    for (move, count), states in sorted(groups.items()):
        agent = special.get(move) or desk.agents(move)[0]
        name = f"{kind}{AGAIN}{move.replace(' ', '-')}-n{count}"
        jobs[desk.job(name)] = states, agent, count
    for path in desk.jobs(kind)[1:]:
        if path not in jobs or not same_job(path, *jobs[path]):
            raise ValueError(f"{kind} has a retry job that is not its lost runs: {path.name}")
    return jobs


def same_job(path: Path, states: list[Path], agent: dict, runs: int) -> bool:
    job = json.loads(path.read_text(encoding="utf-8"))
    places = [task["path"] for task in job["tasks"]]
    wanted = [str(state) for state in states]
    return places == wanted and job["agents"] == [agent] and job["n_samples"] == runs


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
    trials = []
    for run in [run for path in desk.jobs(kind) for run in desk.runs(path, dead)]:
        if run.path is None:
            continue
        row, record = run.row, run.record
        if isinstance(record, dict) and set(record) >= RECORD_KEYS:
            trials.append((run.path, row, record))
            continue
        state = "graded" if row["graded"] else f"unmeasured: {row['unmeasured_reason']}"
        text = f"{run.path.name} ({state}) has no readable record: no moment, its images stay"
        print(text, file=sys.stderr)
    return sorted(trials, key=lambda item: item[0].name)

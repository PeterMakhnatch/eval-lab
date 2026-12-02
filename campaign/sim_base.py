from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from random import Random

from campaign.plan import Plan, base_arm, load
from campaign.runner import Runner
from campaign.sim_fixture import TWIN_SUFFIX, FakeJob, Scenario, World


@dataclass(frozen=True)
class Violation:
    seed: int
    step: str
    invariant: str
    detail: str

    def __str__(self) -> str:
        return f"seed {self.seed} at {self.step}: {self.invariant}: {self.detail}"


class Run:
    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.failures: list[Violation] = []
        self.checks = 0
        self.case = ""
        self.step = "start"

    def check(self, ok: bool, invariant: str, detail: str) -> None:
        self.checks += 1
        if not ok and len(self.failures) < 64:
            self.failures.append(Violation(self.seed, self.step, invariant, detail))


@dataclass
class Proc:
    owner: int
    runner: Runner
    start_sha: str
    mode: str
    lanes: tuple[str, ...]
    plan_path: Path
    killed: bool = False
    done: bool = False
    terminal: Counter[str] = field(default_factory=Counter)
    reasons: dict[str, str] = field(default_factory=dict)
    stopping: dict[str, str] = field(default_factory=dict)
    lock_notes: int = 0


class SimBase:
    def __init__(self, run: Run, case: Scenario, root: Path) -> None:
        self.run = run
        self.case = case
        self.root = root
        self.world = World(case, root, Random(case.seed ^ 0x5EED5EED))
        self.plan_path = root / "plan.toml"
        self.twin_path = root / f"plan{TWIN_SUFFIX}.toml"
        self.procs: dict[int, Proc] = {}
        self.next_owner = 1000
        self.phase = "run"
        self.spawned: dict[str, int] = {}
        self.last_job: dict[tuple[int, str], int] = {}
        self.pending: list[tuple[float, Path, tuple[str, ...]]] = []
        self.operator: list[tuple[float, Path, str, bool]] = []
        self.tried: set[tuple[Path, str]] = set()
        self.resumes = 0
        self.fired: set[str] = set()
        self.events: Counter[str] = Counter()
        self.interrupting = 0
        self.frozen = 0.0
        self.plans: dict[Path, Plan] = {}
        self.flag_since: dict[str, float] = {}
        self.in_tick: set[int] = set()
        self.side_tick_at = 0.0
        self.held_before: dict[int, dict[str, float]] = {}
        self.slow_settled = False

    def plan(self, path: Path | None = None) -> Plan:
        return load(path or self.plan_path)

    def plan_paths(self) -> list[Path]:
        return [self.plan_path, *([self.twin_path] if self.case.twin else [])]

    def root_plan(self, output_root: Path) -> Plan:
        if output_root not in self.plans:
            for path in self.plan_paths():
                plan = load(path)
                self.plans[plan.output_root] = plan
        return self.plans[output_root]

    def lane_of(self, out: str) -> str:
        return self.plan().lane_of(base_arm(out)).name

    def alive_jobs(self) -> list[FakeJob]:
        return [job for job in self.world.jobs.values() if job.alive]

    def lane_jobs(self, plan: Plan, lane: str) -> list[FakeJob]:
        return [job for job in self.alive_jobs()
                if job.out.parent == plan.output_root and self.lane_of(job.out.name) == lane]

    def rewarded(self, out: Path, skip: frozenset[str]) -> set[str]:
        return {trial.name for path, trial in self.world.truth.trials.items()
                if Path(path).parent == out and trial.rewarded and trial.name not in skip}

    def stalled(self, out: Path) -> frozenset[str]:
        if not self.case.detector:
            return frozenset()
        return frozenset(trial.name for path, trial in self.world.truth.trials.items()
                         if Path(path).parent == out and trial.fault == "stalled" and trial.end is not None)

    def pilot_short(self, plan: Plan, name: str) -> bool:
        arm = plan.arm(name)
        out = plan.output_root / name
        planned = len(self.case.arm(name).instances) * arm.attempts
        return not out.is_dir() or len(self.rewarded(out, frozenset())) < planned

    def finish_proc(self, proc: Proc) -> None:
        proc.done = True
        held = [path.name for path, owner in self.world.locks.items() if owner == proc.owner]
        saved, self.run.step = self.run.step, f"{self.phase}/exit"
        self.run.check(not held, "locks-released", f"owner {proc.owner} still holds {held}")
        self.run.step = saved
        self.world.kill_owner(proc.owner)

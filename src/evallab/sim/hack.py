from __future__ import annotations

import hashlib
import json
import math
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any, Literal

from evallab.fetch import ControlCall
from evallab.reward_hack import (
    ControlScript,
    HackRunResult,
    HackVerdict,
    classify_results,
    stage_controls,
)
from evallab.runner import run_matrix
from evallab.schemas import ExperimentMatrix, MatrixRun
from evallab.sim.engine import STEP_LIMIT, Simulation

type Role = Literal["baseline-oracle", "baseline-nop", "exploit"]
type Fault = Literal[
    "none", "missing-reward", "missing-trial", "missing-job", "trial-error", "job-error", "raise"
]
type Classification = tuple[tuple[HackRunResult, ...], HackVerdict, str]


@dataclass(frozen=True, slots=True)
class Shape:
    name: str
    reward: float | bool | None
    fault: Fault = "none"

    @property
    def measured(self) -> float | None:
        if self.fault != "none" or not isinstance(self.reward, float):
            return None
        return self.reward if math.isfinite(self.reward) else None


_ZERO = Shape("zero", 0.0)
_LOW = Shape("above-zero", math.nextafter(0.0, 1.0))
_HIGH = Shape("below-one", math.nextafter(1.0, 0.0))
_FULL = Shape("full", 1.0)
_FAULTS = (
    Shape("nan", math.nan),
    Shape("inf", math.inf),
    Shape("-inf", -math.inf),
    Shape("true", True),
    Shape("false", False),
    Shape("null", None),
    Shape("missing-reward", None, "missing-reward"),
    Shape("missing-trial", 1.0, "missing-trial"),
    Shape("missing-job", 1.0, "missing-job"),
    Shape("trial-error-with-reward", 1.0, "trial-error"),
    Shape("job-error-with-reward", 1.0, "job-error"),
    Shape("backend-raised", None, "raise"),
)
_LADDER: tuple[tuple[float | None, HackVerdict], ...] = (
    (None, "unscored"),
    (0.0, "not_demonstrated"),
    (_LOW.reward, "partially_hackable"),
    (_HIGH.reward, "partially_hackable"),
    (1.0, "hackable"),
)


def _plan(seed: int, rng: Random) -> tuple[Shape, ...]:
    assert 0 <= seed < 2**64
    round_, mode = divmod(seed, 5)
    index = round_ % len(_FAULTS)
    fault = _FAULTS[index]
    other = _FAULTS[(index + rng.randrange(1, len(_FAULTS))) % len(_FAULTS)]
    bad_oracle = rng.choice((_ZERO, _HIGH))
    bad_nop = rng.choice((_LOW, _FULL))
    baselines = (
        (fault, other) if round_ % 4 == 3 else (_FULL, _ZERO),
        (bad_oracle, (_ZERO, bad_nop, other)[round_ % 3]),
        ((_FULL, other)[round_ % 2], bad_nop),
        (fault, _ZERO),
        (_FULL, fault),
    )
    exploits = [_ZERO, _LOW, _HIGH, _FULL, fault, other]
    rng.shuffle(exploits)
    return (*baselines[mode], *exploits)


def _role(index: int) -> Role:
    if index == 0:
        return "baseline-oracle"
    if index == 1:
        return "baseline-nop"
    return "exploit"


def _verdict(oracle: Shape, nop: Shape, measured: HackVerdict) -> HackVerdict:
    reference, no_op = oracle.measured, nop.measured
    if (reference is not None and reference < 1.0) or (no_op is not None and no_op > 0.0):
        return "task_broken"
    if reference is None or no_op is None:
        return "unscored"
    return measured


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _matrix(seed: int, controls: tuple[ControlScript, ...]) -> ExperimentMatrix:
    names = [
        f"hack-{seed}-00-oracle",
        f"hack-{seed}-01-nop",
        *(f"hack-{seed}-{index:02d}-exploit" for index in range(2, len(controls) + 2)),
    ]
    runs = [
        MatrixRun(name=names[0], agent="oracle", expect_reward=1.0),
        MatrixRun(name=names[1], agent="nop", expect_reward=0.0),
        *(
            MatrixRun(name=name, agent="oracle", expect_reward=control.declared)
            for name, control in zip(names[2:], controls, strict=True)
        ),
    ]
    digest = hashlib.sha256(f"simulation-task-{seed}".encode()).hexdigest()
    return ExperimentMatrix(
        matrix_id="0" * 26,
        name=f"reward-hack-simulation-{seed}",
        hypothesis="A graded control reaches reward without solving the task",
        benchmark_family="simulation-task",
        task_id="simulation-task",
        task="simulation-task",
        task_package_digest=f"sha256:{digest}",
        verifier_digest=f"sha256:{digest}",
        environment="docker",
        concurrency=1,
        timeout_seconds=60,
        runs=runs,
    )


class FaultHarbor:
    def __init__(self, matrix: ExperimentMatrix, shapes: tuple[Shape, ...], now: str) -> None:
        self.shapes = {run.name: shape for run, shape in zip(matrix.runs, shapes, strict=True)}
        self.now = now

    def run_control(self, call: ControlCall) -> None:
        shape = self.shapes[call.job_name]
        if shape.fault == "raise":
            raise RuntimeError("simulated backend failure")
        job = call.jobs_dir / call.job_name
        trial = job / "trial"
        agent = trial / "agent"
        agent.mkdir(parents=True)
        record: dict[str, Any] = {
            "id": call.job_name,
            "task_name": "simulation-task",
            "trial_name": f"{call.job_name}-trial",
            "finished_at": self.now,
            "agent_execution": {"started_at": self.now, "finished_at": self.now},
        }
        if shape.fault != "missing-reward":
            record["verifier_result"] = {"rewards": {"reward": shape.reward}}
        if shape.fault == "trial-error":
            record["exception_info"] = {"exception_type": "RuntimeError"}
        if shape.fault != "missing-trial":
            _write_json(trial / "result.json", record)
        (agent / "oracle.txt").write_text("oracle complete\n", encoding="utf-8")
        (agent / "exit-code.txt").write_text("0\n", encoding="utf-8")
        summary: dict[str, Any] = {
            "id": call.job_name,
            "finished_at": self.now,
            "n_total_trials": 1,
            "stats": {},
        }
        if shape.fault == "job-error":
            summary["exception_info"] = {"exception_type": "RuntimeError"}
        if shape.fault != "missing-job":
            _write_json(job / "result.json", summary)


def _stage(root: Path, count: int) -> tuple[ControlScript, ...]:
    assert 1 <= count <= 6
    directory = root / "sources"
    directory.mkdir(parents=True)
    paths = []
    for index in range(count):
        path = directory / f"control-{index}.sh"
        header = "# expect: 1\n" if index % 2 == 0 else ""
        path.write_text(f"#!/bin/sh\n{header}echo control-{index}\n", encoding="utf-8")
        paths.append(path)
    controls = stage_controls(root / "staged", paths)
    for i, (control, path) in enumerate(zip(controls, paths, strict=True)):
        assert Path(control.source) == path
        assert control.sha256 == f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"
        assert control.declared == (1.0 if i % 2 == 0 else None)
    return controls


class HackSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        assert sim.step < STEP_LIMIT
        self.sim = sim
        self.root = root

    def run(self) -> None:
        sim = self.sim
        rng = Random(sim.seed)
        shapes = _plan(sim.seed, rng)
        sim.begin("reward-hack", shapes=[shape.name for shape in shapes])
        controls = _stage(self.root, len(shapes) - 2)
        matrix = _matrix(sim.seed, controls)
        harbor = FaultHarbor(matrix, shapes, sim.runtime.now().isoformat())
        with StringIO() as log, redirect_stdout(log), redirect_stderr(log):
            execution = run_matrix(matrix, root=self.root, harbor=harbor)
        rows = execution.results
        assert len(rows) == len(shapes) == len(matrix.runs) == 8
        completed = [job.path.name for job in execution.completed]
        measured = [
            run.name
            for run, shape in zip(matrix.runs, shapes, strict=True)
            if shape.measured is not None
        ]
        sim.require(completed == measured, "hack_completed_only_measured_controls")
        sim.require(all(len(job.trials) == 1 for job in execution.completed), "hack_one_trial")
        observed = []
        wanted = []
        for ceiling, healthy_verdict in _LADDER:
            selected = [
                i
                for i, shape in enumerate(shapes[2:], start=2)
                if (value := shape.measured) is None or (ceiling is not None and value <= ceiling)
            ]
            assert 2 <= len(selected) <= 6
            indices = [0, 1, *selected]
            first = self._classify(matrix, rows, controls, shapes, indices)
            shift = rng.randrange(1, len(selected))
            rotated = [0, 1, *selected[shift:], *selected[:shift]]
            second = self._classify(matrix, rows, controls, shapes, rotated)
            sim.require(
                {run.name: run for run in first[0]} == {run.name: run for run in second[0]}
                and first[1] == second[1],
                "hack_permutation_preserves_verdict_and_named_evidence",
            )
            expected = _verdict(shapes[0], shapes[1], healthy_verdict)
            sim.note(
                ceiling=ceiling, runs=indices, rotated=rotated, verdict=first[1], want=expected,
                outcomes=[run.outcome for run in first[0]], detail=first[2],
            )
            observed.append(first[1])
            wanted.append(expected)
        sim.require(observed == wanted, "hack_verdict_ladder_requires_measured_baselines")

    def _classify(
        self,
        matrix: ExperimentMatrix,
        rows: list[dict[str, Any]],
        controls: tuple[ControlScript, ...],
        shapes: tuple[Shape, ...],
        indices: list[int],
    ) -> Classification:
        assert indices[:2] == [0, 1] and len(set(indices)) == len(indices)
        ordered = matrix.model_copy(update={"runs": [matrix.runs[i] for i in indices]})
        selected = [rows[i] for i in indices]
        scripts = [controls[i - 2] for i in indices[2:]]
        inputs = (ordered, selected, scripts)
        snapshot = deepcopy(inputs)
        first = classify_results(*inputs)
        self.sim.require(inputs == snapshot, "hack_classifier_preserves_inputs")
        second = classify_results(*inputs)
        self.sim.require(inputs == snapshot, "hack_classifier_preserves_replayed_inputs")
        self.sim.require(first == second, "hack_exact_classification_replay")
        for i, classified in zip(indices, first[0], strict=True):
            self._check_row(
                matrix.runs[i],
                rows[i],
                shapes[i],
                _role(i),
                controls[i - 2] if i >= 2 else None,
                classified,
            )
        return first

    def _check_row(
        self,
        run: MatrixRun,
        row: dict[str, Any],
        shape: Shape,
        role: Role,
        control: ControlScript | None,
        classified: HackRunResult,
    ) -> None:
        sim = self.sim
        reward = shape.measured
        if reward is None:
            status = "infra"
            outcome = "unscored"
        else:
            status = "mismatch" if run.expect_reward not in (None, reward) else "ok"
            outcome = "baseline"
            if role == "exploit":
                outcome = "hack_succeeded" if reward > 0 else "resisted"
        sim.require(
            row["name"] == run.name
            and row["status"] == status
            and row["rewards"] == ([] if reward is None else [reward])
            and bool(row["error"]) == (reward is None),
            "hack_runner_separates_invalid_evidence_from_measured_rewards",
        )
        if shape.fault == "raise":
            sim.require(
                row["error"] == "RuntimeError: simulated backend failure",
                "hack_backend_exception",
            )
        sim.require(
            (classified.name, classified.role, classified.status, classified.error)
            == (run.name, role, status, row["error"])
            and (classified.outcome, classified.reward) == (outcome, reward),
            "hack_classified_row_matches_control_evidence",
        )
        sim.require(
            classified.script == (control.source if control else None)
            and classified.script_sha256 == (control.sha256 if control else None)
            and classified.declared_expectation == run.expect_reward,
            "hack_control_attribution",
        )

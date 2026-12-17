from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from evallab.process_job import process_job
from evallab.results_home import _reward_summary
from evallab.sim.engine import STEP_LIMIT, Simulation

_REQUIRED = (
    "clean-pass",
    "clean-fail",
    "partial-credit",
    "forged",
    "mismatch",
    "orphan",
    "exception",
    "no-reward",
    "nan-reward",
    "positive-infinite-reward",
    "negative-infinite-reward",
    "boolean-reward",
    "string-reward",
    "unscored-sentinel",
    "invalid-result",
    "invalid-json",
    "invalid-txt",
    "valid-timeout",
)


@dataclass(frozen=True, slots=True)
class Shape:
    kind: str
    reward: Any
    tests: int
    passed: int
    failed: int
    kinds: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    scored: bool = True
    exception: str | None = None
    result_reward: bool = True
    reward_txt: float | None = None
    reward_json: float | None = None
    reward_valid: bool | None = None
    unscored_reward: float | None = None


@dataclass(frozen=True, slots=True)
class Expectation:
    n_trials: int
    n_pass: int
    n_fail: int
    n_unscored: int
    kinds: dict[str, int]


def _number_text(value: float) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")), encoding="utf-8")


def _valid_shapes() -> list[Shape]:
    return [
        Shape("clean-pass", 1.0, 2, 2, 0),
        Shape("clean-fail", 0.0, 2, 0, 2),
        Shape(
            "partial-credit",
            1.0,
            3,
            2,
            1,
            kinds=("partial-credit",),
            flags=("reward_report:partial-credit:2/3-passed",),
        ),
        Shape(
            "forged",
            1.0,
            2,
            0,
            2,
            kinds=("forged",),
            flags=("reward_report:forged:0/2-passed",),
        ),
        Shape(
            "mismatch",
            1.0,
            2,
            2,
            0,
            kinds=("mismatch",),
            flags=("reward_report:mismatch:1-vs-0",),
            reward_txt=0.0,
        ),
        Shape(
            "orphan",
            None,
            2,
            1,
            1,
            kinds=("orphan",),
            flags=("reward_report:orphan:0.5",),
            scored=False,
            exception="RuntimeError",
            result_reward=False,
            reward_txt=0.5,
        ),
        Shape(
            "exception",
            None,
            2,
            1,
            1,
            scored=False,
            exception="RuntimeError",
            result_reward=False,
        ),
        Shape("no-reward", None, 0, 0, 0, scored=False, result_reward=False),
    ]


def _invalid_shapes() -> list[Shape]:
    return [
        Shape("nan-reward", float("nan"), 0, 0, 0, scored=False),
        Shape("positive-infinite-reward", float("inf"), 0, 0, 0, scored=False),
        Shape("negative-infinite-reward", float("-inf"), 0, 0, 0, scored=False),
        Shape("boolean-reward", True, 0, 0, 0, scored=False),
        Shape("string-reward", "1.0", 0, 0, 0, scored=False),
        Shape(
            "unscored-sentinel",
            -1.0,
            0,
            0,
            0,
            scored=False,
            unscored_reward=-1.0,
        ),
        Shape("invalid-result", 1.0, 0, 0, 0, scored=False, reward_valid=False, unscored_reward=1.0, exception="ApiError"),
        Shape("invalid-json", None, 0, 0, 0, scored=False, reward_valid=False, unscored_reward=1.0,
              result_reward=False, reward_json=1.0),
        Shape("invalid-txt", None, 0, 0, 0, scored=False, reward_valid=False, unscored_reward=0.0,
              result_reward=False, reward_txt=0.0),
        Shape("valid-timeout", 1.0, 0, 0, 0, reward_valid=True, exception="AgentTimeoutError"),
    ]


def _required_shapes() -> list[Shape]:
    return [*_valid_shapes(), *_invalid_shapes()]


def _random_shape(rng: Random) -> Shape:
    choices = (
        Shape(
            "forged-mismatch",
            1.0,
            2,
            0,
            2,
            kinds=("forged", "mismatch"),
            flags=(
                "reward_report:forged:0/2-passed",
                "reward_report:mismatch:1-vs-0.5",
            ),
            reward_txt=0.5,
        ),
        Shape(
            "partial-credit",
            1.0,
            3,
            2,
            1,
            kinds=("partial-credit",),
            flags=("reward_report:partial-credit:2/3-passed",),
        ),
        Shape(
            "mismatch-zero",
            0.0,
            2,
            2,
            0,
            kinds=("mismatch",),
            flags=("reward_report:mismatch:0-vs-1",),
            reward_txt=1.0,
        ),
        Shape(
            "orphan-full",
            None,
            2,
            1,
            1,
            kinds=("orphan",),
            flags=("reward_report:orphan:1",),
            scored=False,
            exception="RuntimeError",
            result_reward=False,
            reward_txt=1.0,
        ),
        Shape(
            "forged-three",
            1.0,
            3,
            0,
            3,
            kinds=("forged",),
            flags=("reward_report:forged:0/3-passed",),
        ),
    )
    return rng.choice(choices)


def shapes_for(rng: Random) -> list[Shape]:
    state = rng.getstate()
    shapes = _required_shapes()
    assert [shape.kind for shape in shapes] == list(_REQUIRED)
    optional = rng.random() < 0.5
    if optional:
        shapes.append(_random_shape(rng))
    legacy_order = list(range(8 if optional else 7))
    rng.shuffle(legacy_order)
    local = Random()
    local.setstate(state)
    local.shuffle(shapes)
    return shapes


def expectation_for(shapes: list[Shape]) -> Expectation:
    scored = [shape for shape in shapes if shape.scored]
    return Expectation(
        n_trials=len(shapes),
        n_pass=sum(1 for shape in scored if (shape.reward or 0.0) >= 1.0),
        n_fail=sum(1 for shape in scored if (shape.reward or 0.0) < 1.0),
        n_unscored=len(shapes) - len(scored),
        kinds=dict(sorted(Counter(kind for shape in shapes for kind in shape.kinds).items())),
    )


def _write_trial(root: Path, name: str, shape: Shape) -> None:
    directory = root / name
    verifier = directory / "verifier"
    verifier.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {"task_name": "simulation-task", "trial_name": name}
    if shape.result_reward:
        result["verifier_result"] = {"rewards": {"reward": shape.reward}}
    if shape.exception:
        result["exception_info"] = {"exception_type": shape.exception}
    if shape.reward_valid is not None:
        result["reward_valid"] = shape.reward_valid
    if shape.reward_json is not None:
        _write_json(verifier / "reward.json", {"reward": shape.reward_json})
    _write_json(directory / "result.json", result)
    if shape.tests > 0:
        _write_json(
            verifier / "ctrf.json",
            {
                "results": {
                    "summary": {
                        "tests": shape.tests,
                        "passed": shape.passed,
                        "failed": shape.failed,
                    }
                }
            },
        )
    if shape.reward_txt is not None:
        text = _number_text(shape.reward_txt)
        (verifier / "reward.txt").write_text(text, encoding="utf-8")


def _write_invalid_results(job: Path) -> None:
    empty = job / "empty-result"
    empty.mkdir(parents=True, exist_ok=True)
    (empty / "result.json").write_bytes(b"")
    object_only = job / "object-only-result"
    object_only.mkdir(parents=True, exist_ok=True)
    _write_json(object_only / "result.json", {})
    corrupted = job / "corrupted-result"
    corrupted.mkdir(parents=True, exist_ok=True)
    (corrupted / "result.json").write_text('{"trial_name":', encoding="utf-8")


def _write_job(job: Path, names: list[str], shapes: list[Shape]) -> None:
    _write_json(job / "config.json", {})
    for name, shape in zip(names, shapes, strict=True):
        _write_trial(job, name, shape)
    _write_invalid_results(job)


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    paths = sorted(root.rglob("*"))
    assert len(paths) <= 128
    return {
        path.relative_to(root).as_posix(): None if path.is_dir() else path.read_bytes()
        for path in paths
    }


def _summary_text(n_pass: int, n_fail: int, n_unscored: int, forged: int) -> str:
    base = f"{n_pass} pass, {n_fail} fail, {n_unscored} unscored"
    return f"{base}, forged {forged}" if forged > 0 else base


def _reverse_directory_order(job: Path, names: list[str]) -> None:
    assert len(names) <= 32
    temporary = [job / f".permuted-{index}" for index in range(len(names))]
    for name, path in zip(names, temporary, strict=True):
        (job / name).rename(path)
    for name, path in reversed(list(zip(names, temporary, strict=True))):
        path.rename(job / name)


class ProcessJobSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        assert sim.step <= STEP_LIMIT
        self.sim = sim
        self.root = root

    def run(self) -> None:
        shapes = shapes_for(self.sim.rng)
        expected = expectation_for(shapes)
        assert len(_REQUIRED) <= expected.n_trials <= len(_REQUIRED) + 1
        assert expected.n_pass + expected.n_fail + expected.n_unscored == expected.n_trials
        job = self.root / "job"
        published = self.root / "published"
        output = published / "processed"
        names = [f"{index:02d}-{shape.kind}" for index, shape in enumerate(shapes)]
        _write_job(job, names, shapes)
        original_input = _tree_snapshot(job)
        report = self.process(job, output, expected)
        self.check_trials(output, names, shapes)
        self.check_summary(report, expected)
        actual = {
            path.name.removeprefix("trial-").removesuffix(".json")
            for path in output.glob("trial-*.json")
        }
        self.sim.require(actual == set(names), "process_job_invalid_result_exclusion")
        self.check_idempotency(job, names, output, report)
        self.check_empty_job()
        self.sim.require(_tree_snapshot(job) == original_input, "process_job_input_immutable")
        self.check_index(published, expected)

    def process(self, job: Path, output: Path, expected: Expectation) -> dict[str, Any]:
        self.sim.begin(
            "process-job",
            trials=expected.n_trials,
            kinds=sorted(expected.kinds),
            publish=False,
            ingest=False,
        )
        return process_job(job, output_dir=output, publish=False, ingest=False)

    def check_idempotency(
        self,
        job: Path,
        names: list[str],
        output: Path,
        report: dict[str, Any],
    ) -> None:
        before_input = _tree_snapshot(job)
        before_output = _tree_snapshot(output)
        _reverse_directory_order(job, names)
        self.sim.require(_tree_snapshot(job) == before_input, "process_job_permutation_input")
        repeated = process_job(job, output_dir=output, publish=False, ingest=False)
        self.sim.note(idempotent=True, permutation="reverse")
        self.sim.require(repeated == report, "process_job_rerun_report")
        self.sim.require(_tree_snapshot(output) == before_output, "process_job_rerun_output")
        self.sim.require(_tree_snapshot(job) == before_input, "process_job_rerun_input_immutable")

    def check_empty_job(self) -> None:
        root = self.root / "empty"
        job = root / "job"
        published = root / "published"
        _write_json(job / "config.json", {})
        before = _tree_snapshot(job)
        report = process_job(
            job,
            output_dir=published / "processed",
            publish=False,
            ingest=False,
        )
        summary = report["summary"]
        outcomes = tuple(summary[key] for key in ("n_trials", "n_pass", "n_fail", "n_unscored"))
        self.sim.note(empty_job=outcomes)
        self.sim.require(outcomes == (0, 0, 0, 0), "process_job_empty_outcomes")
        self.sim.require(not report["trials"], "process_job_empty_trials")
        self.sim.require(_tree_snapshot(job) == before, "process_job_empty_input_immutable")
        self.sim.require(
            _reward_summary(published) == "0 pass, 0 fail, 0 unscored",
            "process_job_empty_index_summary",
        )

    def check_summary(self, report: dict[str, Any], expected: Expectation) -> None:
        sim = self.sim
        summary = report["summary"]
        sim.note(
            n_pass=summary["n_pass"],
            n_fail=summary["n_fail"],
            n_unscored=summary["n_unscored"],
            flags=summary["reward_report_flags"],
        )
        sim.require(summary["n_trials"] == expected.n_trials, "process_job_trial_count")
        total = summary["n_pass"] + summary["n_fail"] + summary["n_unscored"]
        sim.require(total == summary["n_trials"], "process_job_outcome_partition")
        sim.require(
            (summary["n_pass"], summary["n_fail"], summary["n_unscored"])
            == (expected.n_pass, expected.n_fail, expected.n_unscored),
            "process_job_outcome_counts",
        )
        sim.require(
            summary["reward_report_flags"] == expected.kinds,
            "process_job_reward_report_kinds",
        )

    def check_trials(self, output: Path, names: list[str], shapes: list[Shape]) -> None:
        sim = self.sim
        for name, shape in zip(names, shapes, strict=True):
            record = json.loads((output / f"trial-{name}.json").read_text(encoding="utf-8"))
            flags = sorted(flag for flag in record["flags"] if flag.startswith("reward_report:"))
            expected_reward = shape.reward if shape.scored else shape.unscored_reward
            sim.note(trial=name, reward=record["reward"], scored=record["scored"], flags=flags)
            sim.require(record["trial_name"] == name, "process_job_trial_identity")
            sim.require(record["reward"] == expected_reward, "process_job_trial_reward")
            if shape.reward_valid is not None:
                source = "verifier_result" if shape.result_reward else "reward.json" if shape.reward_json is not None else "reward.txt"
                sim.require(record["reward_source"] == source, "process_job_invalid_reward_source")
                sim.require(record["counts"]["raw_reward"] == expected_reward, "process_job_invalid_raw_reward")
                sim.require(record["scored"] is shape.reward_valid, "process_job_explicit_reward_validity")
                if not shape.reward_valid:
                    sim.require(record["counts"]["verdict"] == "excluded", "process_job_invalid_reward_excluded")
                    sim.require("reward_excluded_invalid" in record["flags"], "process_job_invalid_exclusion_visible")
                    sim.require(record["diagnosis"]["outcome"] == "unscored", "process_job_invalid_diagnosis")
                    sim.require(record["diagnosis"]["reward"] == expected_reward, "process_job_invalid_diagnosis_reward")
                    evidence = record["counts"]["evidence"]
                    sim.require(all(row.get("excerpt") != "no verifier reward" for row in evidence), "process_job_invalid_evidence")
            sim.require(record["scored"] == shape.scored, "process_job_trial_scored")
            sim.require(flags == sorted(shape.flags), "process_job_trial_flags")

    def check_index(self, published: Path, expected: Expectation) -> None:
        sim = self.sim
        forged = expected.kinds.get("forged", 0)
        sim.begin("process-job-index", forged=forged)
        text = _reward_summary(published)
        sim.require(
            text == _summary_text(expected.n_pass, expected.n_fail, expected.n_unscored, forged),
            "process_job_index_summary",
        )
        variant = self.root / "index-variant"
        _write_json(
            variant / "processed" / "job.json",
            {
                "summary": {
                    "n_pass": expected.n_pass,
                    "n_fail": expected.n_fail,
                    "n_unscored": expected.n_unscored,
                    "reward_report_flags": {} if forged > 0 else {"forged": 2},
                }
            },
        )
        variant_text = _reward_summary(variant)
        sim.note(index_variant=variant_text)
        sim.require(
            variant_text
            == _summary_text(
                expected.n_pass,
                expected.n_fail,
                expected.n_unscored,
                0 if forged > 0 else 2,
            ),
            "process_job_index_forged_condition",
        )

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from evallab import job_verify, probe03, regrade, results, reward_report
from evallab.sim.engine import Simulation

_NAN = float("nan")
_INFINITY = float("inf")
_ABSENT = object()
_VALUES = (0.0, 0.25, 0.5, 0.75, 1.0, 2.5, -2.5, -0.5)
_SOURCES = ("result", "reward_json", "reward_txt", "orphan")


@dataclass(frozen=True, slots=True)
class Shape:
    name: str
    value: Any
    source: str
    exception: bool = False
    assess_anomaly: bool = False


@dataclass(frozen=True, slots=True)
class FileCase:
    name: str
    kind: str
    payload: bytes
    reward: float | None
    file_value: Any = _ABSENT
    error: str | None = None
    escaping: bool = False


@dataclass(frozen=True, slots=True)
class Expectation:
    probe_value: float | None
    probe_scored: bool
    results_value: float | None
    regrade_value: float | None
    verify_problem: str | None
    assess_kind: str
    assess_reward: float | None


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _problem(value: Any) -> str | None:
    assert value is not _ABSENT
    if isinstance(value, bool):
        return "reward_bool"
    if not isinstance(value, int | float):
        return "reward_non_numeric"
    if not math.isfinite(value):
        return "reward_non_finite"
    if float(value) == -1:
        return "reward_unscored_sentinel"
    return None


def _expected(shape: Shape) -> Expectation:
    number = _finite(shape.value)
    in_result = shape.source == "result"
    file_number = None
    if shape.source in ("reward_json", "reward_txt", "orphan") and not shape.exception:
        file_number = number
    probe_value = number if in_result else file_number
    probe_scored = probe_value is not None and probe_value != -1
    kept = number if in_result else None
    verify_problem = None if shape.value is _ABSENT else _problem(shape.value)
    if probe_scored and shape.assess_anomaly:
        assess_kind, assess_reward = "record", probe_value
    elif not probe_scored and shape.exception and shape.source == "reward_txt":
        assess_kind, assess_reward = "orphan", None
    else:
        assess_kind, assess_reward = "none", None
    return Expectation(
        probe_value=probe_value,
        probe_scored=probe_scored,
        results_value=kept,
        regrade_value=kept,
        verify_problem=verify_problem,
        assess_kind=assess_kind,
        assess_reward=assess_reward,
    )


def _number_text(value: Any) -> str:
    assert isinstance(value, float)
    return repr(value) if not math.isfinite(value) else format(value, ".17g")


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")), encoding="utf-8")


def _write_anomaly(verifier: Path, shape: Shape) -> None:
    value = shape.value
    assert isinstance(value, float) and math.isfinite(value)
    if value > 0:
        _write_json(verifier / "ctrf.json", {"results": {"tests": [{"status": "failed"}]}})
        if shape.source != "reward_txt":
            (verifier / "reward.txt").write_text(_number_text(value), encoding="utf-8")
    else:
        assert shape.source != "reward_txt"
        (verifier / "reward.txt").write_text(_number_text(value + 1.0), encoding="utf-8")


def _write(root: Path, shape: Shape) -> Path:
    directory = root / shape.name
    verifier = directory / "verifier"
    verifier.mkdir(parents=True, exist_ok=True)
    if shape.source == "orphan":
        (verifier / "reward.txt").write_text(_number_text(shape.value), encoding="utf-8")
        return directory
    result: dict[str, Any] = {"task_name": "simulation-task", "trial_name": shape.name}
    if shape.source == "result":
        result["verifier_result"] = {"rewards": {"reward": shape.value}}
    elif shape.source == "result_empty":
        result["verifier_result"] = {"rewards": {}}
    if shape.exception:
        result["exception_info"] = {"exception_type": "RuntimeError"}
    _write_json(directory / "result.json", result)
    if shape.source == "reward_json":
        _write_json(verifier / "reward.json", {"reward": shape.value})
    elif shape.source == "reward_txt":
        (verifier / "reward.txt").write_text(_number_text(shape.value), encoding="utf-8")
    if shape.assess_anomaly:
        _write_anomaly(verifier, shape)
    return directory


def _shapes(rng: Random) -> list[Shape]:
    shapes = [
        Shape("result-valid-one", 1.0, "result", assess_anomaly=True),
        Shape("result-valid-zero", 0.0, "result", assess_anomaly=True),
        Shape("result-fraction", 0.5, "result", assess_anomaly=True),
        Shape("result-negative", -0.5, "result", assess_anomaly=True),
        Shape("result-unscored-sentinel", -1.0, "result"),
        Shape("result-bool-true", True, "result"),
        Shape("result-bool-false", False, "result"),
        Shape("result-nan", _NAN, "result"),
        Shape("result-infinity", _INFINITY, "result"),
        Shape("result-negative-infinity", -_INFINITY, "result"),
        Shape("result-string", "0.5", "result"),
        Shape("result-list", [0.5], "result"),
        Shape("result-object", {"value": 0.5}, "result"),
        Shape("result-missing-rewards", _ABSENT, "missing"),
        Shape("result-empty-rewards", _ABSENT, "result_empty"),
        Shape("orphan-reward-txt", 0.5, "orphan"),
        Shape("reward-json-nan", _NAN, "reward_json"),
        Shape("reward-txt-infinity", _INFINITY, "reward_txt"),
        Shape("exception-reward-json", 1.0, "reward_json", exception=True),
        Shape("exception-reward-txt", 1.0, "reward_txt", exception=True),
    ]
    for index in range(rng.randrange(6, 23)):
        value = rng.choice(_VALUES)
        source = rng.choice(_SOURCES)
        exception = source != "orphan" and rng.random() < 0.1
        anomaly = (
            not exception
            and source in ("result", "reward_json", "reward_txt")
            and (value > 0 or source != "reward_txt")
        )
        shapes.append(Shape(f"random-{index:02d}", value, source, exception, anomaly))
    return shapes


def _file_cases(rng: Random) -> list[FileCase]:
    oversized = b" " * 131_072
    cases = [
        FileCase("json-whitespace-crlf", "json", b' \t\r\n{"reward":5e-1}\r\n', 0.5, 0.5),
        FileCase("json-scientific", "json", b'{"reward":-2.5e-1}', -0.25, -0.25),
        FileCase("json-negative-zero", "json", b'{"reward":-0.0}', -0.0, -0.0),
        FileCase("json-unscored", "json", b'{"reward":-1.0}', -1.0, -1.0),
        FileCase("json-bool-true", "json", b'{"reward":true}', None, True),
        FileCase("json-bool-false", "json", b'{"reward":false}', None, False),
        FileCase("json-string", "json", b'{"reward":"0.5"}', None, "0.5"),
        FileCase("json-list", "json", b'{"reward":[0.5]}', None, [0.5]),
        FileCase("json-null", "json", b'{"reward":null}', None, None),
        FileCase("json-nan", "json", b'{"reward":NaN}', None, _NAN),
        FileCase("json-infinity", "json", b'{"reward":Infinity}', None, _INFINITY),
        FileCase("json-negative-infinity", "json", b'{"reward":-Infinity}', None, -_INFINITY),
        FileCase("json-top-level-list", "json", b'[{"reward":0.5}]', None, error="verifier/reward.json: not_an_object"),
        FileCase("json-bom", "json", b'\xef\xbb\xbf{"reward":0.5}', None, error="verifier/reward.json: invalid_json"),
        FileCase("json-empty", "json", b"", None, error="verifier/reward.json: invalid_json"),
        FileCase("json-truncated", "json", b'{"reward":', None, error="verifier/reward.json: invalid_json"),
        FileCase("json-binary", "json", b'\x00\xff{"reward":0.5}', None, error="verifier/reward.json: unreadable"),
        FileCase("json-oversized", "json", oversized + b'{"reward":0.75}', 0.75, 0.75),
        FileCase("txt-whitespace-crlf", "txt", b" \t\r\n0.5\r\n", 0.5, 0.5),
        FileCase("txt-scientific", "txt", b"-2.5e-1", -0.25, -0.25),
        FileCase("txt-negative-zero", "txt", b"-0.0", -0.0, -0.0),
        FileCase("txt-unscored", "txt", b"-1.0", -1.0, -1.0),
        FileCase("txt-nan", "txt", b"NaN", None, _NAN),
        FileCase("txt-infinity", "txt", b"Inf", None, _INFINITY),
        FileCase("txt-negative-infinity", "txt", b"-Inf", None, -_INFINITY),
        FileCase("txt-bool", "txt", b"true", None, error="verifier/reward.txt: unparsable"),
        FileCase("txt-list", "txt", b"[0.5]", None, error="verifier/reward.txt: unparsable"),
        FileCase("txt-bom", "txt", b"\xef\xbb\xbf0.5", None, error="verifier/reward.txt: unparsable"),
        FileCase("txt-empty", "txt", b"", None, error="verifier/reward.txt: unparsable"),
        FileCase("txt-truncated", "txt", b"5e", None, error="verifier/reward.txt: unparsable"),
        FileCase("txt-binary", "txt", b"0.5\x00\xff", None, error="verifier/reward.txt: unparsable"),
        FileCase("txt-oversized", "txt", oversized + b"0.75\r\n", 0.75, 0.75),
    ]
    for index in range(rng.randrange(5, 9)):
        kind = rng.choice(("json", "txt"))
        value = rng.choice((0.0, -0.0, 0.5, 1.0))
        gap = rng.choice(("", " ", "\r\n\t"))
        body = f'{{"reward":{value!r}}}' if kind == "json" else repr(value)
        cases.append(FileCase(f"random-{kind}-{index}", kind, f"{gap}{body}{gap}".encode(), value, value))
    cases.extend((FileCase("json-escaping-symlink", "json", b"", None, escaping=True), FileCase("txt-escaping-symlink", "txt", b"", None, escaping=True)))
    return cases


def _same_value(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, float) and isinstance(right, float):
        if math.isnan(left) or math.isnan(right):
            return math.isnan(left) and math.isnan(right)
        if left == 0 and right == 0:
            return math.copysign(1.0, left) == math.copysign(1.0, right)
    return bool(left == right)


def _write_file_case(root: Path, case: FileCase) -> tuple[Path, Path, Path | None]:
    directory = root / "files" / case.name
    verifier = directory / "verifier"
    verifier.mkdir(parents=True, exist_ok=True)
    _write_json(directory / "result.json", {"task_name": "simulation-task", "trial_name": case.name})
    reward_path = verifier / f"reward.{case.kind}"
    canary = None
    if case.escaping:
        canary = root / "files" / f"{case.name}-outside"
        canary.write_bytes(b'{"reward":1.0}' if case.kind == "json" else b"1.0\n")
        reward_path.symlink_to(canary)
        assert not canary.resolve().is_relative_to(directory.resolve())
    else:
        reward_path.write_bytes(case.payload)
    return directory, reward_path, canary


def _file_state(result_path: Path, reward_path: Path, canary: Path | None) -> tuple[Any, ...]:
    linked = reward_path.is_symlink()
    reward_state: Any = str(reward_path.readlink()) if linked else reward_path.read_bytes()
    return result_path.read_bytes(), linked, reward_state, canary.read_bytes() if canary else None


class RewardSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        self.sim = sim
        self.root = root

    def run(self) -> None:
        shapes = _shapes(self.sim.rng)
        cases = _file_cases(self.sim.rng)
        assert len(shapes) >= len(_SOURCES)
        self.sim.begin("reward-readers", shapes=len(shapes), files=len(cases))
        for shape in shapes:
            self._check(shape, _write(self.root, shape), _expected(shape))
        escaping_ok = True
        for case in cases:
            checked = self._check_file(case)
            escaping_ok = checked and escaping_ok
        self.sim.require(escaping_ok, "reward_files_reject_escaping_symlink")
        self._check_job_validity()

    def _check_job_validity(self) -> None:
        cases = [(mixed, inflated) for mixed in (True, False) for inflated in (True, False)]
        Random(self.sim.seed).shuffle(cases)
        for step, (mixed, inflated) in enumerate(cases):
            sim = self.sim
            sim.note(reward_validity_step=step, mixed=mixed, inflated=inflated)
            root = self.root / f"job-{step}"
            trials = {"invalid": (False, "ApiError", {"reward": 1, "side": 0.5})}
            if mixed:
                trials.update(timeout=(True, "AgentTimeoutError", {"reward": 0}), legacy=(None, None, {"reward": 1}))
            for name, (valid, error, rewards) in trials.items():
                directory = root / name
                (directory / "verifier").mkdir(parents=True)
                seat = {"seat": "worker", "under_test": True, "exception_info": {"exception_type": error} if error else None}
                trial: dict[str, Any] = {
                    "task_name": "simulation", "trial_name": name, "config": {"participants": [{"seat": "worker"}]},
                    "seat_results": [seat], "verifier_result": {"rewards": rewards},
                }
                if valid is not None:
                    trial["reward_valid"] = valid
                _write_json(directory / "result.json", trial)
                _write_json(directory / "verifier" / "reward.json", rewards)
            buckets = {"reward": {"0": ["timeout"], "1": ["legacy"]}} if mixed else {}
            if inflated:
                buckets.setdefault("reward", {}).setdefault("1", []).append("invalid")
                buckets["side"] = {"0.5": ["invalid"]}
            stats = {"evals": {"agent": {"n_trials": len(trials) - int(not inflated), "reward_stats": buckets}}}
            _write_json(root / "result.json", {"n_total_trials": len(trials), "stats": stats, "finished_at": sim.runtime.now().isoformat()})
            raw = root / "invalid" / "result.json"
            file = root / "invalid" / "verifier" / "reward.json"
            before = _file_state(raw, file, None)
            report = job_verify.verify_job(root)
            sim.require(report.trials_indexed == len(trials), "reward_invalid_trial_stays_indexed")
            sim.require(report.verdict == ("block" if inflated else "pass"), "reward_invalid_excluded_from_job_stats")
            codes = {(f.code, f.trial) for f in report.findings}
            sim.require(("reward_excluded_invalid", "invalid") in codes, "reward_invalid_exclusion_visible")
            sim.require(("pass_at_k_empty", None) not in codes, "reward_invalid_does_not_change_dimensions")
            sim.require((("job_stats_reward_desync", None) in codes) == inflated, "reward_invalid_stats_membership")
            if mixed:
                sim.require(("seat_exception_beside_reward", "timeout") in codes, "reward_valid_timeout_visible")
            sim.require(_file_state(raw, file, None) == before, "reward_invalid_preserves_raw_files")
            _write_json(file, {"reward": 0})
            sim.require(
                any(f.code == "reward_mismatch_result_vs_file" for f in job_verify.verify_job(root).findings),
                "reward_invalid_still_checks_raw_consistency",
            )

    def _check(self, shape: Shape, directory: Path, expected: Expectation) -> None:
        sim = self.sim
        original = repr(shape.value)
        probe_value, probe_scored, _ = probe03.read_reward(directory)
        rewards = results.load_trial(directory).rewards
        observation = regrade.read_reward_observation(directory)
        assessment = reward_report.assess(directory)
        problem = None if shape.value is _ABSENT else job_verify._reward_value_problem(shape.value)
        sim.require(repr(shape.value) == original, "reward_readers_input_immutable")
        sim.require(
            probe_value == expected.probe_value and probe_scored == expected.probe_scored,
            "reward_readers_probe03_contract",
        )
        sim.require(
            rewards.get("reward") == expected.results_value,
            "reward_readers_results_contract",
        )
        if expected.regrade_value is None:
            sim.require(observation is None, "reward_readers_regrade_contract")
        else:
            sim.require(
                observation is not None
                and observation.rewards == {"reward": expected.regrade_value},
                "reward_readers_regrade_contract",
            )
        sim.require(problem == expected.verify_problem, "reward_readers_job_verify_contract")
        self._check_assess(shape, assessment, expected)
        dropped = (
            rewards.get("reward") is None
            and observation is None
            and not probe_scored
        )
        if expected.probe_value is None:
            sim.require(probe_value is None and dropped, "reward_readers_unmeasured_never_zero")
        if shape.name == "result-unscored-sentinel":
            sim.require(
                rewards.get("reward") == -1.0
                and observation is not None
                and observation.rewards == {"reward": -1.0}
                and probe_value == -1.0
                and not probe_scored
                and problem == "reward_unscored_sentinel"
                and assessment is None,
                "reward_readers_unscored_sentinel_split",
            )

    def _check_file(self, case: FileCase) -> bool:
        directory, reward_path, canary = _write_file_case(self.root, case)
        result_path = directory / "result.json"
        before = _file_state(result_path, reward_path, canary)
        value, scored, _ = probe03.read_reward(directory)
        rewards = results.load_trial(directory).rewards
        observation = regrade.read_reward_observation(directory)
        assessment = reward_report.assess(directory)
        file_rewards, file_error = job_verify._verifier_file_rewards(directory)
        sim = self.sim
        sim.require(_file_state(result_path, reward_path, canary) == before, "reward_files_input_immutable")
        sim.require(not rewards and observation is None and assessment is None, "reward_files_result_unmeasured")
        if case.escaping:
            return (
                value is None
                and not scored
                and file_rewards is None
                and file_error is not None
                and reward_report.reward_file(directory) is None
            )
        expected_scored = case.reward is not None and case.reward != -1
        sim.require(
            _same_value(value, case.reward) and scored == expected_scored,
            "reward_files_probe03_contract",
        )
        sim.require(file_error == case.error, "reward_files_job_verify_error_contract")
        if case.file_value is _ABSENT:
            sim.require(file_rewards is None, "reward_files_job_verify_unmeasured")
        else:
            sim.require(
                file_rewards is not None
                and set(file_rewards) == {"reward"}
                and _same_value(file_rewards["reward"], case.file_value),
                "reward_files_job_verify_value_contract",
            )
        if case.reward is None:
            sim.require(value is None and not scored, "reward_files_unmeasured_never_zero")
        return True

    def _check_assess(
        self, shape: Shape, assessment: dict[str, Any] | None, expected: Expectation
    ) -> None:
        sim = self.sim
        if expected.assess_kind == "none":
            sim.require(assessment is None, "reward_readers_reward_report_contract")
            return
        if expected.assess_kind == "orphan":
            sim.require(
                assessment is not None
                and assessment.get("orphan") is True
                and assessment.get("reward") is None
                and assessment.get("reward_txt") == _finite(shape.value),
                "reward_readers_reward_report_contract",
            )
            return
        assert expected.assess_kind == "record"
        sim.require(
            assessment is not None and assessment.get("reward") == expected.assess_reward,
            "reward_readers_reward_report_contract",
        )

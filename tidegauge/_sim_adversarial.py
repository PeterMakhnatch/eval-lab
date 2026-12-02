from __future__ import annotations

import json
import math
import shutil
from collections.abc import Callable
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.agent_system import read_system
from tidegauge.load import load_arm
from tidegauge.model import Counting
from tidegauge.reliability import arm_reliability, compare_reliability
from tidegauge.sim_fixture import write_job

Require = Callable[[str, str, bool, str], None]
Report = Callable[..., dict[str, Any] | None]

_TARGETS = ("agent/worker/trajectory.json", "system/chat/messages.jsonl", "result.json")
_BAD_KINDS = ("bool", "nan", "inf", "negative", "missing")
_USAGE_KEYS = ("total_prompt_tokens", "total_cached_tokens", "total_completion_tokens", "total_cost_usd")
_ROLES = ("solo", "indep", "team")
_CLEAN_REWARDS = ((0.0, 1.0), (1.0, 1.0), (1.0, 1.0))


def _require(require: Require, step: str, invariant: str, holds: bool, detail: Any = "") -> None:
    require(step, invariant, holds, str(detail))


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _bad_value(kind: str) -> Any:
    assert kind in _BAD_KINDS[:-1]
    return {"bool": True, "nan": float("nan"), "inf": float("inf"), "negative": -0.25}[kind]


def _totals(kind: str) -> dict[str, Any]:
    if not kind:
        return dict(zip(_USAGE_KEYS, (100, 20, 10, 0.01), strict=True))
    if kind == "missing":
        return dict.fromkeys(_USAGE_KEYS)
    value = -7 if kind == "negative" else _bad_value(kind)
    return dict.fromkeys(_USAGE_KEYS, value)


def _trajectory(path: Path, steps: Any, totals: dict[str, Any] | None = None) -> None:
    agent = {"name": "adversarial-agent", "version": "1", "model_name": "sim/model"}
    _write_json(path, {"schema_version": "ATIF-v1.6", "agent": agent, "steps": steps, "final_metrics": totals or {}})


def _root_steps() -> list[dict[str, Any]]:
    ref = {"trajectory_path": "worker/trajectory.json", "trajectory_id": "worker"}
    observation = {"results": [{"subagent_trajectory_ref": [ref]}]}
    return [{"step_id": 1, "source": "user", "observation": observation}]


def _agent_steps() -> list[dict[str, Any]]:
    metrics = {"prompt_tokens": 100, "cached_tokens": 20, "completion_tokens": 10, "cost_usd": 0.01}
    return [
        {"step_id": 1, "source": "user", "timestamp": "2026-03-04T10:00:00Z"},
        {"step_id": 2, "source": "agent", "timestamp": "2026-03-04T10:00:01Z", "metrics": metrics},
    ]


def _system_trial(path: Path, task: str, reward: float = 1.0, kind: str = "") -> None:
    assert kind in ("", *_BAD_KINDS)
    path.mkdir(parents=True)
    bad = bool(kind)
    _trajectory(path / "agent" / "trajectory.json", _root_steps())
    _trajectory(path / "agent" / "worker" / "trajectory.json", [] if bad else _agent_steps(), _totals(kind))
    service = {"source_id": "m1", "user": "worker", "ts": "2026-03-04T10:00:02Z"}
    target = path / "system" / "chat" / "messages.jsonl"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(service) + "\n", encoding="utf-8")
    info = {"name": "adversarial-agent", "version": "1", "model_info": {"name": "sim/model"}}
    result: dict[str, Any] = {
        "trial_name": path.name,
        "task_name": task,
        "task_id": {"path": task},
        "config": {"task": {"path": task}, "agent": {"name": "AgentSystem"}},
        "system_info": {"name": "adversarial", "version": "1", "entry": "worker", "agents": {"worker": info}},
        "system_result": {"agents": {}, "ended_by": "worker", "extra": {}},
        "started_at": "2026-03-04T10:00:00Z",
        "finished_at": "2026-03-04T10:00:03Z",
    }
    if kind != "missing":
        result["verifier_result"] = {"rewards": {"reward": _bad_value(kind) if bad else reward}}
    _write_json(path / "result.json", result)


def _only_seat(report: dict[str, Any] | None) -> dict[str, Any]:
    seats = report.get("seats", []) if report else []
    return seats[0] if len(seats) == 1 else {}


def _contained(relative: str, report: dict[str, Any] | None, arm: Any) -> bool:
    if relative == "result.json":
        return not arm.trials
    if relative.startswith("system/"):
        return report is not None and not report["events"]
    seat = _only_seat(report)
    return seat.get("trajectory") in ("unreadable", "no-call-metrics") and seat.get("calls") in (None, 0)


def _containment(seed: int, root: Path, clean: Path, require: Require) -> None:
    index = seed % len(_TARGETS)
    relative = _TARGETS[index]
    mode = ("symlink", "directory")[(seed // len(_TARGETS)) % 2]
    case = root / f"{mode}-{index}"
    shutil.copytree(clean, case)
    target = case / relative
    payload = target.read_bytes()
    target.unlink()
    if mode == "symlink":
        outside = root / f"outside-{index}"
        outside.write_bytes(payload)
        target.symlink_to(outside)
    else:
        target.mkdir()
    report, arm = read_system(case), load_arm(case)
    step = f"adversarial/containment/{mode}/{index}"
    _require(require, step, "artifact-cannot-escape-or-change-measurement", _contained(relative, report, arm), report)
    problems = {row["path"] for row in report["problems"]} if report else set()
    _require(require, step, "symlink-has-a-relative-diagnostic", mode != "symlink" or relative in problems, problems)


def _malformed(seed: int, root: Path, clean: Path, require: Require) -> None:
    payloads = {"utf8": b"\xff", "truncated": b'{"schema_version":', "root": b"[]"}
    cases: list[tuple[str, str, Any]] = [(relative, kind, payload) for relative in _TARGETS for kind, payload in payloads.items()]
    cases += [(_TARGETS[0], "steps-scalar", 7), (_TARGETS[0], "step-scalar", [7])]
    index = seed % len(cases)
    relative, kind, payload = cases[index]
    case = root / f"malformed-{index}"
    shutil.copytree(clean, case)
    target = case / relative
    if isinstance(payload, bytes):
        target.write_bytes(payload)
    else:
        _write_json(target, {"schema_version": "ATIF-v1.6", "steps": payload})
    report, arm = read_system(case), load_arm(case)
    step = f"adversarial/malformed/{kind}/{index}"
    _require(require, step, "malformed-artifact-yields-no-fabricated-content", _contained(relative, report, arm), report)
    diagnosed = bool(report and report["problems"])
    _require(require, step, "broken-encoding-and-json-are-diagnosed", kind in ("root", "steps-scalar", "step-scalar") or diagnosed)


def _numeric_fixture(seed: int, root: Path, rng: Random) -> tuple[list[Path], list[Path], Path, list[str]]:
    root.mkdir()
    first = seed % len(_BAD_KINDS)
    second = (first + 1 + (seed // len(_BAD_KINDS)) % (len(_BAD_KINDS) - 1)) % len(_BAD_KINDS)
    kinds = [_BAD_KINDS[first], _BAD_KINDS[second]]
    rng.shuffle(kinds)
    paths, bad_paths = [], []
    for role, rewards in zip(_ROLES, _CLEAN_REWARDS, strict=True):
        path = root / role
        write_job(path, 2 + len(kinds))
        for index, reward in enumerate(rewards):
            _system_trial(path / f"clean__{index:03d}", "clean", reward)
        for kind in kinds:
            bad = path / f"{kind}__000"
            _system_trial(bad, kind, kind=kind)
            bad_paths.append(bad)
        paths.append(path)
    empty = root / "empty"
    write_job(empty, len(kinds))
    for kind in kinds:
        _system_trial(empty / f"{kind}__000", kind, kind=kind)
    return paths, bad_paths, empty, kinds


def _check_loaded(paths: list[Path], bad_paths: list[Path], empty: Path, bad_count: int, require: Require) -> None:
    for path in (*paths, empty):
        arm = load_arm(path)
        expected = 2 + bad_count if path != empty else bad_count
        _require(require, f"adversarial/load/{path.name}", "all-trials-load-without-problems", len(arm.trials) == expected and not arm.problems, arm.problems)
        for trial in arm.trials:
            if trial.task == "clean":
                continue
            usage = (trial.tokens_in, trial.tokens_cache, trial.tokens_out, trial.cost_usd)
            honest = trial.reward is None and not trial.valid and trial.rewards == {} and usage == (None, None, None, None)
            _require(require, f"adversarial/load/{trial.task}", "bad-reward-and-usage-stay-unmeasured", honest, trial)
    for path in bad_paths:
        report = read_system(path)
        seat = _only_seat(report)
        usage = tuple(seat.get(key) for key in ("tokens_in", "tokens_cache", "tokens_out", "cost_usd"))
        _require(require, f"adversarial/read-system/{path.parent.name}/{path.name}", "bad-atif-usage-stays-unmeasured", usage == (None, None, None, None), seat)
    empty_arm = load_arm(empty)
    summary = arm_reliability(empty_arm, (1, 2), Counting.VALID)
    paired = compare_reliability(empty_arm, empty_arm, (1, 2), Counting.VALID)
    empty_at = all(value is None for value in summary["pass_at_k"].values()) and all(value is None for value in summary["pass_pow_k"].values())
    empty_pair = all(row["delta"] is None for measure in ("pass_at_k", "pass_pow_k") for row in paired[measure].values())
    _require(require, "adversarial/reliability/empty", "pass-at-k-and-pass-pow-k-have-no-forged-estimate", empty_at and empty_pair and summary["trials"] == 0, summary)


def _score_report(paths: list[Path], empty: Path, report_fn: Report, require: Require) -> None:
    report = report_fn("adversarial/score", "score", [*paths, empty], options=("--trials", "valid", "--pass-k", "1,2"))
    _require(require, "adversarial/score", "report-produced", report is not None)
    if report is None:
        return
    expected = {"solo": 0.5, "indep": 1.0, "team": 1.0, "empty": None}
    rows = {row["name"]: row for row in report["arms"]}
    reliability = {row["name"]: row for row in report["reliability"]}
    for name, wanted in expected.items():
        row, rel = rows[name], reliability[name]
        score_ok = row["score"] is None if wanted is None else math.isclose(row["score"], wanted)
        counted = (row["tasks"], row["trials"]) == ((0, 0) if wanted is None else (1, 2))
        _require(require, f"adversarial/score/{name}", "only-clean-rewards-are-measured", score_ok and counted, row)
        if wanted is None:
            honest = all(value is None for measure in ("pass_at_k", "pass_pow_k") for value in rel[measure].values())
            _require(require, "adversarial/score/empty-reliability", "unmeasured-curves-are-null", honest, rel)
        else:
            at2, pow2 = rel["pass_at_k"]["2"], rel["pass_pow_k"]["2"]
            curves_ok = math.isclose(rel["pass_at_k"]["1"], wanted) and math.isclose(at2, 1.0) and math.isclose(pow2, 0.0 if name == "solo" else 1.0)
            _require(require, f"adversarial/score/{name}-reliability", "pass-curves-use-only-clean-trials", curves_ok, rel)


def _compare_report(paths: list[Path], report_fn: Report, require: Require) -> None:
    report = report_fn("adversarial/compare", "compare", [paths[0], paths[2]], options=("--trials", "valid", "--pass-k", "1,2"))
    _require(require, "adversarial/compare", "report-produced", report is not None)
    if report is None:
        return
    honest = report["shared_tasks"] == 1 and set(report["task_differences"]) == {"clean"}
    honest = honest and math.isclose(report["score_baseline"], 0.5) and math.isclose(report["score_candidate"], 1.0)
    _require(require, "adversarial/compare", "unmeasured-tasks-do-not-enter-pairing", honest, report["task_differences"])
    reliability = report["reliability"]
    at, power = reliability["pass_at_k"]["2"], reliability["pass_pow_k"]["2"]
    curves_ok = at == {"base": 1.0, "candidate": 1.0, "delta": 0.0} and power == {"base": 0.0, "candidate": 1.0, "delta": 1.0}
    _require(require, "adversarial/compare/reliability", "paired-pass-curves-use-only-clean-trials", curves_ok, reliability)


def _decompose_report(paths: list[Path], kinds: list[str], report_fn: Report, require: Require) -> None:
    report = report_fn("adversarial/decompose", "decompose", paths, options=("--trials", "valid"))
    _require(require, "adversarial/decompose", "report-produced", report is not None)
    if report is None:
        return
    dropped = set(report["dropped_tasks"]) == set(kinds)
    dropped = dropped and all(set(names) == set(_ROLES) for names in report["dropped_tasks"].values())
    scores = [row["score"] for row in report["arms"]]
    counted = all((row["tasks"], row["trials"]) == (1, 2) for row in report["arms"])
    effects = report["effects"]
    identity = math.isclose(effects["headcount"]["difference"], 0.5) and math.isclose(effects["coordination"]["difference"], 0.0)
    identity = identity and math.isclose(effects["total"]["difference"], 0.5)
    _require(require, "adversarial/decompose", "only-shared-clean-task-is-decomposed", report["shared_tasks"] == 1 and dropped and counted and scores == [0.5, 1.0, 1.0] and identity, report["dropped_tasks"])


def run_checks(seed: int, root: Path, report_fn: Report, require_fn: Require) -> None:
    assert 0 <= seed < 2**64 and root.is_dir()
    rng = Random(f"{seed}:adversarial")
    home = root / "adversarial"
    home.mkdir()
    clean = home / "clean"
    _system_trial(clean, "clean")
    _containment(seed, home / "containment", clean, require_fn)
    _malformed(seed, home / "malformed", clean, require_fn)
    paths, bad_paths, empty, kinds = _numeric_fixture(seed, home / "numeric", rng)
    _check_loaded(paths, bad_paths, empty, len(kinds), require_fn)
    _score_report(paths, empty, report_fn, require_fn)
    _compare_report(paths, report_fn, require_fn)
    _decompose_report(paths, kinds, report_fn, require_fn)

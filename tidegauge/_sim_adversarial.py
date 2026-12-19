from __future__ import annotations

import json
import math
import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from tidegauge import _sim_atif_v2, _sim_cooperbench, _sim_delm, _sim_handoff_debt, _sim_pluribus
from tidegauge._sim_cancel import run_checks as cancel_checks
from tidegauge._sim_roster import run_checks as roster_checks
from tidegauge.agent_system import read_system
from tidegauge.cli import main as tidegauge_main
from tidegauge.commands.score import arm_report
from tidegauge.load import load_arm
from tidegauge.model import Arm, Counting, Trial
from tidegauge.reliability import arm_reliability, compare_reliability
from tidegauge.sim_fixture import write_job

Require = Callable[[str, str, bool, str], None]
Report = Callable[..., dict[str, Any] | None]
Output = tuple[int, str, str]

_TARGETS = ("agent/worker/trajectory.json", "system/chat/messages.jsonl", "result.json")
_BAD_KINDS = ("true", "false", "nan", "inf", "neg-inf", "negative", "omitted", "null")
_RECORD_KEYS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd")
_MEASURES = ("pass_at_k", "pass_pow_k")
_USAGE_KEYS = ("total_prompt_tokens", "total_cached_tokens", "total_completion_tokens", "total_cost_usd")
_ROLES = ("solo", "indep", "team")
_CLEAN_REWARDS = ((0.0, 1.0), (1.0, 1.0), (1.0, 1.0))


def _require(require: Require, step: str, invariant: str, holds: bool, detail: Any = "") -> None:
    require(step, invariant, holds, "" if holds else str(detail))


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _bad_value(kind: str) -> Any:
    return {
        "true": True, "false": False, "nan": math.nan, "inf": math.inf,
        "neg-inf": -math.inf, "negative": -0.25, "null": None,
    }[kind]


def _totals(kind: str, keys: tuple[str, ...] = _USAGE_KEYS) -> dict[str, Any]:
    if not kind:
        return dict(zip(keys, (100, 20, 10, 0.01), strict=True))
    if kind == "omitted":
        return {}
    return dict.fromkeys(keys, -7 if kind == "negative" else _bad_value(kind))


def _trajectory(path: Path, steps: Any, totals: dict[str, Any] | None = None) -> None:
    agent = {"name": "adversarial-agent", "version": "1", "model_name": "sim/model"}
    _write_json(path, {"schema_version": "ATIF-v1.6", "agent": agent, "steps": steps, "final_metrics": totals or {}})


def _root_steps(target: str = "worker/trajectory.json", seat: str = "worker") -> list[dict[str, Any]]:
    ref = {"trajectory_path": target, "trajectory_id": seat}
    observation = {"results": [{"subagent_trajectory_ref": [ref]}]}
    return [{"step_id": 1, "source": "user", "observation": observation}]


def _agent_steps() -> list[dict[str, Any]]:
    metrics = {"prompt_tokens": 100, "cached_tokens": 20, "completion_tokens": 10, "cost_usd": 0.01}
    return [
        {"step_id": 1, "source": "user", "timestamp": "2026-03-04T10:00:00Z"},
        {"step_id": 2, "source": "agent", "timestamp": "2026-03-04T10:00:01Z", "metrics": metrics},
    ]


def _system_trial(path: Path, task: str, reward: float = 1.0, kind: str = "", record_usage: bool = False) -> None:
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
    if record_usage:
        result["system_result"]["agents"]["worker"] = {"agent_id": "worker", "usage": _totals(kind, _RECORD_KEYS)}
    if kind != "omitted":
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


def _cli_outputs(command: str, paths: list[Path], options: tuple[str, ...] = ()) -> tuple[Output, Output]:
    args = [command, *map(str, paths), *options]

    def capture(flags: tuple[str, ...]) -> Output:
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = tidegauge_main([*args, *flags])
        return status, stdout.getvalue(), stderr.getvalue()

    return capture(()), capture(("--json",))


def _canary_control(control: Path, clean: Path, relative: str, marker: str) -> Path:
    shutil.copytree(clean, control)
    target = control / relative
    data = json.loads(target.read_bytes())
    if relative == "result.json":
        data["source"] = data["system_info"]["name"] = marker
        data["verifier_result"]["rewards"]["reward"] = 0.25
    elif relative == _TARGETS[0]:
        data["agent"]["version"] = marker
        data["final_metrics"]["total_cost_usd"] = 0.25
        result = json.loads((control / "result.json").read_bytes())
        del result["system_info"]["agents"]["worker"]["version"]
        _write_json(control / "result.json", result)
    else:
        data["source_id"] = marker
    _write_json(target, data)
    return target


def _redirect_subject(case: Path, target: Path, outside: Path, mode: str) -> None:
    result_path = case / "result.json"
    result = json.loads(result_path.read_bytes())
    result["finished_at"] = "2026-03-04T10:00:04Z"
    del result["system_info"]["agents"]["worker"]["version"]
    _write_json(result_path, result)
    _write_json(case / "config.json", {**result["config"], "trial_name": case.name})
    if mode in ("explicit", "absolute"):
        ref = str(outside) if mode == "absolute" else os.path.relpath(outside, case)
        result["system_result"]["agents"] = {"entry": {"agent_id": "worker", "trajectory_path": ref}}
        _write_json(result_path, result)
    elif mode == "nested":
        result["system_info"]["agents"]["leaf"] = result["system_info"]["agents"]["worker"]
        _write_json(result_path, result)
        steps = _agent_steps() + _root_steps(os.path.relpath(outside, target.parent), "leaf")
        steps[-1]["step_id"] = 3
        _trajectory(target, steps, _totals(""))
    else:
        target.unlink()
        if mode == "directory":
            target.mkdir()
        elif mode == "broken":
            target.symlink_to(outside.with_name("absent"))
        else:
            assert mode == "symlink"
            target.symlink_to(outside)


def _canary_cli(step: str, arms: list[Path], relative: str, mode: str, marker: str, require: Require) -> None:
    cost = relative == _TARGETS[0]
    metric, expected = ("cost_usd", 0.01) if cost else ("reward", 1.0)
    for command, paths in (("audit", arms[-1:]), ("compare", arms[::2]), ("decompose", arms)):
        options = ("--notes",) if command == "audit" else ("--metric", metric)
        outputs = _cli_outputs(command, paths, options)
        status = int(command == "audit" and not (relative == _TARGETS[1] and mode == "directory"))
        for form, (rc, stdout, stderr) in zip(("text", "json"), outputs, strict=True):
            _require(require, f"{step}/{command}/{form}", "blocked-data-not-in-output", marker not in stdout + stderr)
            _require(require, f"{step}/{command}/{form}", "report-produced", rc == status and bool(stdout.strip()), (rc, stderr))
        report = json.loads(outputs[1][1])
        if command == "audit":
            row = report["arms"][0]
            correct = row["trials"] == row["valid"] == (1 if relative == "result.json" else 2)
        elif command == "compare":
            correct = report["shared_tasks"] == 1 and report["score_candidate"] == expected and report["difference"] == 0.0
        else:
            row = report["arms"][-1]
            correct = row["tasks"] == 1 and row["score"] == expected and row["trials"] == (2 if relative == _TARGETS[1] else 1)
        _require(require, f"{step}/{command}", "only-local-measurements-count", correct)


def _containment(seed: int, root: Path, clean: Path, require: Require) -> None:
    cases = [(path, mode) for path in _TARGETS for mode in ("symlink", "broken", "directory")]
    cases.extend((_TARGETS[0], mode) for mode in ("explicit", "nested", "absolute"))
    relative, mode = cases[seed % len(cases)]
    marker = f"synthetic-evidence-{seed:016x}"
    control = root / "outside"
    outside = _canary_control(control, clean, relative, marker)
    step = f"adversarial/containment/{relative}/{mode}"
    control_arm, control_report = load_arm(control), read_system(control)
    _require(require, step, "same-payload-is-observable-when-local",
             marker in json.dumps(control_report) and (relative == _TARGETS[1] or marker in repr(control_arm)))
    arm_root = root / "fault"
    anchor, case = arm_root / "anchor", arm_root / "subject"
    _system_trial(anchor, "clean")
    shutil.copytree(clean, case)
    _redirect_subject(case, case / relative, outside, mode)
    report, arm = read_system(case) or {}, load_arm(case)
    _require(require, step, "outside-marker-absent-from-readers",
             marker not in json.dumps(report) and marker not in json.dumps(asdict(arm), default=str))
    if relative == _TARGETS[0]:
        seats = {row["seat"]: row for row in report.get("seats", [])}
        blocked = seats.get("leaf" if mode == "nested" else "worker", {})
        loss = blocked.get("trajectory") == "unreadable" and blocked.get("calls") is None and blocked.get("cost_usd") is None
        loss = loss and len(arm.trials) == 1 and arm.trials[0].reward == 1.0 and arm.trials[0].cost_usd is None
        if mode == "nested":
            loss = loss and seats["worker"]["calls"] == 1 and seats["worker"]["cost_usd"] == 0.01
    elif relative == "result.json":
        loss = not arm.trials and bool(arm.problems)
    else:
        loss = report.get("events") == [] and len(arm.trials) == 1 and arm.trials[0].cost_usd == 0.01
    _require(require, step, "blocked-artifact-does-not-contribute-a-measurement", loss)
    expected = outside.name if mode in ("explicit", "nested", "absolute") else relative
    problems = {row["path"] for row in report.get("problems", [])}
    _require(require, step, "diagnostic-is-local", problems == (set() if relative == _TARGETS[1] and mode == "directory" else {expected}), problems)
    _canary_cli(step, [clean, anchor, arm_root], relative, mode, marker, require)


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
            _system_trial(bad, kind, kind=kind, record_usage=role == "indep")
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
        _require(require, f"adversarial/read-system/{path.parent.name}/{path.name}", "bad-usage-stays-unmeasured",
                 bool(seat) and usage == (None, None, None, None), seat)
    vacant = empty.with_name("no-trials")
    vacant.mkdir()
    for path, expected in ((empty, bad_count), (vacant, 0)):
        arm = load_arm(path)
        summary = arm_reliability(arm, (1, 2), Counting.VALID)
        paired = compare_reliability(arm, arm, (1, 2), Counting.VALID)
        score = arm_report(arm, "reward", Counting.VALID, 0.95)
        empty_curve = all(summary[m][k] is None for m in _MEASURES for k in ("1", "2"))
        null_pair = {"base": None, "candidate": None, "delta": None}
        empty_pair = all(paired[m][k] == null_pair for m in _MEASURES for k in ("1", "2"))
        step = f"adversarial/no-measurement/{path.name}"
        _require(require, step, "no-reward-or-reliability-estimate", empty_curve and empty_pair
                 and score["score"] is None and score["tasks"] == score["trials"] == summary["trials"] == 0, score)
        _require(require, step, "raw-trial-count-is-preserved", len(arm.trials) == expected and not arm.problems)


def _price_check(seed: int, case: Path, require: Require) -> None:
    source = ("atif-call", "record", "atif-final")[seed % 3]
    kind = ("omitted", "null", "zero")[seed // 3 % 3]
    _system_trial(case, "priced")
    steps = _agent_steps()
    known_cost = 0.0 if kind == "omitted" else 0.01
    steps[-1]["metrics"]["cost_usd"] = known_cost
    if source == "atif-call":
        other = _agent_steps()[-1]
        other["step_id"] = 3
        usage = other["metrics"]
        usage["cost_usd"] = 0.0 if kind == "zero" else None
        if kind == "omitted":
            del usage["cost_usd"]
        _trajectory(case / _TARGETS[0], [*steps, other])
    else:
        result = json.loads((case / "result.json").read_bytes())
        first: dict[str, Any] = {"agent_id": "worker", "usage": {**_totals("", _RECORD_KEYS), "cost_usd": known_cost}}
        second: dict[str, Any] = {"agent_id": "worker", "trajectory_path": _TARGETS[0]}
        keys = _RECORD_KEYS if source == "record" else _USAGE_KEYS
        usage = _totals("", keys)
        usage[keys[-1]] = 0.0 if kind == "zero" else None
        if kind == "omitted":
            del usage[keys[-1]]
        if source == "record":
            second["usage"] = usage
        else:
            _trajectory(case / _TARGETS[0], steps, usage)
        result["system_result"]["agents"] = {"first": first, "second": second}
        _write_json(case / "result.json", result)
    arm, report = load_arm(case), read_system(case)
    step = f"adversarial/price/{source}/{kind}"
    _require(require, step, "priced-fixture-loads", len(arm.trials) == 1 and not arm.problems
             and report is not None and not report["problems"], arm.problems)
    if len(arm.trials) != 1:
        return
    trial, seat = arm.trials[0], _only_seat(report)
    tokens = ("tokens_in", "tokens_cache", "tokens_out")
    _require(require, step, "partial-price-preserves-tokens-and-reward", trial.reward == 1.0 and trial.valid
             and tuple(getattr(trial, key) for key in tokens) == tuple(seat.get(key) for key in tokens) == (200, 40, 20))
    actual = trial.cost_usd, seat.get("cost_usd"), seat.get("usage_complete")
    cost = known_cost if kind == "zero" else None
    _require(require, step, "incomplete-price-is-not-an-exact-total", actual == (cost, cost, kind == "zero"), actual)
    if source != "atif-call":
        _require(require, step, "partial-price-is-identified", trial.partial_usage == (() if kind == "zero" else ("cost_usd",)), trial.partial_usage)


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


def _probability(value: Any) -> bool:
    return type(value) in (float, int) and 0.0 <= value <= 1.0


def _score_bounds(arm: Arm, require: Require) -> None:
    score = arm_report(arm, "reward", Counting.VALID, 0.95)
    for question in ("rerun", "tasks"):
        ci, se, mean = score[f"ci_{question}"], score[f"se_{question}"], score["score"]
        step = f"adversarial/stats/{arm.name}/{question}"
        _require(require, step, "finite-unit-standard-error", _probability(se), se)
        finite_ci = ci is not None and len(ci) == 2 and all(type(v) in (float, int) and math.isfinite(v) for v in ci)
        symmetric = finite_ci and ci[0] <= mean <= ci[1] and math.isclose(mean - ci[0], ci[1] - mean, rel_tol=1e-9, abs_tol=1e-12)
        _require(require, step, "binary-score-interval-contains-mean", _probability(mean) and symmetric, (mean, ci))


def _fixed_cohort(seed: int, template: Trial, require: Require) -> None:
    rng = Random(f"{seed}:fixed-cohort")
    n_tasks, attempts = 2 + seed % 9, rng.randint(3, 8)
    counts = [(0, attempts), (attempts - 1, 1)]
    for _ in range(n_tasks - 2):
        count = rng.randrange(attempts + 1)
        counts.append((count, count))
    rng.shuffle(counts)
    ks = tuple(range(1, attempts + 2))
    eligible = {str(k): n_tasks if k <= attempts else 0 for k in ks}
    arms, summaries = [], []
    for side, name in enumerate(("base", "candidate")):
        trials = []
        for task, pair in enumerate(counts):
            for index in range(attempts):
                reward = float(index < pair[side])
                trials.append(replace(template, task=str(task), trial_name=f"{task}__{index}", reward=reward, rewards={"reward": reward}))
        rng.shuffle(trials)
        arm = Arm(name, tuple(trials))
        arms.append(arm)
        _score_bounds(arm, require)
        rel = arm_reliability(arm, ks, Counting.VALID)
        summaries.append(rel)
        step = f"adversarial/fixed-cohort/{name}"
        _require(require, step, "eligibility-preserves-the-cohort", rel["eligible_tasks"] == eligible)
        at, power = rel["pass_at_k"], rel["pass_pow_k"]
        _require(require, step, "k-one-is-the-observed-pass-rate", at["1"] == power["1"]
                 and math.isclose(at["1"], sum(row[side] for row in counts) / len(trials)))
        for k in ks[:-1]:
            prev, key = str(max(k - 1, 1)), str(k)
            values = power[key], power[prev], at["1"], at[prev], at[key]
            _require(require, f"{step}/{key}", "all-k-decreases-and-any-k-increases-around-pass-rate",
                     all(map(_probability, values)) and all(a <= b for a, b in zip(values[:-1], values[1:], strict=True)), values)
        end = str(attempts)
        _require(require, step, "full-cohort-endpoints-count-unanimous-and-any-pass-tasks",
                 power[end] == sum(row[side] == attempts for row in counts) / n_tasks
                 and at[end] == sum(row[side] > 0 for row in counts) / n_tasks)
        _require(require, step, "insufficient-attempts-produce-null", at[str(ks[-1])] is power[str(ks[-1])] is None)
    forward = compare_reliability(arms[0], arms[1], ks, Counting.VALID)
    reverse = compare_reliability(arms[1], arms[0], ks, Counting.VALID)
    step = "adversarial/reliability/swap"
    _require(require, step, "swapping-preserves-eligibility", forward["eligible_tasks"] == reverse["eligible_tasks"] == eligible)
    for measure in _MEASURES:
        for k in map(str, ks):
            a, b = (row[measure][k] for row in summaries)
            delta = b - a if a is not None and b is not None else None
            expected = {"base": a, "candidate": b, "delta": delta}
            swapped = {"base": b, "candidate": a, "delta": None if delta is None else -delta}
            actual = forward[measure][k], reverse[measure][k]
            _require(require, f"{step}/{measure}/{k}", "exact-anti-symmetry", actual == (expected, swapped), actual)


class _OrderedEntries(Iterator[os.DirEntry[str]]):
    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self.entries = iter(entries)

    def __next__(self) -> os.DirEntry[str]:
        return next(self.entries)

    def __enter__(self) -> _OrderedEntries:
        return self

    def close(self) -> None:
        self.entries = iter([])

    def __exit__(self, *exc: object) -> None:
        self.close()


def _ordered_outputs(paths: list[Path], trial: Path, reverse: bool, require: Require) -> dict[str, Any]:
    scandir, iterdir = os.scandir, Path.iterdir

    def scan(path: str) -> _OrderedEntries:
        with scandir(path) as entries:
            return _OrderedEntries(sorted(entries, key=lambda entry: entry.name, reverse=reverse))

    def children(path: Path) -> Iterator[Path]:
        return iter(sorted(iterdir(path), reverse=reverse))

    outputs: dict[str, Any] = {}
    with patch.object(os, "scandir", scan), patch.object(Path, "iterdir", children):
        outputs["load_arm"] = json.dumps(asdict(load_arm(paths[0])), default=str, allow_nan=False)
        outputs["read_system"] = json.dumps(read_system(trial), allow_nan=False)
        for command in ("audit", "score", "compare", "decompose"):
            options = ("--pass-k", "1,2") if command in ("score", "compare") else ()
            text, encoded = _cli_outputs(command, paths[:2] if command == "compare" else paths, options)
            for label, value in (("text", text), ("json", encoded)):
                key = f"{command}/{label}"
                ok = value[0] in ((0, 1) if command == "audit" else (0,)) and bool(value[1])
                _require(require, f"adversarial/order/{key}", "report-produced", ok, value[2])
                outputs[key] = value
    return outputs


def _ordering(paths: list[Path], require: Require) -> None:
    trial = paths[0] / "clean__000"
    relative = "system/archive/messages.jsonl"
    target = trial / relative
    target.parent.mkdir()
    target.write_bytes(b'{"source_id":"first"}\n{"source_id":\n{"source_id":"last"}\n')
    report = read_system(trial) or {}
    events = [(r["line"], r["data"]["source_id"]) for r in report.get("events", []) if r["path"] == relative]
    problems = [(r["path"], r["line"]) for r in report.get("problems", [])]
    _require(require, "adversarial/mixed-jsonl", "only-torn-row-is-lost", events == [(1, "first"), (3, "last")]
             and problems == [(relative, 2)], (events, problems))
    forward = _ordered_outputs(paths, trial, False, require)
    reverse = _ordered_outputs(paths, trial, True, require)
    for label, output in forward.items():
        _require(require, f"adversarial/order/{label}", "opposite-directory-orders-produce-identical-bytes", output == reverse[label])


def _roster_evidence(seed: int, root: Path, require: Require) -> None:
    from tidegauge.sim_fixture import TrialSpec, write_trial

    step = "adversarial/seat-evidence"
    write_trial(root, TrialSpec("handoff", 0, 1.0, 2))
    path = root / "result.json"
    result = json.loads(path.read_bytes())
    omitted = Random(f"{seed}:omit").randrange(2)
    seat = result["seat_results"].pop(omitted)["seat"]
    result["config"]["participants"].pop(omitted)
    _write_json(path, result)
    agent = root / "seats" / seat / "agent"
    marker = agent / "trajectory.json"
    extra = root / "seats" / "helper" / "agent"
    extra.mkdir(parents=True)
    (extra / "oracle.txt").write_bytes(b"contribution")
    text, encoded = _cli_outputs("audit", [root], ("--strict",))
    rows = [f for f in json.loads(encoded[1])["findings"] if f["code"] == "unlisted-seat-logs"]
    matched = len(rows) == 1 and rows[0]["detail"]["unlisted_seats"] == sorted([seat, "helper"])
    _require(require, step, "detect-logs-outside-roster", matched and text[0] == encoded[0] == 1, rows)
    _require(require, step, "preserve-recorded-score", load_arm(root).trials[0].reward == 1.0)
    target = root.parent / "elsewhere"
    extra.rename(target)
    marker.unlink()
    extra.symlink_to(target, target_is_directory=True)
    marker.symlink_to(target / "oracle.txt")
    clean, report = _cli_outputs("audit", [root], ("--strict",))
    _require(require, step, "ignore-links-and-empty-directories", clean[0] == report[0] == 0, clean[1])


def run_checks(seed: int, root: Path, report_fn: Report, require_fn: Require) -> None:
    assert 0 <= seed < 2**64 and root.is_dir()
    rng = Random(f"{seed}:adversarial")
    home = root / "adversarial"
    home.mkdir()
    clean = home / "clean"
    _system_trial(clean, "clean")
    _containment(seed, home / "containment", clean, require_fn)
    _malformed(seed, home / "malformed", clean, require_fn)
    _price_check(seed, home / "price", require_fn)
    _fixed_cohort(seed, load_arm(clean).trials[0], require_fn)
    paths, bad_paths, empty, kinds = _numeric_fixture(seed, home / "numeric", rng)
    _check_loaded(paths, bad_paths, empty, len(kinds), require_fn)
    _score_report(paths, empty, report_fn, require_fn)
    _compare_report(paths, report_fn, require_fn)
    _decompose_report(paths, kinds, report_fn, require_fn)
    _ordering(paths, require_fn)
    _roster_evidence(seed, home / "roster", require_fn)
    _sim_cooperbench.run_checks(seed, home)
    _sim_delm.run_checks(seed, home)
    _sim_pluribus.run_checks(seed, home)
    _sim_handoff_debt.run_checks(seed, home)
    for n in _sim_atif_v2.SEEDS:
        _sim_atif_v2.run_checks(n, home / f"v2-{n}")
    cancel_checks(seed, home / "cancel", report_fn, require_fn)
    roster_checks(seed, home / "roster-checks", report_fn, require_fn)

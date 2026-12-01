from __future__ import annotations

import hashlib
import json
import math
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.agent_system import fields, read_system
from tidegauge.load import load_arm

Require = Callable[[str, str, bool, str], None]
Report = Callable[..., dict[str, Any] | None]
BASE = "2026-03-04T10:{:02d}:{:02d}Z"


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8")


def _atif(path: Path, prompts: list[int], refs: Sequence[str] = (), model: bool = True) -> None:
    steps: list[dict[str, Any]] = [{"step_id": 1, "source": "user", "timestamp": BASE.format(0, 0)}]
    for index, prompt in enumerate(prompts, 2):
        step: dict[str, Any] = {
            "step_id": index,
            "source": "agent",
            "timestamp": BASE.format(index - 1, 0),
            "llm_call_count": 1,
            "metrics": {
                "prompt_tokens": prompt,
                "cached_tokens": prompt // 5,
                "completion_tokens": prompt // 10,
                "cost_usd": prompt / 10000,
            },
        }
        if refs and index == 2:
            results = [{"subagent_trajectory_ref": [{"trajectory_path": ref}]} for ref in refs]
            step["observation"] = {"results": results}
        steps.append(step)
    agent = {"name": "atif-agent", "version": "1.0", "model_name": "sim/model"} if model else {}
    final = {
        "total_prompt_tokens": sum(prompts),
        "total_cached_tokens": sum(p // 5 for p in prompts),
        "total_completion_tokens": sum(p // 10 for p in prompts),
        "total_cost_usd": sum(p / 10000 for p in prompts),
    } if prompts else {}
    _write(path, {"schema_version": "ATIF-v1.6", "agent": agent, "steps": steps, "final_metrics": final})


def _record(name: str, usage: Sequence[int | float | None], complete: bool = True, model: bool = True) -> dict[str, Any]:
    info: dict[str, Any] = {"name": f"{name}-agent", "version": "2.3.4"}
    if model:
        info["model_info"] = {"name": "sim/model"}
    return {
        "agent_id": name,
        "info": info,
        "step": "solve",
        "sandbox": "local",
        "session_id": f"session-{name}",
        "mode": "agent" if model else "user",
        "status": "finished",
        "error": None,
        "usage": dict(zip(("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"), usage, strict=True)),
        "usage_complete": complete,
        "logs_dir": None,
        "started_at": BASE.format(0, 0),
        "finished_at": BASE.format(8, 0),
    }


def _trajectories(path: Path, legion: bool) -> None:
    if legion:
        names = ("root", "worker-a", "worker-b")
        prompts = ([50], [60], [70])
    else:
        names = ("root", "planner", "worker", "user")
        prompts = ([100, 110], [200, 210], [400], [])
    children = [f"{name}/trajectory.json" for name in names]
    _atif(path / "agent" / "trajectory.json", [], children, False)
    for index, (name, calls) in enumerate(zip(names, prompts, strict=True)):
        refs = [child for child in children if not child.startswith(f"{name}/")]
        _atif(path / "agent" / name / "trajectory.json", calls, refs if index == 0 else [], name != "user")


def _trial(path: Path, legion: bool, delta: int) -> None:
    scores: dict[str, float] = {}
    if legion:
        names = ("root", "worker-a", "worker-b")
        usages = ([50, 10, 5, 0.005], [60, 20, 6, 0.006], [70, 30, 7, 0.007])
        scores = {"worker-a": 0.25, "worker-b": 0.75}
        extra = {"scores": scores, "winner": "worker-b", "grading": "verifier"}
        reward, ended = 0.75, "worker-b"
    else:
        names = ("root", "planner-0", "planner-1", "worker-0", "user")
        usages = ([100 + delta, 40, 20, 0.01], [200, 80, 30, 0.02], [150, None, 7, None], [400, 160, 50, 0.04], [None] * 4)
        extra, reward, ended = {}, 1.0, "root"
    logical = {"planner-0": "planner", "planner-1": "planner", "worker-0": "worker"}
    records = {key: _record(logical.get(key, key), usage, key != "planner-1", key != "user") for key, usage in zip(names, usages, strict=True)}
    for key in names:
        records[key]["trajectory_path"] = f"agent/{key}/trajectory.json"
    if not legion:
        records["planner-0"]["trajectory_path"] = "agent/planner/trajectory.json"
        records["planner-1"]["trajectory_path"] = "agent/planner/trajectory.json"
        records["worker-0"]["trajectory_path"] = "agent/worker/trajectory.json"
    info = {"name": "legion" if legion else "swarm", "version": "4.2.0", "entry": "root", "agents": {
        record["agent_id"]: record["info"] for record in records.values()
    }, "user": None if legion else "user", "services": [] if legion else ["github", "board", "chat", "store"]}
    result = {
        "trial_name": path.name,
        "task_name": "legion-task" if legion else "swarm-task",
        "task_id": {"path": "agent-system"},
        "config": {"task": {"path": "agent-system"}, "agent": {"name": "AgentSystem"}},
        "system_info": info,
        "system_result": {"agents": records, "ended_by": ended, "extra": extra},
        "verifier_result": {"rewards": {"reward": reward}},
        "started_at": BASE.format(0, 0),
        "finished_at": BASE.format(9, 0),
    }
    _write(path / "result.json", result)
    _write(path / "config.json", result["config"])
    _trajectories(path, legion)
    if not legion:
        _services(path)
    else:
        for worker, grade in scores.items():
            _write(path / "system" / "grading" / "verify" / worker / "reward.json", {"reward": grade})


def _services(path: Path) -> None:
    _jsonl(path / "system" / "github" / "commits.jsonl", [
        {"sha": "bbb", "parents": [{"sha": "aaa"}], "author": {"login": "planner"}, "commit": {"author": {"date": BASE.format(5, 0)}}},
        {"sha": "aaa", "parents": [], "author": {"login": "worker"}, "commit": {"author": {"date": BASE.format(0, 0)}}},
    ])
    _jsonl(path / "system" / "board" / "posts.jsonl", [
        {"id": 2, "topic_id": 7, "post_number": 2, "reply_to_post_number": 1, "username": "worker", "created_at": BASE.format(4, 0)},
        {"id": 1, "topic_id": 7, "post_number": 1, "reply_to_post_number": None, "username": "planner", "created_at": BASE.format(2, 0)},
    ])
    _jsonl(path / "system" / "chat" / "channels" / "room.jsonl", [
        {"source_id": "m2", "thread_source_id": "m1", "user": "planner", "ts": BASE.format(2, 0)},
        {"source_id": "m1", "thread_source_id": None, "user": "planner", "ts": BASE.format(1, 0)},
    ])
    _jsonl(path / "system" / "store" / "commands.jsonl", [{"source_id": "s1", "user": "planner", "value": 3}])


def _require(require: Require, step: str, name: str, holds: bool, detail: Any = "") -> None:
    require(step, name, holds, str(detail))


def _check_fields(clean: Path, require: Require) -> None:
    arm = load_arm(clean)
    trials = {trial.trial_name: trial for trial in arm.trials}
    _require(require, "agent-system/load", "two-clean-trials", set(trials) == {"swarm", "legion"} and not arm.problems, arm.problems)
    swarm = trials["swarm"]
    expected = (None, None, None, None)
    actual = (swarm.tokens_in, swarm.tokens_cache, swarm.tokens_out, swarm.cost_usd)
    _require(require, "agent-system/load", "swarm-exact-usage-and-incomplete-totals", actual == expected, actual)
    _require(require, "agent-system/load", "partial-usage-fields", set(swarm.partial_usage) == {"tokens_in", "tokens_cache", "tokens_out", "cost_usd"}, swarm.partial_usage)
    _require(require, "agent-system/load", "logical-seat-identities", set(swarm.seats) == {"root", "planner", "worker", "user"}, swarm.seats)
    _require(require, "agent-system/load", "execution-runs-retained", len(swarm.seat_runs) == 4 and swarm.model_seats == ("root", "planner", "worker"), swarm.seat_runs)
    legion = trials["legion"]
    totals = (legion.tokens_in, legion.tokens_cache, legion.tokens_out, legion.cost_usd)
    totals_ok = totals[:3] == (180, 60, 18) and totals[3] is not None and math.isclose(totals[3], 0.018)
    _require(require, "agent-system/load", "legion-exact-totals", totals_ok and not legion.partial_usage, totals)
    for trial in trials.values():
        result = json.loads((trial.path / "result.json").read_text(encoding="utf-8"))
        direct = fields(trial.path, result, result["config"])
        _require(require, "agent-system/fields", "fixed-fields-match-load", all(direct[key] == getattr(trial, key) for key in direct), direct.keys())
    _require(require, "agent-system/fields", "non-system-is-empty", fields(clean, {}, {}) == {})


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _check_report(path: Path, legion: bool, delta: int, require: Require) -> dict[str, Any]:
    first = read_system(path)
    second = read_system(path)
    step = "agent-system/legion" if legion else "agent-system/swarm"
    _require(require, step, "report-loaded-twice", first is not None and second is not None)
    assert first is not None and second is not None
    _require(require, step, "canonical-sha-byte-stable", hashlib.sha256(_canonical(first)).digest() == hashlib.sha256(_canonical(second)).digest())
    _require(require, step, "canonical-keys", set(first) == {"name", "version", "ended_by", "seats", "events", "dependencies", "handoffs", "grades", "metrics", "problems"})
    seats = {row["seat"]: row for row in first["seats"]}
    expected = {"root", "worker-a", "worker-b"} if legion else {"root", "planner", "worker", "user"}
    _require(require, step, "exact-report-seat-identities", set(seats) == expected, sorted(seats))
    _require(require, step, "no-missing-or-unknown-trajectories", not first["problems"] and all(row["trajectory"] in ("usable", "no-call-metrics") for row in first["seats"]), first["problems"])
    if legion:
        grades = [(g["step"], g["worker"], g["reward"], g["error"]) for g in first["grades"]]
        _require(require, step, "winner-worker-grades", grades == [("verify", "worker-a", 0.25, None), ("verify", "worker-b", 0.75, None)] and first["ended_by"] == "worker-b", grades)
        _require(require, step, "legion-turn-and-call-totals", sum(s["turns"] for s in first["seats"]) == 6 and sum(s["calls"] for s in first["seats"]) == 3 and sum(s["agent_steps"] for s in first["seats"]) == 3)
    else:
        _require(require, step, "multiple-executions-and-reused-atif-deduplicated", seats["planner"]["executions"] == 2 and not seats["planner"]["usage_complete"] and seats["planner"]["calls"] == 2 and seats["root"]["tokens_in"] == 100 + delta, seats["planner"])
        _require(require, step, "unified-root-and-child-call-total", sum(s["turns"] for s in first["seats"]) == 9 and sum(s["calls"] for s in first["seats"]) == 5 and seats["root"]["calls"] == 2 and seats["user"]["calls"] == 0)
        stamps = [event["timestamp"] for event in first["events"]]
        paths = [event["path"] for event in first["events"]]
        expected_paths = ["system/github/commits.jsonl", "system/chat/channels/room.jsonl", "system/board/posts.jsonl", "system/chat/channels/room.jsonl", "system/board/posts.jsonl", "system/github/commits.jsonl", "system/store/commands.jsonl"]
        _require(require, step, "canonical-event-order-missing-last", stamps == sorted(s for s in stamps if s is not None) + [None] and paths == expected_paths, list(zip(stamps, paths, strict=True)))
        metrics = first["metrics"]
        _require(require, step, "dependency-and-handoff-lags", metrics["dependencies"] == 3 and metrics["handoffs"] == 2 and metrics["dependency_lag_seconds"] == {"count": 3, "mean": 160.0, "max": 300.0} and metrics["handoff_lag_seconds"] == {"count": 2, "mean": 210.0, "max": 300.0}, metrics)
        _require(require, step, "dependency-refs-are-qualified", len(first["dependencies"]) == 3 and all(d["event"] and d["depends_on"] and d["seconds"] is not None for d in first["dependencies"]))
    return first


def _problem_rows(report: dict[str, Any]) -> list[tuple[str, Any, str]]:
    return [(str(p.get("path")), p.get("line"), str(p.get("reason", p.get("error", "")))) for p in report["problems"]]


def _faults(root: Path, clean: Path, require: Require) -> None:
    faults = root / "agent-system-faults"
    malformed = faults / "malformed"
    shutil.copytree(clean / "swarm", malformed)
    with (malformed / "system" / "board" / "posts.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("{broken\n")
    report = read_system(malformed)
    rows = _problem_rows(report or {})
    _require(require, "agent-system/malformed", "relative-path-and-line-diagnostic", any(p == "system/board/posts.jsonl" and line == 3 for p, line, _ in rows), rows)
    traversal = faults / "traversal"
    shutil.copytree(clean / "swarm", traversal)
    result = json.loads((traversal / "result.json").read_text(encoding="utf-8"))
    records = result["system_result"]["agents"]
    records["planner-0"]["trajectory_path"] = "../escape.json"
    records["planner-1"]["trajectory_path"] = str(root / "absolute-escape.json")
    _write(traversal / "result.json", result)
    _atif(faults / "escape.json", [999999])
    _atif(root / "absolute-escape.json", [999999])
    report = read_system(traversal)
    rows = _problem_rows(report or {})
    refused = bool(rows) and all(reason for _, _, reason in rows)
    _require(require, "agent-system/traversal", "dotdot-and-absolute-refused", refused and sum(s["calls"] or 0 for s in (report or {})["seats"]) <= 3, rows)
    _symlink_fault(root, clean, require)


def _symlink_fault(root: Path, clean: Path, require: Require) -> None:
    path = root / "agent-system-faults" / "symlink"
    shutil.copytree(clean / "swarm", path)
    outside = root / "agent-system-outside.json"
    _atif(outside, [888888])
    target = path / "agent" / "worker" / "trajectory.json"
    target.unlink()
    try:
        target.symlink_to(outside)
    except (OSError, NotImplementedError):
        return
    report = read_system(path)
    rows = _problem_rows(report or {})
    seats = {s["seat"]: s for s in (report or {})["seats"]}
    _require(require, "agent-system/symlink", "escape-refused-with-diagnostic", seats["worker"]["trajectory"] == "unreadable" and seats["worker"]["calls"] in (None, 0) and any("symlink" in reason for _, _, reason in rows), rows)


def run_agent_system(seed: int, root: Path, report_fn: Report, require_fn: Require) -> None:
    assert 0 <= seed < 2**64
    rng = Random(f"{seed}:agent-system")
    delta = rng.randrange(5)
    clean = root / "agent-system-clean"
    _trial(clean / "swarm", False, delta)
    _trial(clean / "legion", True, delta)
    _check_fields(clean, require_fn)
    _check_report(clean / "swarm", False, delta, require_fn)
    _check_report(clean / "legion", True, delta, require_fn)
    if report := report_fn("agent-system/audit", "audit", [clean]):
        require_fn("agent-system/audit", "clean-system-audit", report["counts"]["error"] == 0, str(report["findings"]))
    if report := report_fn("agent-system/context", "context", [clean]):
        states = [row["trajectory"] for arm in report["arms"] for row in arm["per_trial"]]
        require_fn("agent-system/context", "all-model-trajectories-usable", states == ["usable", "usable"], str(states))
    if report := report_fn("agent-system/timeline", "timeline", [clean / "swarm"]):
        system = report["systems"][0] if "systems" in report else report
        require_fn("agent-system/timeline", "timeline-has-canonical-events", len(system["events"]) == 7 and not system["problems"], str(system.get("problems")))
    _faults(root, clean, require_fn)

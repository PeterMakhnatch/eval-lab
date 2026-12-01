from __future__ import annotations

import hashlib
import json
import math
import shutil
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from statistics import fmean
from typing import Any

from coordkit.rfc4299 import export_agent_system_bundle
from coordkit.server import CoordConfig, CoordWorld
from tidegauge.agent_system import fields, read_system
from tidegauge.commands.decompose import run_decompose, text
from tidegauge.load import load_arm
from tidegauge.model import InputError
from tidegauge.sim_fixture import write_arm
from tidegauge.timeline import stamp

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


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        assert 0 < seconds <= 60
        self.now = round(self.now + seconds, 6)


def _coordkit_build(seed: int, root: Path) -> tuple[CoordWorld, _Clock, list[str]]:
    rng, clock = Random(f"{seed}:coordkit-world"), _Clock()
    seats = ("alice", "bob", "carol", "dave")[:rng.choice((3, 4))]
    tokens = {f"token-{rng.getrandbits(64):016x}": seat for seat in seats}
    extra = f'extra-{rng.getrandbits(48):012x}-[*]"\\'
    world = CoordWorld(tokens, root / "agent-system-coordkit" / "world.jsonl", config=CoordConfig(rate_capacity=0), clock=clock)
    return world, clock, [*tokens, extra]


def _coordkit_populate(seed: int, world: CoordWorld, clock: _Clock, secrets: list[str]) -> tuple[bool, dict[str, int]]:
    rng, seats, held = Random(f"{seed}:coordkit-operations"), world.seats, list[bool]()
    tally = {"command": 0, "message": 0, "post": 0, "skipped": 0}

    def call(seat: str, method: str, path: str, body: Any = None, want: int = 200) -> dict[str, Any]:
        clock.advance(rng.choice((0.25, 1.5)))
        status, out = world.dispatch(seat, method, path, body)
        held.append(status == want)
        tally["post" if path == "/msg" else "message" if path == "/dm" else "command" if path.startswith(("/tasks", "/claims")) else "skipped"] += 1
        return out

    call(seats[0], "POST", "/msg", {"text": f"plan {secrets[0]} {secrets[-1]}"})
    call(seats[1], "POST", "/dm", {"to": seats[2], "text": f"private {secrets[1]}"})
    call(seats[0], "POST", "/tasks", {"title": "root"})
    task = call(seats[1], "POST", "/tasks/claim-next", {"from_actors": [seats[0]], "ttl_sec": 60})["task"]
    assert isinstance(task, dict)
    call(seats[1], "POST", "/tasks/complete", {"task_id": task["id"], "lease_id": task["lease_id"], "result": "done"})
    claim = call(seats[2], "POST", "/claims/acquire", {"prefix": "src/shared", "ttl_sec": 60})["claim"]
    assert isinstance(claim, dict)
    call(seats[0], "POST", "/claims/acquire", {"prefix": claim["prefix"]}, 409)
    call(seats[2], "POST", "/claims/release", {"lease_id": claim["lease_id"]})
    for path in ("/tasks", "/inbox", "/dms", "/notices", "/rules", "/msgs", "/claims"):
        call(rng.choice(seats), "GET", path)
    clock.advance(rng.choice((0.25, 1.5)))
    held.append(world.add_notice(f"rotate {secrets[-1]}", kind="ops") is not None)
    tally["message"] += 1
    for index in range(rng.randint(3, 6)):
        seat, other = rng.sample(seats, 2)
        kind = rng.choice(("msg", "dm", "task", "read"))
        path = {"msg": "/msg", "dm": "/dm", "task": "/tasks", "read": "/inbox"}[kind]
        body = {"msg": {"text": f"post-{index}"}, "dm": {"to": other, "text": f"dm-{index}"}, "task": {"title": f"task-{index}"}, "read": None}[kind]
        call(seat, "GET" if kind == "read" else "POST", path, body)
    return all(held), tally


def _coordkit_expected(world: CoordWorld) -> dict[int, tuple[str, str, float]]:
    rows: dict[int, tuple[str, str, float]] = {}
    for event in world.events:
        kind = event["kind"]
        stream = "post" if kind == "msg" else "message" if kind in ("dm", "world.notice") else "command" if kind.startswith(("tasks", "claims")) else None
        if stream is not None:
            rows[event["seq"]] = (stream, event["seat"] or "system", event["t"])
    return rows


def _coordkit_events(report: dict[str, Any], export: dict[str, Any], world: CoordWorld, tally: dict[str, int], require: Require) -> None:
    step, events, expected = "agent-system/coordkit-events", report["events"], _coordkit_expected(world)
    observed, logged = Counter(event["kind"] for event in events), Counter(kind for kind, _, _ in expected.values())
    wanted = {kind: tally[kind] for kind in ("command", "message", "post")}
    manifest = {"commands": tally["command"], "messages": tally["message"], "posts": tally["post"], "skipped": tally["skipped"]}
    counts_ok = dict(observed) == wanted == dict(logged) and export["manifest"]["event_counts"] == manifest and min(tally.values()) > 0
    _require(require, step, "event-counts-match-tally-world-and-manifest", counts_ok, (dict(observed), tally, export["manifest"]["event_counts"]))
    ids = [event["id"] for event in events]
    wanted_ids = {f"coordkit:{kind}:{seq}" for seq, (kind, _, _) in expected.items()}
    _require(require, step, "canonical-unique-event-ids", len(ids) == len(set(ids)) and set(ids) == wanted_ids, ids)
    rows = [(event, expected.get(event["data"].get("seq"))) for event in events]
    actors = {event["actor"] for event in events}
    actors_ok = all(row is not None and event["actor"] == row[1] for event, row in rows) and actors <= {*world.seats, "system"} and "system" in actors
    _require(require, step, "actors-match-world-seats", actors_ok, actors)
    stamps = [event["timestamp"] for event in events]
    stamps_ok = all(row is not None and event["timestamp"] == stamp(datetime.fromtimestamp(row[2], UTC)) for event, row in rows)
    _require(require, step, "timestamps-match-world-and-canonical-order", None not in stamps and stamps_ok and stamps == sorted(stamps), stamps)


def _coordkit_seats_grades(report: dict[str, Any], world: CoordWorld, grades: dict[tuple[str, str], float], require: Require) -> None:
    step, rows = "agent-system/coordkit-seats", {row["seat"]: row for row in report["seats"]}
    turns = Counter(event["seat"] for event in world.events if event["seat"] is not None)
    seats_ok = set(rows) == set(world.seats) and all(row["turns"] == 1 + turns[seat] for seat, row in rows.items())
    _require(require, step, "seat-names-and-turns-match-world", seats_ok, {seat: row["turns"] for seat, row in rows.items()})
    states = {seat: (row["trajectory"], row["calls"]) for seat, row in rows.items()}
    _require(require, step, "seat-trajectories-have-no-call-metrics", all(state == ("no-call-metrics", 0) for state in states.values()), states)
    actual = [(row["step"], row["worker"], row["reward"], row["error"]) for row in report["grades"]]
    wanted = sorted((name, worker, reward, None) for (name, worker), reward in grades.items())
    _require(require, "agent-system/coordkit-grades", "exported-grades-round-trip", actual == wanted, actual)


def _coordkit_determinism(first: dict[str, Any], second: dict[str, Any], again: dict[str, Any], same_export: bool, secrets: list[str], require: Require) -> None:
    step, encoded = "agent-system/coordkit-determinism", _canonical(first)
    keys = {"name", "version", "ended_by", "seats", "events", "dependencies", "handoffs", "grades", "metrics", "problems"}
    _require(require, step, "canonical-keys-and-byte-stable-reads", set(first) == keys and encoded == _canonical(again))
    _require(require, step, "independent-exports-are-identical", same_export and encoded == _canonical(second))
    leaked = [index for index, secret in enumerate(secrets) if json.dumps(secret, ensure_ascii=False)[1:-1].encode() in encoded]
    _require(require, "agent-system/coordkit-redaction", "secrets-redacted-with-marker", not leaked and b"[REDACTED]" in encoded, leaked)


def _coordkit_fault(bundle: Path, total: int, messages: int, require: Require) -> None:
    path = bundle.parent / "fault"
    shutil.copytree(bundle, path)
    target = path / "system" / "coordkit" / "messages.jsonl"
    for index, seq in enumerate((None, True, -1, "", 1.5), 1):
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": "dm", "seat": "alice", "t": 1.0} | ({} if seq is None else {"seq": seq}), sort_keys=True) + "\n")
        report = read_system(path)
        assert report is not None
        problems = _problem_rows(report)
        wanted = ("system/coordkit/messages.jsonl", messages + index, "missing event identity")
        _require(require, "agent-system/coordkit-fault", f"invalid-row-{index}-refused-with-diagnostic", wanted in problems and len(problems) == index and len(report["events"]) == total, problems)


def _coordkit_roundtrip(seed: int, root: Path, require: Require) -> None:
    world, clock, secrets = _coordkit_build(seed, root)
    operations_ok, tally = _coordkit_populate(seed, world, clock, secrets)
    _require(require, "agent-system/coordkit-operations", "seeded-operation-statuses", operations_ok)
    rng = Random(f"{seed}:coordkit-grades")
    grades = {(f"verify-{index % 2}", seat): rng.choice((0.0, 0.25, 0.5, 1.0)) for index, seat in enumerate(world.seats)}
    parent = root / "agent-system-coordkit"
    out1 = export_agent_system_bundle(world, parent / "first", grades=grades, extra_secrets=secrets[-1:])
    out2 = export_agent_system_bundle(world, parent / "second", grades=grades, extra_secrets=secrets[-1:])
    first, second, again = read_system(parent / "first"), read_system(parent / "second"), read_system(parent / "first")
    assert first is not None and second is not None and again is not None
    _require(require, "agent-system/coordkit-load", "bundle-loads-without-problems", not first["problems"] and not second["problems"], first["problems"])
    _coordkit_events(first, out1, world, tally, require)
    _coordkit_seats_grades(first, world, grades, require)
    _coordkit_determinism(first, second, again, out1 == out2, secrets, require)
    _coordkit_fault(parent / "first", len(first["events"]), tally["message"], require)


def _pace_outcomes(seed: int) -> tuple[dict[str, dict[str, list[float]]], str, str]:
    rng, names = Random(f"{seed}:decompose-guard"), ("solo", "indep", "team", "guard")
    tasks = [f"task-{index}" for index in range(rng.randint(5, 7))]
    dropped_task, dropped_arm = rng.choice(tasks), rng.choice(names)
    zero_task = next(task for task in tasks if task != dropped_task)
    repeats = {arm: {task: rng.randint(1, 3) for task in tasks} for arm in names}
    repeats["indep"][zero_task] = repeats["solo"][zero_task] % 3 + 1
    outcomes: dict[str, dict[str, list[float]]] = {arm: {} for arm in names}
    for arm in names:
        for task in tasks:
            if arm == dropped_arm and task == dropped_task:
                continue
            count = repeats[arm][task]
            if arm == "guard":
                rewards = [1.0] * count
            elif arm == "team" and task == zero_task:
                rewards = [0.0] * count
            else:
                rewards = [float(rng.randint(0, 1)) for _ in range(count)]
            outcomes[arm][task] = rewards
    return outcomes, dropped_task, dropped_arm


def _pace_expected(outcomes: dict[str, dict[str, list[float]]], names: tuple[str, ...]) -> tuple[list[str], dict[str, float]]:
    shared = sorted(set.intersection(*(set(outcomes[name]) for name in names)))
    means = {name: fmean(fmean(outcomes[name][task]) for task in shared) for name in names}
    pairs = {"headcount": ("solo", "indep"), "coordination": ("indep", "team"), "total": ("solo", "team")}
    if len(names) == 4:
        pairs.update({"guard_effect": ("team", "guard"), "total_with_guard": ("solo", "guard")})
    return shared, {effect: means[candidate] - means[baseline] for effect, (baseline, candidate) in pairs.items()}


def _pace_four(report: dict[str, Any], positional: dict[str, Any], repeated: dict[str, Any], expected: dict[str, float], shared: list[str], outcomes: dict[str, dict[str, list[float]]], dropped: dict[str, list[str]], require: Require) -> None:
    step, effects = "agent-system/decompose-guard", report["effects"]
    wanted = ["headcount", "coordination", "guard_effect", "total", "total_with_guard"]
    _require(require, step, "effect-keys-and-order", list(effects) == wanted, list(effects))
    identity = abs(effects["headcount"]["difference"] + effects["coordination"]["difference"] - effects["total"]["difference"]) <= 1e-9
    guard_identity = abs(effects["headcount"]["difference"] + effects["coordination"]["difference"] + effects["guard_effect"]["difference"] - effects["total_with_guard"]["difference"]) <= 1e-9
    _require(require, step, "additive-effect-identities", identity and guard_identity)
    _require(require, step, "differences-match-task-macro-means", all(abs(effects[name]["difference"] - value) <= 1e-9 for name, value in expected.items()))
    _require(require, step, "guard-improves-on-team", effects["guard_effect"]["difference"] > 0)
    _require(require, step, "partial-overlap-and-shared-count", report["dropped_tasks"] == dropped and report["shared_tasks"] == len(shared), report["dropped_tasks"])
    rows = report["arms"]
    guard = rows[-1]
    trials = sum(len(outcomes["guard"][task]) for task in shared)
    row_ok = [row["role"] for row in rows] == ["solo", "indep", "team", "guard"] and guard["name"] == "guard" and guard["score"] == 1.0 and guard["tasks"] == len(shared) and guard["trials"] == trials
    _require(require, step, "roles-and-guard-arm-row", row_ok, guard)
    rendered = text(report)
    _require(require, step, "text-names-guard-effects", bool(rendered.strip()) and "guard_effect" in rendered and "total_with_guard" in rendered)
    _require(require, step, "positional-fourth-arm-and-determinism", report == positional and report == repeated)


def _pace_three(report: dict[str, Any], four: dict[str, Any], expected: dict[str, float], dropped: dict[str, list[str]], require: Require) -> None:
    step, effects = "agent-system/decompose-three", report["effects"]
    _require(require, step, "three-effect-keys-and-roles", set(effects) == {"headcount", "coordination", "total"} and [row["role"] for row in report["arms"]] == ["solo", "indep", "team"])
    identity = abs(effects["headcount"]["difference"] + effects["coordination"]["difference"] - effects["total"]["difference"]) <= 1e-9
    _require(require, step, "three-arm-additive-identity", identity)
    keys = {"command", "metric", "trials", "level", "alpha", "shared_tasks", "dropped_tasks", "arms", "effects", "coordination_share", "other_counting", "findings"}
    _require(require, step, "top-level-keys-unchanged", set(report) == keys and set(four) == keys, sorted(report))
    _require(require, step, "three-arm-differences-match-own-task-set", all(abs(effects[name]["difference"] - value) <= 1e-9 for name, value in expected.items()))
    _require(require, step, "three-arm-dropped-tasks", report["dropped_tasks"] == dropped, report["dropped_tasks"])
    _require(require, step, "three-arm-text-has-no-guard", "guard" not in text(report))


def _pace_refusals(paths: dict[str, Path], seed: int, require: Require) -> None:
    values = [str(paths[name]) for name in ("solo", "indep", "team", "guard")]
    cases = ((values[:2], None), ([*values, values[0]], None), (values, str(paths["guard"])))
    results = []
    for entries, guard in cases:
        try:
            run_decompose(entries, guard=guard, seed=seed)
        except InputError:
            results.append(True)
        else:
            results.append(False)
    _require(require, "agent-system/decompose-refusals", "invalid-arm-counts-raise-input-error", all(results), results)


def _decompose_guard(seed: int, root: Path, report_fn: Report, require: Require) -> None:
    outcomes, dropped_task, dropped_arm = _pace_outcomes(seed)
    paths = {name: root / "agent-system-decompose" / name for name in outcomes}
    seats = Random(f"{seed}:decompose-seats").choice((2, 3))
    (root / "agent-system-decompose").mkdir()
    for name, arm in outcomes.items():
        write_arm(paths[name], arm, 0 if name == "solo" else seats)
    names4 = ("solo", "indep", "team", "guard")
    actual4, expected4 = _pace_expected(outcomes, names4)
    _, expected3 = _pace_expected(outcomes, names4[:3])
    entries = [str(paths[name]) for name in names4[:3]]
    four = run_decompose(entries, guard=str(paths["guard"]), seed=seed)
    repeated = run_decompose(entries, guard=str(paths["guard"]), seed=seed)
    positional = run_decompose([str(paths[name]) for name in names4], seed=seed)
    three = run_decompose(entries, seed=seed)
    dropped4 = {dropped_task: [dropped_arm]}
    dropped3 = dropped4 if dropped_arm != "guard" else {}
    _pace_four(four, positional, repeated, expected4, actual4, outcomes, dropped4, require)
    _pace_three(three, four, expected3, dropped3, require)
    _pace_refusals(paths, seed, require)
    cli = report_fn("agent-system/decompose-guard", "decompose", [paths[name] for name in names4[:3]], options=("--guard", str(paths["guard"])))
    if cli is not None:
        same = list(cli["effects"]) == list(four["effects"]) and all(abs(cli["effects"][name]["difference"] - effect["difference"]) <= 1e-9 for name, effect in four["effects"].items())
        _require(require, "agent-system/decompose-guard-cli", "cli-matches-programmatic-four-arm-report", same)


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
    _coordkit_roundtrip(seed, root, require_fn)
    _decompose_guard(seed, root, report_fn, require_fn)

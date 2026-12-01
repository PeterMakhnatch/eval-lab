from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from typing import Any, cast

from evallab.evidence.multiagent_adapter import detect_trial_format, read_multiagent_trial
from evallab.evidence.seat_rl_export import export_trials
from evallab.evidence.world_events import load_world_events
from evallab.sim.engine import Simulation

_TARGETS = ("verifiers", "prime-rl", "skyrl", "drmas-verl", "c3")
_MEMBERS = ("lead", "worker")
_REJECTIONS = ("missing_member", "corrupt_json", "missing_reward", "nonfinite_reward", "traversal")


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    path.write_text(payload, encoding="utf-8")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _context_step(step_id: int, epoch: float, source: str, text: str) -> dict[str, Any]:
    assert source in ("system", "user")
    return {"step_id": step_id, "source": source, "timestamp": _iso(epoch), "message": text}


def _action_step(
    step_id: int,
    epoch: float,
    member: str,
    action: str,
    msg_id: str,
    text: str,
    observation: dict[str, Any],
    canary_secret: str,
) -> dict[str, Any]:
    call_id = f"{member}-{action}-{step_id}"
    arguments = {"path": action, "id": msg_id, "text": text}
    result = dict(observation)
    result.update({"source_call_id": call_id, "extra": {"exit_code": 0}})
    return {
        "step_id": step_id,
        "source": "agent",
        "timestamp": _iso(epoch),
        "message": f"{action} {msg_id}",
        "reasoning_content": f"Coordinate {msg_id}; secret={canary_secret}",
        "tool_calls": [{
            "tool_call_id": call_id,
            "function_name": f"board.{action}",
            "arguments": arguments,
        }],
        "observation": {"results": [result]},
        "metrics": {"prompt_tokens": 60, "cached_tokens": 10, "completion_tokens": 15, "cost_usd": 0.005},
        "extra": {"seat": member, "message_id": msg_id},
    }


def _member_document(member: str, t0: float, canary_secret: str) -> dict[str, Any]:
    first_action, second_action = ("posts", "messages") if member == "lead" else ("messages", "posts")
    first_id, second_id = ("m-lead", "m-worker") if member == "lead" else ("m-lead", "m-worker")
    peer_text = "Worker finished the implementation" if member == "lead" else "Lead prepared the implementation plan"
    first_text = "Lead prepared the implementation plan" if member == "lead" else peer_text
    second_text = "Worker finished the implementation" if member == "lead" else "Worker finished the implementation"
    first_observation = (
        {"content": {"id": first_id, "text": first_text}}
        if first_action == "posts"
        else {"content": {"messages": [{"id": first_id, "text": peer_text}]}}
    )
    second_observation = (
        {"content": {"id": second_id, "text": second_text}}
        if second_action == "posts"
        else {"content": {"messages": [{"id": second_id, "text": peer_text}], "note": f"secret={canary_secret}"}}
    )
    return {
        "schema_version": "ATIF-v1.6",
        "session_id": f"rfc4299-{member}",
        "agent": {"name": "terminus-2", "version": "2.0", "model_name": "sim/gpt-test"},
        "steps": [
            _context_step(0, t0, "system", f"You are {member}; secret={canary_secret}"),
            _context_step(1, t0 + 0.5, "user", "Coordinate the implementation and report completion"),
            _action_step(2, t0 + (2.0 if member == "lead" else 4.0), member, first_action,
                         first_id, first_text, first_observation, canary_secret),
            _action_step(3, t0 + (7.0 if member == "lead" else 5.0), member, second_action,
                         second_id, second_text, second_observation, canary_secret),
        ],
        "final_metrics": {
            "total_prompt_tokens": 120,
            "total_cached_tokens": 20,
            "total_completion_tokens": 30,
            "total_cost_usd": 0.01,
        },
        "extra": {"seat": member, "topology": "swarm"},
    }


def _event_rows(t0: float) -> dict[str, list[dict[str, Any]]]:
    posts = [
        {"t": _iso(t0 + 2.1), "seat": "lead", "id": "m-lead", "text": "Lead prepared the implementation plan",
         "method": "POST", "status": 200, "ok": True, "response": {"id": "m-lead"}},
        {"t": _iso(t0 + 5.1), "seat": "worker", "id": "m-worker", "text": "Worker finished the implementation",
         "method": "POST", "status": 200, "ok": True, "response": {"id": "m-worker"}},
    ]
    messages = [
        {"t": _iso(t0 + 4.1), "seat": "worker", "id": "m-lead", "target": "m-lead",
         "text": "Lead prepared the implementation plan", "method": "GET", "status": 200, "ok": True,
         "response": {"messages": [{"id": "m-lead", "from": "lead", "text": "Lead prepared the implementation plan"}]}},
        {"t": _iso(t0 + 7.1), "seat": "lead", "id": "m-worker", "target": "m-worker",
         "text": "Worker finished the implementation", "method": "GET", "status": 200, "ok": True,
         "response": {"messages": [{"id": "m-worker", "from": "worker", "text": "Worker finished the implementation"}]}},
    ]
    return {"posts.jsonl": posts, "messages.jsonl": messages}


def _root_document(t0: float) -> dict[str, Any]:
    references = [
        {"step_id": index, "source": "agent", "timestamp": _iso(t0 + index),
         "observation": {"results": [{"subagent_trajectory_ref": [
             {"trajectory_path": f"{member}/trajectory.json"}
         ]}]}}
        for index, member in enumerate(_MEMBERS, start=1)
    ]
    return {
        "schema_version": "ATIF-v1.6",
        "session_id": "rfc4299-root",
        "agent": {"name": "swarm", "version": "1.0", "model_name": "sim/gpt-test"},
        "steps": references,
        "final_metrics": {"total_cost_usd": 0.02},
    }


def _result_document(t0: float) -> dict[str, Any]:
    agents = {
        member: {"trajectory_path": f"agent/{member}/trajectory.json", "role": role}
        for member, role in zip(_MEMBERS, ("coordinator", "implementer"), strict=True)
    }
    return {
        "trial_name": "rfc4299-swarm",
        "id": "rfc4299-swarm-episode",
        "task_name": "agent-system/cooperative-fix",
        "task_checksum": "4299-fixture-checksum",
        "config": {"seed": 4299, "task": {"path": "agent-system/cooperative-fix"}},
        "agent_info": {"name": "swarm", "version": "1.0", "model_info": {"name": "sim/gpt-test"}},
        "system_info": {"name": "swarm", "rfc": 4299},
        "system_result": {"status": "complete", "agents": agents},
        "agent_result": {"n_input_tokens": 240, "n_output_tokens": 60, "cost_usd": 0.02},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "reward_valid": True,
        "exception_info": None,
        "started_at": _iso(t0),
        "finished_at": _iso(t0 + 10.0),
        "agent_execution": {"started_at": _iso(t0), "finished_at": _iso(t0 + 9.0)},
    }


def _make_trial(root: Path, t0: float, canary_secret: str) -> Path:
    trial = root / "rfc4299_valid"
    trial.mkdir(parents=True, exist_ok=True)
    _write_json(trial / "config.json", {"trial_name": "rfc4299-swarm", "seed": 4299})
    _write_json(trial / "lock.json", {"harbor": {"version": "rfc-4299"}})
    _write_json(trial / "agent/trajectory.json", _root_document(t0))
    for member in _MEMBERS:
        _write_json(trial / f"agent/{member}/trajectory.json", _member_document(member, t0, canary_secret))
        _write_json(trial / f"system/grading/solve/{member}/reward.json", {"reward": 0.75 if member == "lead" else 0.5})
    for filename, rows in _event_rows(t0).items():
        path = trial / "system/board" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row, sort_keys=True, allow_nan=False) + "\n" for row in rows), encoding="utf-8")
    _write_json(trial / "result.json", _result_document(t0))
    return trial


def _read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _trajectories(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row.get("traces"), list):
            output.extend(row["traces"])
        elif isinstance(row.get("trajectories"), list):
            output.extend(row["trajectories"])
        else:
            output.append(row)
    return output


def _check_normalization(sim: Simulation, trial_dir: Path) -> None:
    sim.require(detect_trial_format(trial_dir) == "agent_system", "agent_system_detected")
    trial = read_multiagent_trial(trial_dir)
    sim.require(trial.ecosystem == "agent_system" and not trial.anomalies, "agent_system_normalized_clean")
    sim.require({m.member_id for m in trial.members} == set(_MEMBERS), "agent_system_members")
    for member in trial.members:
        sim.require(member.under_test is True and member.trajectory_status == "present", "agent_system_member_present")
        sim.require(member.trajectory_path == f"agent/{member.member_id}/trajectory.json", "agent_system_member_path")
        steps = trial.member_steps[member.member_id]
        sim.require([step.source for step in steps] == ["system", "user", "agent", "agent"], "agent_system_step_sources")
        sim.require(member.n_steps == 4 and member.n_tool_calls == 2, "agent_system_member_step_totals")
        for step in steps[2:]:
            sim.require(len(step.tool_calls) == 1 and len(step.observations) == 1, "agent_system_calls_observations")
            sim.require(step.prompt_tokens == 60 and step.completion_tokens == 15, "agent_system_finite_metrics")
    rewards = trial.rewards or {}
    expected = {f"system/grading/solve/{member}": 0.75 if member == "lead" else 0.5 for member in _MEMBERS}
    sim.require(all(rewards.get(key) == value for key, value in expected.items()), "agent_system_grade_rewards")
    sim.require(bool(rewards) and all(math.isfinite(value) for value in rewards.values()), "agent_system_finite_rewards")
    world = load_world_events(trial_dir, roster=list(_MEMBERS), steps_by_seat=trial.member_steps)
    sim.require(not world.parse_errors and world.event_log_present, "agent_system_world_loaded")
    sim.require("agent_system" in world.source_formats and len(world.events) == 4, "agent_system_world_count")
    sim.require([event.kind for event in world.events].count("message_post") == 2, "agent_system_world_posts")
    sim.require([event.kind for event in world.events].count("message_fetch") == 2, "agent_system_world_fetches")
    sim.require({event.actor for event in world.events} == set(_MEMBERS), "agent_system_world_actors")


def _check_masks(sim: Simulation, rows: list[dict[str, Any]]) -> None:
    trajectories = _trajectories(rows)
    sim.require(bool(trajectories), "agent_system_export_nonempty")
    sim.require({row["seat_id"] for row in trajectories} == set(_MEMBERS), "agent_system_export_members")
    roles: set[str] = set()
    for row in trajectories:
        sim.require(row["ecosystem"] == "agent_system" and math.isfinite(row["team_reward"]), "agent_system_export_identity")
        messages = row["messages"]
        for message in messages:
            role = message["role"]
            roles.add(role)
            expected = int(role == "assistant")
            sim.require(message["loss_mask"] == expected, "agent_system_role_loss_mask")
            sim.require(message["trainable"] is (role == "assistant"), "agent_system_role_trainable")
            if role != "assistant":
                sim.require(message["sampled_mask"] == 0, "agent_system_context_not_sampled")
    sim.require({"system", "user", "assistant", "tool", "peer_message"} <= roles, "agent_system_roles_covered")
    sim.require(any(message["loss_mask"] == 1 for row in trajectories for message in row["messages"]),
                "agent_system_trainable_actions")


def _check_html(sim: Simulation, path: Path, canary_secret: str, target: str) -> None:
    document = path.read_text(encoding="utf-8")
    sim.require(canary_secret not in document and target in document, "agent_system_html_scrubbed_target")
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    sim.require(meta is not None, "agent_system_html_csp")
    csp = html.unescape(meta.group(1)) if meta else ""
    script_csp = " ".join(re.findall(r"(?:^|;)\s*script-src[^;]*", csp))
    sim.require(bool(script_csp) and "unsafe-inline" not in script_csp and "unsafe-eval" not in script_csp,
                "agent_system_html_no_unsafe_script")
    tags = re.findall(r"<script([^>]*)>(.*?)</script>", document, flags=re.DOTALL)
    executable = [body for attrs, body in tags if not re.search(r'type=["\']application/json["\']', attrs)]
    sim.require(len(executable) == 1, "agent_system_html_single_executable")
    digest = hashlib.sha256(executable[0].encode("utf-8")).digest() if executable else b""
    declared = set(re.findall(r"script-src[^;]*'sha256-([A-Za-z0-9+/=]+)'", csp))
    sim.require(declared == {base64.b64encode(digest).decode("ascii")}, "agent_system_html_sha256_csp")


def _export(
    sim: Simulation, trial_dir: Path, out: Path, target: str, output_format: str, canary_secret: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    preview = out / "preview.html" if output_format == "chat-masked" else None
    manifest = cast(dict[str, Any], export_trials(
        trial_dir, out, output_format=output_format, target_trainer=target,
        allow_failed_reward=True, html_path=preview,
    ))
    rows = _read_rows(out / "trajectories.jsonl")
    funnel = manifest["admission_drop_funnel"]
    sim.require(funnel["total_trials"] == 1 and funnel["admitted"] == 1 and funnel["dropped"] == 0,
                f"agent_system_{target}_{output_format}_admission")
    sim.require(bool(rows) and manifest["target_trainer"] == target, f"agent_system_{target}_nonempty")
    sim.require(all(manifest["trainer_field_coverage"].values()), f"agent_system_{target}_coverage")
    sim.require(manifest["format"] == output_format and manifest["scrubbed_secrets"] > 0,
                f"agent_system_{target}_format_scrubbing")
    paths = [out / "trajectories.jsonl", out / "manifest.json"]
    paths.extend([preview] if preview is not None else [])
    for path in paths:
        sim.require(canary_secret.encode() not in path.read_bytes(), f"agent_system_{target}_canary_absent")
    if preview is not None:
        _check_html(sim, preview, canary_secret, target)
    return manifest, rows


def _check_exports(sim: Simulation, trial_dir: Path, root: Path, canary_secret: str) -> None:
    for output_format in ("chat-masked", "episode-grouped"):
        for target in _TARGETS:
            out = root / output_format / target
            _manifest, rows = _export(sim, trial_dir, out, target, output_format, canary_secret)
            _check_masks(sim, rows)
            if target == "drmas-verl":
                sim.require(all("non_tensor_batch" in row for row in rows), "agent_system_drmas_verl_schema")
            if target == "c3":
                sim.require(all(re.fullmatch(r"[0-9a-f]{64}", row["adv_group_id"]) for row in rows),
                            "agent_system_c3_group_hashes")
    first_dir, second_dir = root / "c3_first", root / "c3_second"
    _export(sim, trial_dir, first_dir, "c3", "chat-masked", canary_secret)
    _export(sim, trial_dir, second_dir, "c3", "chat-masked", canary_secret)
    first = _trajectories(_read_rows(first_dir / "trajectories.jsonl"))
    second = _trajectories(_read_rows(second_dir / "trajectories.jsonl"))
    first_groups = {row["seat_id"]: row["adv_group_id"] for row in first}
    second_groups = {row["seat_id"]: row["adv_group_id"] for row in second}
    sim.require(first_groups == second_groups and set(first_groups) == set(_MEMBERS), "agent_system_c3_deterministic_groups")
    sim.require((first_dir / "trajectories.jsonl").read_bytes() == (second_dir / "trajectories.jsonl").read_bytes(),
                "agent_system_c3_repeat_bytes")


def _mutate_rejection(source: Path, destination: Path, scenario: str) -> None:
    shutil.copytree(source, destination)
    if scenario == "missing_member":
        (destination / "agent/worker/trajectory.json").unlink()
    elif scenario == "corrupt_json":
        (destination / "agent/worker/trajectory.json").write_text("{not-json\n", encoding="utf-8")
    elif scenario == "missing_reward":
        path = destination / "result.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["verifier_result"] = None
        _write_json(path, document)
    elif scenario == "nonfinite_reward":
        (destination / "system/grading/solve/worker/reward.json").write_text('{"reward": NaN}\n', encoding="utf-8")
    else:
        assert scenario == "traversal"
        path = destination / "agent/trajectory.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        reference = document["steps"][1]["observation"]["results"][0]["subagent_trajectory_ref"][0]
        reference["trajectory_path"] = "../worker/trajectory.json"
        _write_json(path, document)


def _check_rejections(sim: Simulation, valid: Path, root: Path) -> None:
    for scenario in _REJECTIONS:
        fixture_root = root / scenario / "fixtures"
        fixture_root.mkdir(parents=True, exist_ok=True)
        trial_dir = fixture_root / scenario
        _mutate_rejection(valid, trial_dir, scenario)
        out = root / scenario / "out"
        manifest = cast(dict[str, Any], export_trials(
            fixture_root, out, target_trainer="c3", allow_failed_reward=True,
        ))
        rows = _read_rows(out / "trajectories.jsonl")
        record = manifest["trials"][0]
        sim.require(rows == [] and (out / "trajectories.jsonl").read_bytes() == b"",
                    f"agent_system_{scenario}_zero_rows")
        sim.require(record["admitted"] is False and bool(record["reasons"]),
                    f"agent_system_{scenario}_explicit_rejection")
        sim.require(manifest["admission_drop_funnel"]["dropped"] == 1 and bool(manifest["rejection_reasons"]),
                    f"agent_system_{scenario}_funnel_rejection")


def check_agent_system_rl_export_invariants(
    sim: Simulation, root: Path, rng: Random, t0: float, canary_secret: str
) -> None:
    sim.begin("agent_system_rl_export", fixture_seed=rng.randrange(1_000_000))
    trial_dir = _make_trial(root / "valid_fixture", t0 + 4299.0, canary_secret)
    _check_normalization(sim, trial_dir)
    _check_exports(sim, trial_dir, root / "exports", canary_secret)
    _check_rejections(sim, trial_dir, root / "rejections")

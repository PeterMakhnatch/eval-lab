from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import shutil
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence._seat_rl_html import render_preview
from evallab.evidence.seat_rl_export import export_trials
from evallab.sim._multiagent_cooperbridge import _write_cooper_trial
from evallab.sim.engine import Simulation
from worldwatch.sim_fixture import (
    encode_jsonl,
    iso_at,
    seal_chain,
    write_bespoke_trial,
    write_olam_trial,
)

_TARGET_FIELDS = {
    "superset": (
        "group_id", "traj_uid", "role_id", "trainable", "branch_index",
        "adv_group_id", "policy_version", "sampled_mask", "world_event_seqs",
    ),
    "verifiers": (
        "env_id", "traces.agent.name", "traces.agent.trainable", "traces.reward",
        "traces.metrics", "traces.steps",
    ),
    "prime-rl": ("trace_id", "branch_index", "mask", "sampled", "versions", "advantage", "rl_weight"),
    "skyrl": ("prompt_messages", "response_messages", "loss_mask", "response_mask", "rollout_logprobs"),
    "drmas-verl": (
        "non_tensor_batch.uid", "non_tensor_batch.traj_uid", "non_tensor_batch.role_id",
        "active_masks", "episode_rewards", "episode_lengths",
    ),
    "c3": ("adv_group_id", "qid", "role_id", "leaf_reward", "prefix_history_sha256"),
}


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _step(
    step_id: int,
    epoch: float,
    *,
    source: str = "agent",
    copied: bool = False,
    marker: str = "ok",
    command: str | None = None,
    phase: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "step_id": step_id,
        "source": source,
        "timestamp": iso_at(epoch),
        "llm_call_count": 1,
        "tool_calls": [{
            "tool_call_id": f"c{step_id}",
            "function_name": "bash",
            "arguments": {"keystrokes": command or f"echo {marker}\n"},
        }],
        "observation": {"results": [{"source_call_id": f"c{step_id}", "content": marker}]},
    }
    if copied:
        row["is_copied_context"] = True
    if phase is not None:
        row["phase"] = phase
    return row


def _event(epoch: float, seat: str | None, kind: str, method: str, box: int = 0) -> dict[str, Any]:
    request: dict[str, Any] | None = {"box": box} if kind == "open" else None
    response: dict[str, Any] = {"closed": True} if kind == "admin.close" else {"box": box, "flag": True}
    if kind == "msg":
        request = {"text": "opened box 5"}
        response = {"id": 1}
    if kind == "msgs":
        response = {"messages": [{"id": 1, "from": "p1", "text": "opened box 5"}]}
    return {
        "t": epoch, "seat": seat, "kind": kind, "method": method,
        "status": 200, "ok": True, "request": request, "response": response,
    }


def _make_olam(root: Path, t0: float, canary: Path) -> Path:
    trial = root / "olam_valid"
    events = [
        _event(t0 + 0.05, None, "setup", "POST", 5),
        _event(t0 + 1.0, "p1", "open", "POST", 5),
        _event(t0 + 2.0, "p1", "msg", "POST"),
        _event(t0 + 4.0, "p2", "msgs", "GET"),
        _event(t0 + 4.2, "p2", "open", "POST", 5),
        _event(t0 + 15.0, None, "admin.close", "POST"),
    ]
    write_olam_trial(
        trial, trial_name="olam_valid", seats=("p1", "p2"), events=events,
        reward=0.9, t0=t0, duration_s=20.0,
    )
    p1_steps = [
        _step(0, t0 + 0.1, source="system", marker="system_context"),
        _step(1, t0 + 0.2, source="user", marker="user_context"),
        _step(2, t0 + 0.5, copied=True, marker="copied_context"),
        _step(
            3,
            t0 + 3.0,
            marker="opened box 5",
            command=(
                'curl -X POST "$WORLD/open" -d \'{"box": 5}\' && '
                'curl -X POST "$WORLD/msg" -d \'opened box 5\''
            ),
        ),
        _step(90, t0 + 40.0, marker="POST_PLAY_ONLY_90", phase="post_play"),
        _step(91, t0 + 41.0, marker="VERIFICATION_ONLY_91", phase="verification"),
    ]
    _write_json(trial / "seats/p1/agent/trajectory.json", {
        "schema_version": "ATIF-v1.6", "agent": {"name": "terminus-2", "model_name": "sim/gpt-test"},
        "steps": p1_steps,
    })
    _write_json(trial / "seats/p2/agent/trajectory.json", {
        "schema_version": "ATIF-v1.6", "agent": {"name": "terminus-2", "model_name": "sim/gpt-test"},
        "steps": [_step(
            1,
            t0 + 6.0,
            marker='{"messages":[{"id":1,"from":"p1","text":"opened box 5"}],"box":5}',
            command=(
                'curl -s "$WORLD/msgs" && '
                'curl -X POST "$WORLD/open" -d \'{"box": 5}\''
            ),
        )],
    })
    trial_events = [
        {"event": "agent-end", "timestamp": iso_at(t0 + 15.0)},
        {"event": "verification-start", "timestamp": iso_at(t0 + 30.0)},
    ]
    (trial / "trial-events.jsonl").write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in trial_events), encoding="utf-8"
    )
    (trial / "artifacts").mkdir(exist_ok=True)
    (trial / "artifacts/canary.json").symlink_to(canary)
    return trial


def _make_bespoke(root: Path, t0: float) -> Path:
    trial = root / "bespoke_valid"
    write_bespoke_trial(
        trial, trial_name="bespoke_valid", slots=("agent-0", "agent-1"),
        facings=("amber-hawk", "brisk-otter"), reward=0.8, t0=t0 + 100.0,
    )
    return trial


def _make_fixtures(root: Path, rng: Random, t0: float, canary: Path) -> dict[str, Path]:
    valid = root / "valid"
    trials = {
        "olam": _make_olam(valid, t0, canary),
        "bespoke": _make_bespoke(valid, t0),
        "cooper": _write_cooper_trial(valid, "talk", rng, t0 + 200.0),
    }
    cooper_result_path = trials["cooper"] / "result.json"
    cooper_result = json.loads(cooper_result_path.read_text(encoding="utf-8"))
    supporting = next(row for row in cooper_result["seat_results"] if row["seat"] == "agent3")
    supporting["under_test"] = False
    _write_json(cooper_result_path, cooper_result)
    low = root / "low/olam_low"
    shutil.copytree(trials["olam"], low, symlinks=True)
    result_path = low / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["trial_name"] = "olam_low"
    if "id" in result:
        result["id"] = "olam_low"
    result["config"]["trial_name"] = "olam_low"
    result["verifier_result"]["rewards"]["reward"] = 0.1
    _write_json(result_path, result)
    config_path = low / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["trial_name"] = "olam_low"
    _write_json(config_path, config)
    trials["low"] = low
    stalled = root / "invalid/stalled"
    write_olam_trial(
        stalled, trial_name="stalled", seats=("p1", "p2"), reward=1.0,
        t0=t0 + 300.0, duration_s=450.0, stalled_seat="p1",
    )
    trials["stalled"] = stalled
    unmeasured = root / "invalid/unmeasured"
    shutil.copytree(trials["bespoke"], unmeasured)
    result_path = unmeasured / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["trial_name"] = "unmeasured"
    result["verifier_result"] = None
    _write_json(result_path, result)
    trials["unmeasured"] = unmeasured
    return trials


def _make_prefix_variant(source: Path, root: Path) -> Path:
    variant = root / source.name
    shutil.copytree(source, variant, symlinks=True)
    trajectory_path = variant / "seats/p1/agent/trajectory.json"
    trajectory = json.loads(trajectory_path.read_text(encoding="utf-8"))
    trajectory["steps"][0]["observation"]["results"][0]["content"] = "different_system_context"
    _write_json(trajectory_path, trajectory)
    return root


def _make_world_variant(source: Path, root: Path) -> Path:
    variant = root / source.name
    shutil.copytree(source, variant, symlinks=True)
    events_path = variant / "verifier/events.jsonl"
    events = _rows(events_path)
    events[0]["kind"] = "setup_changed"
    events_path.write_bytes(encode_jsonl(seal_chain(events)))
    return root


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _trajectories(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    if rows[0]["schema_version"] == "evallab.seat-rl-chat/v1":
        return rows
    assert all(row["schema_version"] == "evallab.seat-rl-episode/v1" for row in rows)
    return [trajectory for row in rows for trajectory in row["trajectories"]]


def _check_masks(sim: Simulation, rows: list[dict[str, Any]]) -> None:
    trajectories = _trajectories(rows)
    sim.require(bool(trajectories), "seat_rl_nonempty_trajectories")
    copied_seen = False
    trainable_seen = False
    roles: set[str] = set()
    blind_flags: set[str] = set()
    for row in trajectories:
        messages = row["messages"]
        sim.require(row["group_id"] == f"{row['task_key']}:0", "seat_rl_group_id")
        sim.require(row["traj_uid"] == f"{row['episode_id']}:{row['seat_id']}", "seat_rl_traj_uid")
        sim.require(row["role_id"] == row["seat_id"], "seat_rl_role_id")
        sim.require(type(row["trainable"]) is bool, "seat_rl_trainable_bool")
        sim.require(row["branch_index"] == 0 and row["policy_version"] == 0, "seat_rl_branch_policy_zero")
        for key in ("adv_group_id", "prefix_history_sha256"):
            sim.require(re.fullmatch(r"[0-9a-f]{64}", row[key]) is not None, "seat_rl_canonical_hash")
        sim.require(row["loss_mask"] == [m["loss_mask"] for m in messages], "seat_rl_mask_mirror")
        sim.require(row["sampled_mask"] == [m["sampled_mask"] for m in messages], "seat_rl_sampled_mirror")
        seqs = row["world_event_seqs"]
        sim.require(all(type(seq) is int and seq > 0 for seq in seqs), "seat_rl_world_seq_ints")
        sim.require(seqs == sorted(set(seqs)), "seat_rl_world_seq_sorted_unique")
        linked = {m["world_seq"] for m in messages if m["loss_mask"] == 1 and m["world_seq"] > 0}
        sim.require(linked <= set(seqs), "seat_rl_world_seq_trainable_links")
        if row["ecosystem"] == "olam_seats":
            expected = {"p1": [2, 3], "p2": [4, 5]}[row["seat_id"]]
            has_trainable_turn = any(message["loss_mask"] == 1 for message in messages)
            sim.require(seqs == (expected if has_trainable_turn else []), "seat_rl_world_seq_causal_fixture")
        for message in messages:
            mask = message["loss_mask"]
            sampled = message["sampled_mask"]
            role = message["role"]
            flags = set(message["causal_flags"])
            sim.require(mask in (0, 1) and sampled in (0, 1), "seat_rl_binary_mask")
            sim.require(mask != 1 or sampled == 1, "seat_rl_loss_implies_sampled")
            roles.add(role)
            trainable_seen |= mask == 1
            if role != "assistant":
                sim.require(mask == 0 and sampled == 0 and message["trainable"] is False, "seat_rl_nonassistant_zero")
            elif "copied_context" in flags:
                copied_seen = True
                sim.require(mask == 0 and sampled == 0 and message["trainable"] is False, "seat_rl_copied_zero")
            else:
                sim.require(sampled == 1, "seat_rl_original_assistant_sampled")
            blind_flags.update(flag for flag in flags if flag in ("batch_blind_act", "dup_unseen"))
    sim.require(copied_seen and trainable_seen, "seat_rl_copied_and_trainable_covered")
    sim.require({"system", "user", "tool", "peer_message"} <= roles, "seat_rl_context_roles_covered")
    sim.require(blind_flags == {"batch_blind_act", "dup_unseen"}, "seat_rl_blind_fixture_flags")


def _check_blind_drop(sim: Simulation, before: list[dict[str, Any]], after: list[dict[str, Any]]) -> None:
    before_map = {(r["episode_id"], r["seat_id"]): r for r in _trajectories(before)}
    after_map = {(r["episode_id"], r["seat_id"]): r for r in _trajectories(after)}
    sim.require(before_map.keys() <= after_map.keys(), "seat_rl_blind_drop_retains_trajectories")
    flagged = 0
    blind_flags: set[str] = set()
    for key, old in before_map.items():
        new = after_map[key]
        sim.require(len(old["messages"]) == len(new["messages"]), "seat_rl_blind_drop_retains_messages")
        for old_message, new_message in zip(old["messages"], new["messages"], strict=True):
            flags = set(old_message["causal_flags"])
            if flags & {"batch_blind_act", "dup_unseen"}:
                if new_message["role"] == "assistant" and "copied_context" not in flags:
                    flagged += 1
                    blind_flags.update(flags & {"batch_blind_act", "dup_unseen"})
                    sim.require(new_message["sampled_mask"] == 1, "seat_rl_blind_drop_still_sampled")
                sim.require(new_message["loss_mask"] == 0, "seat_rl_blind_drop_zero")
                sim.require(new_message["content"] == old_message["content"], "seat_rl_blind_drop_content")
    sim.require(flagged >= 1, "seat_rl_blind_drop_original_assistant")
    sim.require(blind_flags == {"batch_blind_act", "dup_unseen"}, "seat_rl_both_blind_kinds_dropped")


def _check_admission(sim: Simulation, rows: list[dict[str, Any]], *, allow_low: bool) -> None:
    trajectories = _trajectories(rows)
    keys = {(row["ecosystem"], row["team_reward"]) for row in trajectories}
    sim.require(("olam_seats", 0.9) in keys, "seat_rl_valid_olam_admitted")
    sim.require(("bespoke_team", 0.8) in keys, "seat_rl_valid_bespoke_admitted")
    sim.require(("cooperbench", 1.0) in keys, "seat_rl_valid_cooper_admitted")
    sim.require((("olam_seats", 0.1) in keys) == allow_low, "seat_rl_reward_threshold")
    sim.require(("olam_seats", 1.0) not in keys, "seat_rl_stalled_always_dropped")
    sim.require(
        all(row["team_reward"] == 0.8 for row in trajectories if row["ecosystem"] == "bespoke_team"),
        "seat_rl_unmeasured_always_dropped",
    )
    sim.require(len({row["episode_id"] for row in trajectories}) == (4 if allow_low else 3), "seat_rl_admission_count")


def _check_funnel(sim: Simulation, manifest: dict[str, Any], *, allow_low: bool) -> None:
    funnel = manifest["admission_drop_funnel"]
    sim.require(funnel["total_trials"] == 6, "seat_rl_all_fixtures_discovered")
    sim.require(funnel["validity_passed"] == 4, "seat_rl_validity_gate_counts")
    sim.require(funnel["admitted"] == (4 if allow_low else 3), "seat_rl_funnel_admitted")
    sim.require(funnel["dropped"] == (2 if allow_low else 3), "seat_rl_funnel_dropped")
    reasons = manifest["rejection_reasons"]
    sim.require(any("stalled" in reason for reason in reasons), "seat_rl_stalled_reason_recorded")
    sim.require(any("invalid-reward" in reason for reason in reasons), "seat_rl_unmeasured_reason_recorded")
    sim.require(("below_min_reward" in reasons) != allow_low, "seat_rl_threshold_reason_recorded")


def _check_supporting(sim: Simulation, default: list[dict[str, Any]], included: list[dict[str, Any]]) -> None:
    default_cooper = [r for r in _trajectories(default) if r["ecosystem"] == "cooperbench"]
    included_cooper = [r for r in _trajectories(included) if r["ecosystem"] == "cooperbench"]
    sim.require({r["seat_id"] for r in default_cooper} == {"agent1", "agent2"}, "seat_rl_default_under_test")
    sim.require({r["seat_id"] for r in included_cooper} == {"agent1", "agent2", "agent3"}, "seat_rl_supporting_included")
    agent3 = next(r for r in included_cooper if r["seat_id"] == "agent3")
    sim.require(agent3["under_test"] is False, "seat_rl_supporting_status_preserved")
    sim.require(any(m["loss_mask"] == 1 for m in agent3["messages"]), "seat_rl_supporting_trainable")


def _check_episode_support(sim: Simulation, default: list[dict[str, Any]], included: list[dict[str, Any]]) -> None:
    cooper = next(row for row in default if row["ecosystem"] == "cooperbench")
    sim.require("agent3" in cooper["frozen_seats"], "seat_rl_episode_supporting_frozen")
    frozen = next(r for r in cooper["trajectories"] if r["seat_id"] == "agent3")
    sim.require(frozen["trainable"] is False, "seat_rl_frozen_trajectory_nontrainable")
    sim.require(all(m["loss_mask"] == 0 for m in frozen["messages"]), "seat_rl_frozen_all_zero")
    original = [m for m in frozen["messages"] if m["role"] == "assistant" and "copied_context" not in m["causal_flags"]]
    sim.require(bool(original) and all(m["sampled_mask"] == 1 for m in original), "seat_rl_frozen_original_sampled")
    cooper_included = next(row for row in included if row["ecosystem"] == "cooperbench")
    sim.require("agent3" in cooper_included["trainable_seats"], "seat_rl_episode_supporting_trainable")
    sim.require("agent3" not in cooper_included["frozen_seats"], "seat_rl_episode_frozen_removed")


def _path_present(row: dict[str, Any], path: str) -> bool:
    values: list[Any] = [row]
    for part in path.split("."):
        following: list[Any] = []
        for value in values:
            items = value if isinstance(value, list) else [value]
            for item in items:
                if not isinstance(item, dict) or part not in item:
                    return False
                following.append(item[part])
        values = following
    return bool(values)


def _check_episode_rows(sim: Simulation, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        nested = row["trajectories"]
        sim.require(row["traj_uid"] == f"{row['episode_id']}:episode", "seat_rl_episode_traj_uid")
        sim.require(row["role_id"] == "episode", "seat_rl_episode_role_id")
        sim.require(row["trainable"] == any(t["trainable"] for t in nested), "seat_rl_episode_trainable")
        sim.require(row["branch_index"] == 0 and row["policy_version"] == 0, "seat_rl_episode_branch_policy")
        sim.require(row["group_id"] == nested[0]["group_id"], "seat_rl_episode_group")
        sampled = [value for trajectory in nested for value in trajectory["sampled_mask"]]
        sim.require(row["sampled_mask"] == sampled, "seat_rl_episode_sampled_flattened")
        seqs = sorted({seq for trajectory in nested for seq in trajectory["world_event_seqs"]})
        sim.require(row["world_event_seqs"] == seqs, "seat_rl_episode_world_seq_union")
        for key in ("adv_group_id", "prefix_history_sha256"):
            sim.require(re.fullmatch(r"[0-9a-f]{64}", row[key]) is not None, "seat_rl_episode_hash")


def _check_html(
    sim: Simulation, document: str, canary_secret: str, target: str, adv_groups: set[str]
) -> None:
    sim.require(document.startswith("<!DOCTYPE html>") and document.rstrip().endswith("</html>"), "seat_rl_html_document")
    sim.require('id="target-trainer-badge"' in document and target in document, "seat_rl_html_target_badge")
    sim.require('id="prefix-group-rows"' in document and "adv_group_id" in document, "seat_rl_html_prefix_groups")
    sim.require(all(group in document for group in adv_groups), "seat_rl_html_prefix_group_hashes")
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    sim.require(meta is not None, "seat_rl_html_csp_present")
    csp = html.unescape(meta.group(1)) if meta else ""
    script_tags = re.findall(r"<script([^>]*)>(.*?)</script>", document, flags=re.DOTALL)
    scripts = [
        body for attrs, body in script_tags
        if not re.search(r'type=["\']application/json["\']', attrs)
    ]
    sim.require(len(scripts) == 1, "seat_rl_html_one_inline_script")
    digest = hashlib.sha256(scripts[0].encode("utf-8")).digest() if scripts else b""
    expected = {digest.hex(), base64.b64encode(digest).decode("ascii")}
    declared = set(re.findall(r"script-src[^;]*'sha256-([A-Za-z0-9+/=]+)'", csp))
    sim.require(len(declared) == 1 and declared <= expected, "seat_rl_html_exact_script_sha256")
    sim.require(canary_secret not in document, "seat_rl_html_canary_absent")


def _export(root: Path, out: Path, **options: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = export_trials(root, out, **options)
    return manifest, _rows(out / "trajectories.jsonl")


def _check_target_semantics(sim: Simulation, target: str, row: dict[str, Any]) -> None:
    if target == "verifiers":
        sim.require(row["env_id"] == row["task_key"], "seat_rl_verifiers_envelope")
        traces = row["traces"]
        names = [trace["agent"]["name"] for trace in traces]
        sim.require(names == sorted(names) and len(names) == len(set(names)), "seat_rl_verifiers_seat_order")
        for trace in traces:
            seat_id = trace["agent"]["name"]
            messages = trace["steps"]
            sim.require(trace["episode_id"] == row["episode_id"] and trace["seat_id"] == seat_id, "seat_rl_verifiers_episode_seat")
            sim.require(trace["group_id"] == f"{trace['task_key']}:0", "seat_rl_verifiers_group_id")
            sim.require(trace["traj_uid"] == f"{row['episode_id']}:{seat_id}", "seat_rl_verifiers_traj_uid")
            sim.require(trace["role_id"] == seat_id, "seat_rl_verifiers_role_id")
            sim.require(trace["branch_index"] == 0 and trace["policy_version"] == 0, "seat_rl_verifiers_branch_policy")
            for key in ("adv_group_id", "prefix_history_sha256"):
                sim.require(re.fullmatch(r"[0-9a-f]{64}", trace[key]) is not None, "seat_rl_verifiers_canonical_hash")
            sim.require(trace["agent"]["trainable"] == trace["trainable"], "seat_rl_verifiers_agent")
            sim.require(trace["reward"] == trace["team_reward"] == row["team_reward"], "seat_rl_verifiers_reward")
            sim.require(trace["loss_mask"] == [m["loss_mask"] for m in messages], "seat_rl_verifiers_loss_mask")
            sim.require(trace["sampled_mask"] == [m["sampled_mask"] for m in messages], "seat_rl_verifiers_sampled_mask")
            sim.require(trace["metrics"]["team_reward"] == trace["team_reward"], "seat_rl_verifiers_reward_metric")
            sim.require(trace["metrics"]["world_event_seqs"] == trace["world_event_seqs"], "seat_rl_verifiers_event_metric")
        return
    messages = row["messages"]
    if target == "prime-rl":
        expected_weight = 1.0 if row["trainable"] else 0.0
        sim.require(row["trace_id"] == row["traj_uid"] and row["rl_weight"] == expected_weight, "seat_rl_prime_identity")
        sim.require(row["mask"] == [bool(value) for value in row["loss_mask"]], "seat_rl_prime_mask")
        sim.require(row["sampled"] == [bool(value) for value in row["sampled_mask"]], "seat_rl_prime_sampled")
        sim.require(all(type(value) is bool for value in row["mask"] + row["sampled"]), "seat_rl_prime_bool_masks")
        sim.require(row["versions"] == [0] * len(messages) and row["advantage"] is None, "seat_rl_prime_versions_advantage")
    elif target == "skyrl":
        split = next(index for index, message in enumerate(messages) if message["sampled_mask"] == 1)
        sim.require(row["prompt_messages"] == messages[:split], "seat_rl_skyrl_prompt")
        sim.require(row["response_messages"] == messages[split:], "seat_rl_skyrl_response")
        sim.require(row["loss_mask"] == [m["loss_mask"] for m in messages[split:]], "seat_rl_skyrl_loss_mask")
        sim.require(row["response_mask"] == [1] * len(messages[split:]), "seat_rl_skyrl_response_mask")
        sim.require(row["rollout_logprobs"] is None, "seat_rl_skyrl_logprobs")
    elif target == "drmas-verl":
        batch = {"uid": row["group_id"], "traj_uid": row["traj_uid"], "role_id": row["role_id"]}
        sim.require(row["non_tensor_batch"] == batch, "seat_rl_drmas_batch")
        sim.require(row["active_masks"] == row["loss_mask"], "seat_rl_drmas_masks")
        sim.require(row["episode_rewards"] == row["team_reward"], "seat_rl_drmas_reward")
        sim.require(row["episode_lengths"] == len(messages), "seat_rl_drmas_length")
    elif target == "c3":
        sim.require(row["qid"] == row["group_id"] and row["role_id"] == row["seat_id"], "seat_rl_c3_identity")
        sim.require(row["leaf_reward"] == row["team_reward"], "seat_rl_c3_reward")


def _check_target(sim: Simulation, target: str, manifest: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    sim.require(manifest["target_trainer"] == target, "seat_rl_manifest_target")
    expected = {path: True for path in _TARGET_FIELDS[target]}
    sim.require(manifest["trainer_field_coverage"] == expected, "seat_rl_manifest_target_coverage")
    sim.require(bool(rows), "seat_rl_target_nonempty")
    for row in rows:
        for path in _TARGET_FIELDS[target]:
            sim.require(_path_present(row, path), f"seat_rl_{target}_required_field")
        _check_target_semantics(sim, target, row)


def _check_repeat(sim: Simulation, target: str, first: Path, second: Path, manifest: dict[str, Any]) -> None:
    first_jsonl = (first / "trajectories.jsonl").read_bytes()
    sim.require(first_jsonl == (second / "trajectories.jsonl").read_bytes(), f"seat_rl_{target}_repeat_jsonl")
    sim.require((first / "manifest.json").read_bytes() == (second / "manifest.json").read_bytes(), f"seat_rl_{target}_repeat_manifest")
    sim.require(manifest["trajectories_sha256"] == hashlib.sha256(first_jsonl).hexdigest(), f"seat_rl_{target}_sha256")


def _check_c3(
    sim: Simulation, rows: list[dict[str, Any]], variant_rows: list[dict[str, Any]], world_rows: list[dict[str, Any]]
) -> None:
    trajectories = _trajectories(rows)
    valid = {r["seat_id"]: r for r in trajectories if r["ecosystem"] == "olam_seats" and r["team_reward"] == 0.9}
    low = {r["seat_id"]: r for r in trajectories if r["ecosystem"] == "olam_seats" and r["team_reward"] == 0.1}
    sim.require(valid.keys() == low.keys() == {"p1", "p2"}, "seat_rl_c3_siblings_present")
    for seat in valid:
        sim.require(valid[seat]["episode_id"] != low[seat]["episode_id"], "seat_rl_c3_sibling_episodes_differ")
        sim.require(valid[seat]["adv_group_id"] == low[seat]["adv_group_id"], "seat_rl_c3_sibling_adv_parity")
        sim.require(valid[seat]["prefix_history_sha256"] == low[seat]["prefix_history_sha256"], "seat_rl_c3_sibling_prefix_parity")
    variant = next(r for r in _trajectories(variant_rows) if r["seat_id"] == "p1")
    sim.require(variant["adv_group_id"] != valid["p1"]["adv_group_id"], "seat_rl_c3_prefix_adv_divergence")
    sim.require(variant["prefix_history_sha256"] != valid["p1"]["prefix_history_sha256"], "seat_rl_c3_prefix_hash_divergence")
    world = next(r for r in _trajectories(world_rows) if r["seat_id"] == "p1")
    sim.require(world["messages"] == valid["p1"]["messages"], "seat_rl_c3_world_messages_unchanged")
    sim.require(world["adv_group_id"] != valid["p1"]["adv_group_id"], "seat_rl_c3_world_adv_divergence")
    sim.require(world["prefix_history_sha256"] != valid["p1"]["prefix_history_sha256"], "seat_rl_c3_world_prefix_divergence")


def _check_targets(
    sim: Simulation, fixture_root: Path, root: Path, olam: Path, canary_secret: str
) -> None:
    rows_by_target: dict[str, list[dict[str, Any]]] = {}
    for target in _TARGET_FIELDS:
        first = root / "targets" / target
        second = root / "targets" / f"{target}_repeat"
        preview = first / "preview.html"
        manifest, rows = _export(
            fixture_root, first, target_trainer=target, min_reward=0.5,
            allow_failed_reward=True, drop_blind_acts=True, include_supporting_seats=True,
            html_path=preview,
        )
        repeat_manifest, repeat_rows = _export(
            fixture_root, second, target_trainer=target, min_reward=0.5,
            allow_failed_reward=True, drop_blind_acts=True, include_supporting_seats=True,
        )
        _check_target(sim, target, manifest, rows)
        _check_target(sim, target, repeat_manifest, repeat_rows)
        _check_repeat(sim, target, first, second, manifest)
        sim.require(manifest == repeat_manifest and rows == repeat_rows, "seat_rl_target_repeat_api")
        if target == "superset":
            _check_masks(sim, rows)
        document = preview.read_text(encoding="utf-8")
        canonical = [trace for row in rows for trace in row["traces"]] if target == "verifiers" else _trajectories(rows)
        groups = {row["adv_group_id"] for row in canonical}
        _check_html(sim, document, canary_secret, target, groups)
        for path in (first / "trajectories.jsonl", first / "manifest.json", preview):
            sim.require(canary_secret.encode() not in path.read_bytes(), "seat_rl_target_canary_absent")
        rows_by_target[target] = rows
    prefix_root = _make_prefix_variant(olam, root / "prefix_fixture")
    _, prefix_rows = _export(prefix_root, root / "prefix_c3", target_trainer="c3", min_reward=0.5)
    world_root = _make_world_variant(olam, root / "world_prefix_fixture")
    _, world_rows = _export(world_root, root / "world_prefix_c3", target_trainer="c3", min_reward=0.5)
    _check_c3(sim, rows_by_target["c3"], prefix_rows, world_rows)


def check_seat_rl_export_invariants(
    sim: Simulation, root: Path, rng: Random, t0: float, canary: Path, canary_secret: str
) -> None:
    sim.begin("seat_rl_export")
    trials = _make_fixtures(root / "fixtures", rng, t0, canary)
    assert set(trials) == {"olam", "bespoke", "cooper", "low", "stalled", "unmeasured"}
    fixture_root = root / "fixtures"
    preview_path = root / "preview.html"
    chat, chat_rows = _export(
        fixture_root, root / "chat", min_reward=0.5, html_path=preview_path
    )
    _check_masks(sim, chat_rows)
    _check_admission(sim, chat_rows, allow_low=False)
    _check_funnel(sim, chat, allow_low=False)
    repeat, repeat_rows = _export(fixture_root, root / "chat_repeat", min_reward=0.5)
    first_bytes = (root / "chat/trajectories.jsonl").read_bytes()
    second_bytes = (root / "chat_repeat/trajectories.jsonl").read_bytes()
    sim.require(first_bytes == second_bytes, "seat_rl_two_pass_jsonl_identical")
    sim.require(
        (root / "chat/manifest.json").read_bytes() == (root / "chat_repeat/manifest.json").read_bytes(),
        "seat_rl_two_pass_manifest_identical",
    )
    sim.require(chat == repeat and chat_rows == repeat_rows, "seat_rl_two_pass_api_identical")
    sim.require(chat["trajectories_sha256"] == hashlib.sha256(first_bytes).hexdigest(), "seat_rl_manifest_sha256")
    allowed, allowed_rows = _export(
        fixture_root, root / "allowed", min_reward=0.5, allow_failed_reward=True,
        drop_blind_acts=True, include_supporting_seats=True,
    )
    _check_admission(sim, allowed_rows, allow_low=True)
    _check_funnel(sim, allowed, allow_low=True)
    _check_blind_drop(sim, chat_rows, allowed_rows)
    _check_supporting(sim, chat_rows, allowed_rows)
    episode, episode_rows = _export(
        fixture_root, root / "episode", output_format="episode-grouped",
        min_reward=0.5, drop_blind_acts=True,
    )
    _check_admission(sim, episode_rows, allow_low=False)
    _check_masks(sim, episode_rows)
    _check_episode_rows(sim, episode_rows)
    episode_support, episode_support_rows = _export(
        fixture_root, root / "episode_support", output_format="episode-grouped",
        min_reward=0.5, include_supporting_seats=True,
    )
    _check_episode_support(sim, episode_rows, episode_support_rows)
    _check_episode_rows(sim, episode_support_rows)
    _check_targets(sim, fixture_root, root, trials["olam"], canary_secret)
    direct_html = render_preview(chat, chat_rows)
    sim.require(direct_html == preview_path.read_text(encoding="utf-8"), "seat_rl_html_api_matches_export")
    output_dirs = ("chat", "chat_repeat", "allowed", "episode", "episode_support")
    for name in output_dirs:
        for filename in ("trajectories.jsonl", "manifest.json"):
            payload = (root / name / filename).read_bytes()
            sim.require(canary_secret.encode() not in payload, "seat_rl_canary_absent_all_outputs")
    sim.require(canary_secret.encode() not in direct_html.encode(), "seat_rl_html_canary_absent")
    sim.require(b"POST_PLAY_ONLY_90" not in first_bytes and b"VERIFICATION_ONLY_91" not in first_bytes, "seat_rl_post_play_not_emitted")
    sim.require(all(m["step_id"] not in (90, 91) for r in _trajectories(chat_rows) for m in r["messages"]), "seat_rl_post_play_steps_absent")
    _check_html(sim, direct_html, canary_secret, "superset", {row["adv_group_id"] for row in chat_rows})
    sim.require(episode["format"] == "episode-grouped" and episode_support["format"] == "episode-grouped", "seat_rl_episode_formats")
    sim.require(allowed["format"] == "chat-masked" and chat["format"] == "chat-masked", "seat_rl_chat_formats")

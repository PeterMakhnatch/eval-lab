from __future__ import annotations

import hashlib
import json
from typing import Any

TARGET_TRAINERS = frozenset({"superset", "verifiers", "prime-rl", "skyrl", "drmas-verl", "c3"})
REQUIRED_FIELDS = {
    "superset": ("group_id", "traj_uid", "role_id", "trainable", "branch_index", "adv_group_id",
                 "policy_version", "sampled_mask", "world_event_seqs"),
    "verifiers": ("env_id", "traces.agent.name", "traces.agent.trainable", "traces.reward",
                  "traces.metrics", "traces.steps"),
    "prime-rl": ("trace_id", "branch_index", "mask", "sampled", "versions", "advantage", "rl_weight"),
    "skyrl": ("prompt_messages", "response_messages", "loss_mask", "response_mask", "rollout_logprobs"),
    "drmas-verl": ("non_tensor_batch.uid", "non_tensor_batch.traj_uid", "non_tensor_batch.role_id",
                   "active_masks", "episode_rewards", "episode_lengths"),
    "c3": ("adv_group_id", "qid", "role_id", "leaf_reward", "prefix_history_sha256"),
}
_MAX_MESSAGES = 300_000
_MAX_TRAJECTORIES = 100_000
_MAX_COVERAGE_NODES = 1_000_000
_UNSTABLE_WORLD_KEYS = frozenset({
    "ts", "ts_epoch", "time", "timestamp", "epoch", "createdat", "updatedat", "requestid",
    "trial", "trialid", "trialname", "episode", "episodeid", "episodename",
})


def _unstable_world_key(key: object) -> bool:
    normalized = str(key).lower().replace("-", "_").replace(" ", "_")
    return (normalized in _UNSTABLE_WORLD_KEYS or "request_id" in normalized or "trial_id" in normalized
            or "trial_name" in normalized or "episode_id" in normalized or "episode_name" in normalized
            or normalized.endswith(("_at", "_time", "_timestamp", "_ts", "_epoch")))


def _stable_detail(value: Any) -> Any:
    if not isinstance(value, (dict, list)):
        return value
    result: Any = {} if isinstance(value, dict) else []
    pending = [(value, result)]
    visited = 0
    while pending:
        source, target = pending.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, item in items:
            visited += 1
            assert visited <= 100_000
            if isinstance(source, dict) and _unstable_world_key(key):
                continue
            child = {} if isinstance(item, dict) else [] if isinstance(item, list) else None
            stored = child if child is not None else item
            if isinstance(target, dict):
                target[str(key)] = stored
            else:
                target.append(stored)
            if child is not None:
                pending.append((item, child))
    return result


def _canonical_hash(value: dict[str, Any]) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                         allow_nan=False).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _prefix_identity(messages: list[dict[str, Any]],
                     world_events: list[dict[str, Any]]) -> dict[str, Any]:
    first_action = next((i for i, message in enumerate(messages)
                         if message["role"] == "assistant" and message["sampled_mask"] == 1), len(messages))
    prefix = messages[:first_action]
    keys = [(event["source_format"], event["seq"]) for event in world_events]
    assert len(keys) <= 200_000 and keys == sorted(keys) and len(keys) == len(set(keys))
    world_state: list[dict[str, Any]] = []
    for event in world_events:
        stable = dict(event)
        stable["detail"] = _stable_detail(event.get("detail", {}))
        for field in ("recipients", "fetched_msg_ids", "files"):
            stable[field] = sorted(event[field])
        world_state.append(stable)
    return {"messages": prefix, "world_state": world_state}


def canonicalize_trajectory(row: dict[str, Any], *, trainable: bool, group_id: str,
                            world_event_seqs: list[int],
                            world_events: list[dict[str, Any]]) -> dict[str, Any]:
    messages = row["messages"]
    assert len(messages) <= _MAX_MESSAGES
    sampled_mask = [message["sampled_mask"] for message in messages]
    loss_mask = [message["loss_mask"] for message in messages]
    assert len(sampled_mask) == len(loss_mask) == len(messages)
    assert all(sampled in (0, 1) for sampled in sampled_mask)
    assert all(loss in (0, 1) and loss <= sampled for loss, sampled in zip(loss_mask, sampled_mask, strict=True))
    assert all(message["sampled_mask"] == 0 for message in messages if message["role"] != "assistant")
    assert all(type(seq) is int for seq in world_event_seqs)
    assert world_event_seqs == sorted(set(world_event_seqs))
    prefix = _prefix_identity(messages, world_events)
    row.update({
        "group_id": group_id,
        "traj_uid": f"{row['episode_id']}:{row['seat_id']}",
        "role_id": row["seat_id"],
        "trainable": trainable,
        "branch_index": 0,
        "policy_version": 0,
        "sampled_mask": sampled_mask,
        "world_event_seqs": world_event_seqs,
        "prefix_history_sha256": _canonical_hash(prefix),
        "adv_group_id": _canonical_hash({"task_key": row["task_key"], **prefix}),
    })
    return row


def canonicalize_episode(row: dict[str, Any]) -> dict[str, Any]:
    trajectories = row["trajectories"]
    assert 0 < len(trajectories) <= _MAX_TRAJECTORIES
    prefixes = [trajectory["prefix_history_sha256"] for trajectory in trajectories]
    sampled_mask = [sampled for trajectory in trajectories for sampled in trajectory["sampled_mask"]]
    world_event_seqs = sorted({seq for trajectory in trajectories for seq in trajectory["world_event_seqs"]})
    assert len(sampled_mask) <= _MAX_MESSAGES * len(trajectories)
    row.update({
        "group_id": trajectories[0]["group_id"],
        "traj_uid": f"{row['episode_id']}:episode",
        "role_id": "episode",
        "trainable": any(trajectory["trainable"] for trajectory in trajectories),
        "branch_index": 0,
        "policy_version": 0,
        "sampled_mask": sampled_mask,
        "world_event_seqs": world_event_seqs,
        "prefix_history_sha256": _canonical_hash({"prefixes": prefixes}),
        "adv_group_id": _canonical_hash({"task_key": row["task_key"], "prefixes": prefixes}),
    })
    return row


def _messages(row: dict[str, Any]) -> list[dict[str, Any]]:
    messages = row.get("messages")
    if isinstance(messages, list):
        assert len(messages) <= _MAX_MESSAGES
        return messages
    trajectories = row.get("trajectories", [])
    assert len(trajectories) <= _MAX_TRAJECTORIES
    flattened = [message for trajectory in trajectories for message in trajectory["messages"]]
    assert len(flattened) <= _MAX_MESSAGES * len(trajectories)
    return flattened


def _loss_mask(row: dict[str, Any]) -> list[int]:
    mask = row.get("loss_mask")
    if isinstance(mask, list):
        return mask
    return [loss for trajectory in row.get("trajectories", []) for loss in trajectory["loss_mask"]]


def _trace(row: dict[str, Any]) -> dict[str, Any]:
    trace = dict(row)
    trace.update({
        "agent": {"name": row["seat_id"], "trainable": row["trainable"]},
        "reward": row["team_reward"],
        "metrics": {"team_reward": row["team_reward"], "world_event_seqs": row["world_event_seqs"]},
        "steps": row["messages"],
        "loss_mask": row["loss_mask"],
        "sampled_mask": row["sampled_mask"],
    })
    return trace


def _adapt_verifiers(row: dict[str, Any]) -> dict[str, Any]:
    trajectories = row.get("trajectories")
    traces = [_trace(trajectory) for trajectory in trajectories] if isinstance(trajectories, list) else [_trace(row)]
    row.update({"env_id": row["task_key"], "traces": traces})
    return row


def _chat_verifiers_envelope(trajectories: list[dict[str, Any]]) -> dict[str, Any]:
    first = trajectories[0]
    return {
        "schema_version": "evallab.seat-rl-episode/v1",
        "episode_id": first["episode_id"], "task_key": first["task_key"],
        "ecosystem": first["ecosystem"], "team_reward": first["team_reward"],
        "trainable_seats": [row["seat_id"] for row in trajectories if row["trainable"]],
        "frozen_seats": [row["seat_id"] for row in trajectories if not row["trainable"]],
        "trajectories": trajectories,
    }


def _adapt_verifiers_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    envelopes: dict[str, dict[str, Any]] = {}
    for row in rows:
        episode_id = row["episode_id"]
        trajectories = row.get("trajectories")
        grouped.setdefault(episode_id, []).extend(trajectories if isinstance(trajectories, list) else [row])
        if isinstance(trajectories, list):
            envelopes.setdefault(episode_id, row)
    adapted_rows: list[dict[str, Any]] = []
    for episode_id, episode_trajectories in grouped.items():
        trajectories = sorted(episode_trajectories, key=lambda row: row["seat_id"])
        envelope = dict(envelopes[episode_id]) if episode_id in envelopes else _chat_verifiers_envelope(trajectories)
        envelope["trajectories"] = trajectories
        canonicalize_episode(envelope)
        adapted = _adapt_verifiers(envelope)
        adapted_rows.append(adapted)
    return adapted_rows


def _adapt_prime_rl(row: dict[str, Any]) -> dict[str, Any]:
    messages = _messages(row)
    row.update({
        "trace_id": row["traj_uid"],
        "mask": [bool(loss) for loss in _loss_mask(row)],
        "sampled": [bool(sampled) for sampled in row["sampled_mask"]],
        "versions": [row["policy_version"] for _ in messages],
        "advantage": None,
        "rl_weight": 1.0 if row["trainable"] else 0.0,
    })
    assert len(row["mask"]) == len(row["sampled"]) == len(row["versions"]) == len(messages)
    return row


def _adapt_skyrl(row: dict[str, Any]) -> dict[str, Any]:
    messages = _messages(row)
    split = next((i for i, message in enumerate(messages)
                  if message["role"] == "assistant" and message["sampled_mask"] == 1), len(messages))
    responses = messages[split:]
    loss_mask = _loss_mask(row)[split:]
    row.update({
        "prompt_messages": messages[:split],
        "response_messages": responses,
        "loss_mask": loss_mask,
        "response_mask": [1 for _ in responses],
        "rollout_logprobs": None,
    })
    assert len(loss_mask) == len(responses) == len(row["response_mask"])
    return row


def _adapt_drmas_verl(row: dict[str, Any]) -> dict[str, Any]:
    row.update({
        "non_tensor_batch": {"uid": row["group_id"], "traj_uid": row["traj_uid"], "role_id": row["role_id"]},
        "active_masks": _loss_mask(row),
        "episode_rewards": row["team_reward"],
        "episode_lengths": len(_messages(row)),
    })
    assert len(row["active_masks"]) == row["episode_lengths"]
    return row


def _adapt_c3(row: dict[str, Any]) -> dict[str, Any]:
    row.update({"qid": row["group_id"], "leaf_reward": row["team_reward"]})
    return row


def _adapt_trajectory(row: dict[str, Any], target: str) -> dict[str, Any]:
    adapted = dict(row)
    if target == "verifiers":
        return _adapt_verifiers(adapted)
    if target == "prime-rl":
        return _adapt_prime_rl(adapted)
    if target == "skyrl":
        return _adapt_skyrl(adapted)
    if target == "drmas-verl":
        return _adapt_drmas_verl(adapted)
    assert target == "c3"
    return _adapt_c3(adapted)


def adapt_rows(rows: list[dict[str, Any]], target: str) -> list[dict[str, Any]]:
    assert target in TARGET_TRAINERS and len(rows) <= 50_000 * _MAX_TRAJECTORIES
    if target == "superset":
        return rows
    if target == "verifiers":
        return _adapt_verifiers_rows(rows)
    adapted_rows: list[dict[str, Any]] = []
    for row in rows:
        trajectories = row.get("trajectories")
        adapted = _adapt_trajectory(row, target)
        if isinstance(trajectories, list):
            assert len(trajectories) <= _MAX_TRAJECTORIES
            adapted["trajectories"] = [_adapt_trajectory(trajectory, target) for trajectory in trajectories]
        adapted_rows.append(adapted)
    return adapted_rows


def _path_present(row: dict[str, Any], path: str) -> bool:
    pending: list[tuple[Any, tuple[str, ...]]] = [(row, tuple(path.split(".")))]
    visited = 0
    while pending:
        value, parts = pending.pop()
        visited += 1
        assert visited <= _MAX_COVERAGE_NODES
        if not parts:
            continue
        if isinstance(value, list):
            pending.extend((item, parts) for item in value)
            continue
        if not isinstance(value, dict) or parts[0] not in value:
            return False
        pending.append((value[parts[0]], parts[1:]))
    return True


def trainer_field_coverage(rows: list[dict[str, Any]], target: str) -> dict[str, bool]:
    assert target in TARGET_TRAINERS and len(rows) <= 50_000
    return {path: all(_path_present(row, path) for row in rows) for path in REQUIRED_FIELDS[target]}

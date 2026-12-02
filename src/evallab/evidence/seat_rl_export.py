from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from worldwatch.detectors import run_detectors
from worldwatch.model import InputError
from worldwatch.validity import classify_trial_validity

from ._forensics_join import StepEventLink, join_steps_and_events
from ._forensics_metrics import (
    compute_duplicate_actions,
    compute_unread_at_action,
    happened_before,
    log_group,
)
from ._forensics_rules import step_observation_corpus
from ._multiagent_io import MemberRecord, NormalizedAtifStep, read_json_object, safe_regular_file
from ._seat_rl_trainers import (
    TARGET_TRAINERS,
    adapt_rows,
    canonicalize_episode,
    canonicalize_trajectory,
    trainer_field_coverage,
)
from ._seatlab_scrub import canonical_sha256, scrub_text
from .multiagent_adapter import (
    NormalizedMultiAgentTrial,
    discover_trial_dirs,
    read_multiagent_trial,
)
from .world_events import NormalizedWorldEvent, WorldEventLog, load_world_events

_FORMATS = frozenset({"chat-masked", "episode-grouped"})
_ACTION_KINDS = frozenset({"world_action", "artifact_write"})
_READ_KINDS = frozenset({"world_read", "message_fetch"})
_ROLES = {"system": "system", "user": "user", "agent": "assistant", "tool": "tool"}
_WW_ECOSYSTEM = {
    "olam_seats": "olam", "single_agent": "olam", "bespoke_team": "bespoke",
    "cooperbench": "cooperbench", "agent_system": "agent_system",
}
_WORLD_EVENT_FIELDS = (
    "source_format", "seq", "actor", "kind", "target", "msg_id", "recipients", "visibility", "accepted",
    "phase", "raw_kind", "fetched_msg_ids", "text", "action_signature", "files", "branch", "commit_sha", "detail",
)

class _Scrubber:
    def __init__(self) -> None:
        self.changed = 0

    def clean(self, value: object, *, max_chars: int = 12_000) -> str:
        original = str(value) if value is not None else ""
        cleaned = scrub_text(original, max_chars=max_chars)
        self.changed += int(cleaned != original)
        return cleaned

def _share(part: int, total: int) -> float:
    value = part / total if total else 0.0
    assert math.isfinite(value)
    return round(value, 8)

def _mask_stats(messages: list[dict[str, Any]]) -> dict[str, Any]:
    trainable = [m for m in messages if m["loss_mask"] == 1]
    masked = [m for m in messages if m["loss_mask"] == 0]
    train_chars = sum(len(str(m["content"])) for m in trainable)
    mask_chars = sum(len(str(m["content"])) for m in masked)
    total, chars = len(messages), train_chars + mask_chars
    assert len(trainable) + len(masked) == total
    return {
        "total_turns": total, "trainable_turns": len(trainable), "masked_turns": len(masked),
        "total_chars": chars, "trainable_chars": train_chars, "masked_chars": mask_chars,
        "trainable_turn_share": _share(len(trainable), total),
        "masked_turn_share": _share(len(masked), total),
        "trainable_char_share": _share(train_chars, chars),
        "masked_char_share": _share(mask_chars, chars),
    }

def _episode_id(trial: NormalizedMultiAgentTrial) -> str:
    if trial.trial_id:
        return trial.trial_id
    identity = {
        "ecosystem": trial.ecosystem, "task_name": trial.task_name or "",
        "task_checksum": trial.task_checksum or "", "trial_name": trial.trial_name,
    }
    return f"episode-{canonical_sha256(identity)[:24]}"

def _seed_group(trial_dir: Path) -> str:
    sources: list[dict[str, Any]] = []
    for filename in ("config.json", "result.json"):
        doc, error = read_json_object(safe_regular_file(trial_dir, filename))
        if error is not None or doc is None:
            continue
        sources.append(doc)
        sources.extend(doc[key] for key in ("metadata", "task", "agent", "config", "harness")
                       if isinstance(doc.get(key), dict))
    for key in ("seed_group", "seed"):
        for source in sources:
            value = source.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
                return str(value)
    return "0"

def _primary_reward(trial: NormalizedMultiAgentTrial, validity: dict[str, Any]) -> float | None:
    raw = validity.get("reward")
    if raw is None and trial.rewards:
        raw = trial.rewards.get("reward")
        if raw is None and len(trial.rewards) == 1:
            raw = next(iter(trial.rewards.values()))
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None

def _step_annotations(trial_dir: Path, members: list[MemberRecord]) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    copied: dict[str, set[int]] = {}
    excluded: dict[str, set[int]] = {}
    for member in members:
        if not member.trajectory_path:
            continue
        path = safe_regular_file(trial_dir, *Path(member.trajectory_path).parts)
        doc, error = read_json_object(path)
        if error is not None or doc is None or not isinstance(doc.get("steps"), list):
            continue
        member_copied: set[int] = set()
        member_excluded: set[int] = set()
        for step in doc["steps"][:100_000]:
            if not isinstance(step, dict) or type(step.get("step_id")) is not int:
                continue
            if step.get("is_copied_context") is True:
                member_copied.add(step["step_id"])
            if step.get("phase") in ("post_play", "verification"):
                member_excluded.add(step["step_id"])
        copied[member.member_id] = member_copied
        excluded[member.member_id] = member_excluded
    return copied, excluded

def _play_events(world: WorldEventLog) -> tuple[list[NormalizedWorldEvent], list[NormalizedWorldEvent]]:
    events = [ev for ev in world.events if ev.phase not in ("post_play", "verification") and not ev.late]
    git = [ev for ev in world.git_events if ev.phase not in ("post_play", "verification") and not ev.late]
    if world.end_of_play_ts_epoch is not None:
        cutoff = world.end_of_play_ts_epoch
        events = [ev for ev in events if ev.ts_epoch is None or ev.ts_epoch <= cutoff]
        git = [ev for ev in git if ev.ts_epoch is None or ev.ts_epoch <= cutoff]
    return events, git

def _event_before(earlier: NormalizedWorldEvent, later: NormalizedWorldEvent) -> bool:
    if earlier.ts_epoch is not None and later.ts_epoch is not None and earlier.ts_epoch != later.ts_epoch:
        return earlier.ts_epoch < later.ts_epoch
    return happened_before(earlier, later)

def _post_for_fetch(posts: list[NormalizedWorldEvent], group: str, msg_id: str, fetch: NormalizedWorldEvent) -> NormalizedWorldEvent | None:
    matched: NormalizedWorldEvent | None = None
    for post in posts:
        if (log_group(post.source_format) == group and post.msg_id == msg_id
                and _event_before(post, fetch) and (matched is None or _event_before(matched, post))):
            matched = post
    return matched

def _first_fetches(events: list[NormalizedWorldEvent], roster: set[str]) -> dict[tuple[str, str, str], NormalizedWorldEvent]:
    first: dict[tuple[str, str, str], NormalizedWorldEvent] = {}
    for ev in events:
        if ev.actor not in roster or not ev.accepted:
            continue
        for msg_id in ev.fetched_msg_ids:
            key = (ev.actor, log_group(ev.source_format), msg_id)
            current = first.get(key)
            if current is None or _event_before(ev, current):
                first[key] = ev
    return first

def _evidence_state(trial: NormalizedMultiAgentTrial, world: WorldEventLog) -> dict[str, Any]:
    roster = {m.member_id for m in trial.members}
    steps = {mid: trial.member_steps.get(mid, []) for mid in roster}
    links, event_to_step = join_steps_and_events(steps, world.events, world.git_events, roster)
    events, git = _play_events(world)
    in_play = [*events, *git]
    by_key = {(ev.source_format, ev.seq): ev for ev in in_play}
    posts = [ev for ev in events if ev.kind == "message_post" and ev.accepted
             and ev.actor in roster and ev.msg_id is not None]
    actions = [ev for ev in in_play if ev.kind in _ACTION_KINDS and ev.accepted and ev.actor in roster]
    first_fetch = _first_fetches(events, roster)
    *_, unread_by_action = compute_unread_at_action(actions, posts, first_fetch)
    _, _, informed, duplicates = compute_duplicate_actions(actions, posts, first_fetch, in_play_events=events)
    unseen_pairs = {(d["actor"], d["seq"]) for d in duplicates if not d["informed"]}
    unseen = {(ev.source_format, ev.seq) for ev in actions if ev.actor is not None
              and (ev.actor, ev.seq) in unseen_pairs and (ev.source_format, ev.seq) not in informed}
    duplicate_keys = {(ev.source_format, ev.seq) for ev in actions if ev.actor is not None
                      and (ev.actor, ev.seq) in {(d["actor"], d["seq"]) for d in duplicates}}
    unread = {key: len(unread_by_action.get(id(ev), [])) for key, ev in by_key.items()
              if ev.kind in _ACTION_KINDS}
    return {"links": links, "event_to_step": event_to_step, "by_key": by_key, "posts": posts,
            "actions": actions, "first_fetch": first_fetch, "unread": unread, "unseen": unseen,
            "duplicate_keys": duplicate_keys, "end_of_play": world.end_of_play_ts_epoch,
            "all_linked": {(link.member_id, link.step_id) for link in links}}

def _step_events(links: list[StepEventLink], by_key: dict[tuple[str, int], NormalizedWorldEvent]) -> dict[tuple[str, int], list[NormalizedWorldEvent]]:
    grouped: dict[tuple[str, int], list[NormalizedWorldEvent]] = defaultdict(list)
    for link in links:
        event = by_key.get((link.event_source, link.event_seq))
        if event is not None:
            grouped[(link.member_id, link.step_id)].append(event)
    for events in grouped.values():
        events.sort(key=lambda ev: (ev.source_format, ev.seq))
    return grouped

def _blind_steps(step_events: dict[tuple[str, int], list[NormalizedWorldEvent]], unseen: set[tuple[str, int]]) -> dict[tuple[str, int], set[str]]:
    flags: dict[tuple[str, int], set[str]] = defaultdict(set)
    for key, events in step_events.items():
        actions = [ev for ev in events if ev.kind in _ACTION_KINDS and ev.accepted]
        reads = [ev for ev in events if ev.kind in _READ_KINDS and ev.accepted]
        if len(actions) >= 2 or (actions and reads):
            flags[key].add("batch_blind_act")
        if any((ev.source_format, ev.seq) in unseen for ev in actions):
            flags[key].add("dup_unseen")
    return flags

def _under_test(member: MemberRecord) -> bool:
    return member.under_test is not False


def _admission(trial_dir: Path, min_reward: float, allow_failed_reward: bool) -> tuple[NormalizedMultiAgentTrial, float | None, str | None]:
    trial = read_multiagent_trial(trial_dir)
    if trial.ecosystem == "agent_system":
        if not trial.members:
            return trial, None, "empty_bundle"
        if any(m.trajectory_status == "invalid" for m in trial.members):
            return trial, None, "corrupt_trajectory"
        if any(_under_test(m) and m.trajectory_status != "present" for m in trial.members):
            return trial, None, "missing_trajectory"
        if any(a.startswith("agent_system_reward:") for a in trial.anomalies):
            return trial, None, "invalid_reward"
    validity = classify_trial_validity(trial_dir, _WW_ECOSYSTEM[trial.ecosystem])
    if validity.get("measured") is not True:
        return trial, None, f"unmeasured:{validity.get('reason') or 'unknown'}"
    reward = _primary_reward(trial, validity)
    if reward is None:
        return trial, None, "missing_reward"
    if reward < min_reward and not allow_failed_reward:
        return trial, reward, "below_min_reward"
    if any(m.trajectory_status == "invalid" for m in trial.members):
        return trial, reward, "corrupt_trajectory"
    if any(_under_test(m) and m.trajectory_status != "present" for m in trial.members):
        return trial, reward, "missing_trajectory"
    return trial, reward, None

def _assistant_content(step: NormalizedAtifStep) -> str:
    calls = [{"tool_call_id": call.tool_call_id, "function_name": call.function_name,
              "arguments": call.arguments if call.arguments else call.arguments_text}
             for call in step.tool_calls]
    chunks = [chunk for chunk in (step.reasoning_content, step.message) if chunk]
    if calls:
        chunks.append(json.dumps({"tool_calls": calls}, sort_keys=True, allow_nan=False))
    return "\n".join(chunks)

def _turn_class(step: NormalizedAtifStep, events: list[NormalizedWorldEvent]) -> str:
    kinds = {ev.kind for ev in events}
    if "message_post" in kinds:
        return "send_message"
    if "message_fetch" in kinds or any(ev.fetched_msg_ids for ev in events):
        return "recv_message"
    if kinds & _ACTION_KINDS:
        return "world_act"
    if step.tool_calls or step.source == "tool" or kinds & _READ_KINDS:
        return "tool_only"
    return "pass_or_stop"

def _make_message(scrubber: _Scrubber, *, role: str, content: str, loss_mask: int,
                  sampled_mask: int, step_id: int, world_seq: int, turn_class: str, unread: int,
                  flags: set[str]) -> dict[str, Any]:
    assert role in ("system", "user", "assistant", "tool", "peer_message")
    assert loss_mask in (0, 1) and loss_mask == int(role == "assistant" and loss_mask == 1)
    assert sampled_mask in (0, 1) and loss_mask <= sampled_mask
    assert role == "assistant" or sampled_mask == 0
    return {
        "role": role, "content": scrubber.clean(content), "loss_mask": loss_mask,
        "sampled_mask": sampled_mask,
        "trainable": loss_mask == 1, "step_id": step_id, "world_seq": world_seq,
        "turn_action_class": turn_class, "unread_peer_msgs": unread,
        "causal_flags": sorted(scrubber.clean(flag, max_chars=256) for flag in flags),
    }

def _step_messages(scrubber: _Scrubber, step: NormalizedAtifStep, events: list[NormalizedWorldEvent],
                   blind: set[str], copied: set[int], trainable_seat: bool,
                   drop_blind_acts: bool, unread_by_key: dict[tuple[str, int], int]) -> list[dict[str, Any]]:
    role = _ROLES.get(step.source)
    if role is None:
        return []
    turn_class = _turn_class(step, events)
    world_seq = min((ev.seq for ev in events), default=0)
    unread = max((unread_by_key.get((ev.source_format, ev.seq), 0) for ev in events), default=0)
    flags = {f"event:{ev.kind}" for ev in events} | blind
    is_copied = step.step_id in copied
    if is_copied:
        flags.add("copied_context")
    if unread:
        flags.add("unread_peer_msgs")
    eligible = trainable_seat and role == "assistant" and not is_copied
    loss = int(eligible and not (drop_blind_acts and blind))
    content = _assistant_content(step) if role == "assistant" else step.message
    if role in ("tool", "user", "system") and step.observations:
        content = "\n".join([content, step_observation_corpus(step)]).strip()
    rows = [_make_message(scrubber, role=role, content=content, loss_mask=loss,
                          sampled_mask=int(role == "assistant" and not is_copied),
                          step_id=step.step_id, world_seq=world_seq, turn_class=turn_class,
                          unread=unread, flags=flags)]
    if role == "assistant" and step.observations:
        rows.append(_make_message(scrubber, role="tool", content=step_observation_corpus(step),
                                  loss_mask=0, sampled_mask=0, step_id=step.step_id, world_seq=world_seq,
                                  turn_class=turn_class, unread=unread, flags=flags))
    return rows

def _prefix_world_events(state: dict[str, Any], member_id: str,
                         messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    first_action = next((i for i, message in enumerate(messages)
                         if message["role"] == "assistant" and message["sampled_mask"] == 1), len(messages))
    action_events = [] if first_action == len(messages) else state["step_events"].get(
        (member_id, messages[first_action]["step_id"]), [])
    action_keys = {(event.source_format, event.seq) for event in action_events}
    first_action_event = action_events[0] if action_events else None
    selected = {(event.source_format, event.seq): event for event in state["by_key"].values()
                if (event.source_format, event.seq) not in action_keys and first_action_event is not None
                and happened_before(event, first_action_event)}
    prefix_steps = {message["step_id"] for message in messages[:first_action]}
    for step_id in prefix_steps:
        for event in state["step_events"].get((member_id, step_id), []):
            if event.accepted and (event.source_format, event.seq) not in action_keys:
                selected[(event.source_format, event.seq)] = event
    ordered = sorted(selected.values(), key=lambda event: (event.source_format, event.seq))
    assert len(ordered) <= 200_000
    return [{field: getattr(event, field) for field in _WORLD_EVENT_FIELDS} for event in ordered]


def _chat_row(scrubber: _Scrubber, trial: NormalizedMultiAgentTrial, member: MemberRecord,
              messages: list[dict[str, Any]], world_event_seqs: list[int],
              prefix_world_events: list[dict[str, Any]], reward: float,
              trainable: bool, seed_group: str) -> dict[str, Any]:
    episode_id = scrubber.clean(_episode_id(trial), max_chars=512)
    task_key = scrubber.clean(trial.task_name or trial.task_checksum or trial.trial_name, max_chars=512)
    row = {
        "schema_version": "evallab.seat-rl-chat/v1", "episode_id": episode_id,
        "task_key": task_key, "ecosystem": trial.ecosystem,
        "seat_id": scrubber.clean(member.member_id, max_chars=256),
        "role": scrubber.clean(member.role or "unknown", max_chars=256),
        "seat_group_key": episode_id, "under_test": _under_test(member),
        "team_reward": reward, "messages": messages,
        "loss_mask": [m["loss_mask"] for m in messages], "mask_stats": _mask_stats(messages),
    }
    return canonicalize_trajectory(
        row, trainable=trainable, group_id=f"{task_key}:{seed_group}", world_event_seqs=world_event_seqs,
        world_events=prefix_world_events
    )

def _peer_messages(scrubber: _Scrubber, member_id: str, state: dict[str, Any],
                   step_events: dict[tuple[str, int], list[NormalizedWorldEvent]]) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for (recipient, group, msg_id), fetch in sorted(state["first_fetch"].items()):
        post = _post_for_fetch(state["posts"], group, msg_id, fetch)
        step_id = state["event_to_step"].get((fetch.source_format, fetch.seq))
        if recipient != member_id or post is None or post.actor == recipient or step_id is None:
            continue
        sender = str(post.actor or "unknown")
        flags = {"peer_message", f"from:{sender}", f"msg_id:{msg_id}"}
        unread = max((state["unread"].get((ev.source_format, ev.seq), 0)
                      for ev in step_events.get((member_id, step_id), [])), default=0)
        out[step_id].append(_make_message(
            scrubber, role="peer_message", content=f"{sender}: {post.text or ''}", loss_mask=0,
            sampled_mask=0, step_id=step_id, world_seq=fetch.seq, turn_class="recv_message", unread=unread, flags=flags))
    return out

def _step_visible(step: NormalizedAtifStep, member_id: str, state: dict[str, Any],
                  step_events: dict[tuple[str, int], list[NormalizedWorldEvent]]) -> bool:
    key = (member_id, step.step_id)
    cutoff = state["end_of_play"]
    if cutoff is not None and step.ts_epoch is not None and step.ts_epoch > cutoff:
        return False
    if key in step_events:
        return True
    return key not in state["all_linked"]

def _member_messages(scrubber: _Scrubber, trial: NormalizedMultiAgentTrial, member: MemberRecord,
                     state: dict[str, Any], copied: dict[str, set[int]], excluded: dict[str, set[int]],
                     trainable_seat: bool, drop_blind_acts: bool) -> tuple[list[dict[str, Any]], list[int]]:
    step_events = state["step_events"]
    blind = state["blind"]
    peers = _peer_messages(scrubber, member.member_id, state, step_events)
    messages: list[dict[str, Any]] = []
    for step in sorted(trial.member_steps.get(member.member_id, []), key=lambda st: st.step_id):
        if step.step_id in excluded.get(member.member_id, set()):
            continue
        if not _step_visible(step, member.member_id, state, step_events):
            continue
        key = (member.member_id, step.step_id)
        messages.extend(_step_messages(scrubber, step, step_events.get(key, []), blind.get(key, set()),
                                       copied.get(member.member_id, set()), trainable_seat,
                                       drop_blind_acts, state["unread"]))
        messages.extend(peers.get(step.step_id, []))
    assert len(messages) <= 300_000
    trained_steps = {message["step_id"] for message in messages if message["loss_mask"] == 1}
    world_event_seqs = sorted({event.seq for step_id in trained_steps
                               for event in step_events.get((member.member_id, step_id), [])})
    return messages, world_event_seqs

def _causal_edges(scrubber: _Scrubber, state: dict[str, Any]) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    for (recipient, group, msg_id), fetch in sorted(state["first_fetch"].items()):
        post = _post_for_fetch(state["posts"], group, msg_id, fetch)
        if post is None or post.actor is None or post.actor == recipient:
            continue
        action = next((ev for ev in state["actions"] if ev.actor == recipient and _event_before(fetch, ev)), None)
        caused = "" if action is None else f"{action.raw_kind}@{action.seq}"
        edges.append({
            "from_seat": scrubber.clean(post.actor, max_chars=256),
            "to_seat": scrubber.clean(recipient, max_chars=256),
            "message_id": scrubber.clean(msg_id, max_chars=256), "world_seq": fetch.seq,
            "sender_step_id": state["event_to_step"].get((post.source_format, post.seq)),
            "recipient_step_id": state["event_to_step"].get((fetch.source_format, fetch.seq)),
            "caused_action": scrubber.clean(caused, max_chars=256),
            "causal_flags": ["fetched"] + (["downstream_action"] if action is not None else []),
            "edge_type": "peer_message",
        })
    return sorted(edges, key=lambda e: (e["world_seq"], e["from_seat"], e["to_seat"], e["message_id"]))

def _detector_row(trial_dir: Path) -> dict[str, Any]:
    rows = list(run_detectors(trial_dir).get("trials") or [])
    if len(rows) != 1:
        raise ValueError("detector trial row missing")
    return dict(rows[0])

def _export_trial(trial: NormalizedMultiAgentTrial, reward: float, output_format: str,
                  include_supporting_seats: bool, drop_blind_acts: bool,
                  scrubber: _Scrubber) -> tuple[list[dict[str, Any]], str | None]:
    trial_dir = Path(trial.trial_dir)
    world = load_world_events(trial_dir, roster=[m.member_id for m in trial.members],
                              member_aliases=trial.member_aliases,
                              agent_execution_finished_at=trial.agent_execution_finished_at,
                              steps_by_seat=trial.member_steps)
    if world.parse_errors:
        return [], "corrupt_world_log"
    detector = _detector_row(trial_dir)
    state = _evidence_state(trial, world)
    dup_evidence = detector.get("detectors", {}).get("dup_unseen", {})
    dup_seats = set(dup_evidence.get("seats") or [])
    state["unseen"] |= {key for key in state["duplicate_keys"]
                        if state["by_key"][key].actor in dup_seats}
    state["step_events"] = _step_events(state["links"], state["by_key"])
    state["blind"] = _blind_steps(state["step_events"], state["unseen"])
    copied, excluded = _step_annotations(trial_dir, trial.members)
    seed_group = scrubber.clean(_seed_group(trial_dir), max_chars=128)
    chats: list[dict[str, Any]] = []
    trainable_chats: list[dict[str, Any]] = []
    trainable_seats: list[str] = []
    frozen_seats: list[str] = []
    for member in sorted(trial.members, key=lambda m: m.member_id):
        trainable = _under_test(member) or include_supporting_seats
        seat_id = scrubber.clean(member.member_id, max_chars=256)
        (trainable_seats if trainable else frozen_seats).append(seat_id)
        if output_format == "chat-masked" and not trainable:
            continue
        messages, world_event_seqs = _member_messages(
            scrubber, trial, member, state, copied, excluded, trainable, drop_blind_acts
        )
        prefix_world_events = _prefix_world_events(state, member.member_id, messages)
        chat = _chat_row(scrubber, trial, member, messages, world_event_seqs, prefix_world_events,
                         reward, trainable, seed_group)
        chats.append(chat)
        if trainable:
            trainable_chats.append(chat)
    if not any(row["messages"] for row in trainable_chats):
        return [], "no_trainable_steps"
    if output_format == "chat-masked":
        return trainable_chats, None
    triggered = set(detector.get("triggered") or [])
    episode = {
        "schema_version": "evallab.seat-rl-episode/v1", "episode_id": chats[0]["episode_id"],
        "task_key": chats[0]["task_key"], "ecosystem": trial.ecosystem, "team_reward": reward,
        "trainable_seats": trainable_seats, "frozen_seats": frozen_seats, "trajectories": chats,
        "causal_message_edges": _causal_edges(scrubber, state),
        "anti_rush_flag": bool(triggered & {"early_stop_with_budget", "post_settlement_waste", "batch_blind_act"}),
    }
    return [canonicalize_episode(episode)], None

def _process_trial(trial_dir: Path, output_format: str, min_reward: float, allow_failed_reward: bool,
                   include_supporting_seats: bool, drop_blind_acts: bool,
                   scrubber: _Scrubber) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    trial: NormalizedMultiAgentTrial | None = None
    valid = False
    try:
        trial, reward, rejection = _admission(trial_dir, min_reward, allow_failed_reward)
        valid = rejection is None or not str(rejection).startswith("unmeasured:")
        if rejection is None:
            assert reward is not None
            rows, rejection = _export_trial(trial, reward, output_format, include_supporting_seats,
                                            drop_blind_acts, scrubber)
    except (InputError, OSError, RuntimeError, TypeError, ValueError) as exc:
        rows, rejection = [], f"corrupt_trial:{type(exc).__name__}"
    name = _episode_id(trial) if trial is not None else trial_dir.name
    admitted = rejection is None
    record = {"trial": scrubber.clean(name, max_chars=512), "admitted": admitted,
              "reasons": [] if admitted else [str(rejection)]}
    return (rows if admitted else []), record, valid

def _flatten(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        trajectories = row.get("trajectories")
        out.extend(trajectories if isinstance(trajectories, list) else [row])
    return out

def _group_stats(chats: list[dict[str, Any]], key: str) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for chat in chats:
        if key == "message_role":
            for message in chat["messages"]:
                grouped[str(message["role"])].append(message)
        else:
            grouped[str(chat[key])].extend(chat["messages"])
    return {name: _mask_stats(messages) for name, messages in sorted(grouped.items())}

def _json_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                       allow_nan=False) + "\n").encode("utf-8")

def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)

def _write_exports(destination: Path, rows: list[dict[str, Any]], manifest: dict[str, Any],
                   target_trainer: str, html_path: Path | None) -> dict[str, object]:
    adapted_rows = adapt_rows(rows, target_trainer)
    payload = b"".join(_json_bytes(row) for row in adapted_rows)
    manifest.update({
        "target_trainer": target_trainer,
        "trainer_field_coverage": trainer_field_coverage(adapted_rows, target_trainer),
        "trajectories_sha256": hashlib.sha256(payload).hexdigest(),
    })
    _atomic_write(destination / "trajectories.jsonl", payload)
    _atomic_write(destination / "manifest.json", _json_bytes(manifest))
    if html_path is not None:
        from ._seat_rl_html import render_preview
        _atomic_write(html_path.expanduser().resolve(), render_preview(manifest, rows).encode("utf-8"))
    return manifest

def export_trials(root: Path, out_dir: Path, *, output_format: str = "chat-masked",
                  min_reward: float = 0.0, allow_failed_reward: bool = False,
                  drop_blind_acts: bool = False, include_supporting_seats: bool = False,
                  target_trainer: str = "superset", html_path: Path | None = None) -> dict[str, object]:
    assert isinstance(root, Path) and isinstance(out_dir, Path)
    assert output_format in _FORMATS and target_trainer in TARGET_TRAINERS and math.isfinite(min_reward)
    trial_dirs, _, discovery_issues = discover_trial_dirs(root.expanduser().resolve())
    if not trial_dirs:
        raise ValueError(f"no Harbor trials found under {root}")
    assert len(trial_dirs) <= 50_000
    scrubber, rows, trials = _Scrubber(), [], []
    reasons: Counter[str] = Counter()
    validity_passed = 0
    for trial_dir in sorted(trial_dirs, key=lambda p: p.as_posix()):
        trial_rows, record, valid = _process_trial(
            trial_dir, output_format, min_reward, allow_failed_reward,
            include_supporting_seats, drop_blind_acts, scrubber)
        rows.extend(trial_rows)
        trials.append(record)
        validity_passed += int(valid)
        for reason in record["reasons"]:
            reasons[reason] += 1
    chats = _flatten(rows)
    total, admitted = len(trial_dirs), sum(1 for tr in trials if tr["admitted"])
    manifest: dict[str, Any] = {
        "schema_version": "evallab.seat-rl-manifest/v1", "format": output_format,
        "row_schema": f"evallab.seat-rl-{'chat' if output_format == 'chat-masked' else 'episode'}/v1",
        "admission_drop_funnel": {"total_trials": total, "validity_passed": validity_passed,
                                  "admitted": admitted, "dropped": total - admitted},
        "trials": trials, "rejection_reasons": dict(sorted(reasons.items())),
        "discovery_issues": [scrubber.clean(issue, max_chars=512) for issue in discovery_issues],
        "mask_stats": _mask_stats([m for chat in chats for m in chat["messages"]]),
        "per_seat": _group_stats(chats, "seat_id"), "per_role": _group_stats(chats, "message_role"),
        "min_reward": float(min_reward), "allow_failed_reward": allow_failed_reward,
        "drop_blind_acts": drop_blind_acts, "include_supporting_seats": include_supporting_seats,
        "scrubbed_secrets": scrubber.changed,
    }
    destination = out_dir.expanduser().resolve()
    return _write_exports(destination, rows, manifest, target_trainer, html_path)

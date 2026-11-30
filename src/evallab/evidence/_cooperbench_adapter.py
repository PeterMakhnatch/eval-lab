from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from seatcore.cooperbench import load_cooperbench_bundle

from ._bespoke_adapter import BespokeExtraContext
from ._multiagent_io import (
    MemberRecord,
    NormalizedAtifStep,
    as_dict,
    as_str,
    epoch_to_iso_utc,
    parse_timestamp_epoch,
    sanitize_json_value,
    sanitize_utf8_text,
)
from ._olam_members import _read_olam_members
from .world_events import NormalizedWorldEvent

_COOP_COMMAND_RE = re.compile(r"(?<![\w-])coop-(?:send|broadcast|recv|peek|agents)(?![\w-])")
_BROADCAST_TO = frozenset({"everyone", "all", "*"})
_MAX_SEATS = 64
_MAX_STEPS = 100_000
_MAX_TOOL_CALLS = 1_000
_MAX_EVENTS = 200_000
_MAX_FILES = 2_048
_MAX_IDS = 2_048
_MAX_OVERLAPS = 10_000


def _coop_step_epochs(
    steps_by_seat: dict[str, list[NormalizedAtifStep]],
) -> dict[str, list[float]]:
    output: dict[str, list[float]] = {}
    for seat, steps in list(steps_by_seat.items())[:_MAX_SEATS]:
        epochs: list[float] = []
        for step in steps[:_MAX_STEPS]:
            if step.ts_epoch is None:
                continue
            calls = step.tool_calls[:_MAX_TOOL_CALLS]
            if any(_COOP_COMMAND_RE.search(call.arguments_text) for call in calls):
                epochs.append(step.ts_epoch)
        if epochs:
            output[seat] = epochs
    return output


def _execution_start(result: dict[str, Any] | None, config: dict[str, Any] | None) -> Any:
    if result:
        started = as_dict(result.get("agent_execution")).get("started_at")
        if started is not None:
            return started
    return as_dict(config.get("agent_execution")).get("started_at") if config else None


def read_cooperbench_members(
    root: Path,
    result: dict[str, Any] | None,
    config: dict[str, Any] | None,
    lock: dict[str, Any] | None,
    anomalies: list[str],
) -> tuple[list[MemberRecord], dict[str, list[NormalizedAtifStep]], BespokeExtraContext]:
    members, steps = _read_olam_members(root, result, config, lock, anomalies)
    bundle = load_cooperbench_bundle(
        root,
        fallback_start_epoch=_execution_start(result, config),
        step_coop_epochs=_coop_step_epochs(steps),
    )
    mode = bundle.get("comms_mode")
    extra = BespokeExtraContext(comms_disabled=mode in ("silent", "solo"))
    return members, steps, extra


def _canon(value: Any, aliases: dict[str, str]) -> str | None:
    name = as_str(value)
    return aliases.get(name, name) if name is not None else None


def _string_ids(value: Any) -> list[str]:
    raw = value if isinstance(value, list) else [value]
    output: list[str] = []
    for item in raw[:_MAX_IDS]:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            continue
        text = sanitize_utf8_text(str(item))
        if text:
            output.append(text)
    return output


def _send_routing(
    raw_to: Any, aliases: dict[str, str]
) -> tuple[list[str], str, str]:
    raw_items = raw_to if isinstance(raw_to, list) else [raw_to]
    names = [
        sanitize_utf8_text(item.strip())
        for item in raw_items[:_MAX_SEATS]
        if isinstance(item, str) and item.strip()
    ]
    if not names or any(name.lower() in _BROADCAST_TO for name in names):
        return [], "public", "channel:public"
    recipients = [aliases.get(name, name) for name in names]
    visibility = "multi" if len(recipients) > 1 else "direct"
    return recipients, visibility, f"dm:{','.join(recipients)}"


def _cooper_fields(
    raw_kind: str,
    data: dict[str, Any],
    actor: str | None,
    messages_by_id: dict[str, dict[str, Any]],
    aliases: dict[str, str],
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "kind": "world_action",
        "target": raw_kind,
        "actor": actor,
        "authenticated": actor is not None,
        "visibility": "world_audit",
        "accepted": True,
        "phase": "play",
        "detail": as_dict(sanitize_json_value(data)),
    }
    if raw_kind == "send":
        msg_id = as_str(data.get("id"))
        recipients, visibility, target = _send_routing(data.get("to"), aliases)
        message = messages_by_id.get(msg_id or "", {})
        fields.update(
            kind="message_post", msg_id=msg_id, recipients=recipients,
            visibility=visibility, target=target,
            text=as_str(message.get("content")) or as_str(message.get("text")),
        )
    elif raw_kind == "recv":
        fetched = _string_ids(data.get("ids") if "ids" in data else data.get("id"))
        fields.update(kind="message_fetch", target="inbox", fetched_msg_ids=fetched)
    elif raw_kind == "peek":
        fields.update(
            kind="world_read", target="peek",
            detail={"unread": sanitize_json_value(data.get("unread"))},
        )
    elif raw_kind == "denied":
        detail = as_dict(sanitize_json_value(data))
        detail["error"] = sanitize_json_value(data.get("error"))
        detail["comms_disabled_refusal"] = "messaging is off" in str(data.get("error")).lower()
        fields.update(
            kind="policy_refusal", target=as_str(data.get("path")), accepted=False, detail=detail
        )
    elif raw_kind == "bad_token":
        fields.update(kind="auth_violation", actor=None, accepted=False, authenticated=False)
    elif raw_kind == "events_capped":
        fields.update(
            kind="lifecycle", target="events_capped", actor=None, authenticated=None,
            visibility="lifecycle", phase="lifecycle",
            detail={"max_events": sanitize_json_value(data.get("max_events"))},
        )
    return fields


def _cooper_event(
    seq: int,
    row: dict[str, Any],
    messages_by_id: dict[str, dict[str, Any]],
    aliases: dict[str, str],
) -> NormalizedWorldEvent:
    raw_kind = as_str(row.get("kind")) or "unknown"
    data = as_dict(row.get("data"))
    actor = _canon(row.get("seat"), aliases)
    ts_iso, ts_epoch = epoch_to_iso_utc(row.get("epoch"))
    fields = _cooper_fields(raw_kind, data, actor, messages_by_id, aliases)
    return NormalizedWorldEvent(
        seq=seq,
        ts=ts_iso,
        ts_epoch=ts_epoch,
        source_format="cooperbench",
        raw_kind=raw_kind,
        request_id=as_str(data.get("request_id")) or as_str(row.get("request_id")),
        **fields,
    )


def _file_map(value: Any) -> dict[str, list[str]]:
    output: dict[str, list[str]] = {}
    for seat, raw_files in list(as_dict(value).items())[:_MAX_SEATS]:
        if not isinstance(raw_files, list):
            continue
        files = [
            sanitize_utf8_text(path)
            for path in raw_files[:_MAX_FILES]
            if isinstance(path, str) and path
        ]
        if files:
            output[seat] = files
    return output


def _latest_mutating_steps(
    steps_by_seat: dict[str, list[NormalizedAtifStep]],
) -> dict[str, NormalizedAtifStep]:
    from ._forensics_rules import is_mutating_atif_step

    output: dict[str, NormalizedAtifStep] = {}
    for seat, steps in list(steps_by_seat.items())[:_MAX_SEATS]:
        for step in steps[:_MAX_STEPS]:
            if is_mutating_atif_step(step):
                output[seat] = step
    return output


def _seat_finish_epochs(result: dict[str, Any] | None) -> dict[str, float]:
    output: dict[str, float] = {}
    rows = result.get("seat_results") if result else None
    for row in (rows if isinstance(rows, list) else [])[:_MAX_SEATS]:
        seat = as_str(as_dict(row).get("seat"))
        finished = as_dict(as_dict(row).get("agent_execution")).get("finished_at")
        epoch = parse_timestamp_epoch(finished)
        if seat is not None and epoch is not None:
            output[seat] = epoch
    return output


def _overlap_detail(bundle: dict[str, Any], seat: str, path: str) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    raw_overlaps = bundle.get("hunk_overlaps")
    for raw in (raw_overlaps if isinstance(raw_overlaps, list) else [])[:_MAX_OVERLAPS]:
        overlap = as_dict(raw)
        seats = overlap.get("seats")
        if overlap.get("file") == path and isinstance(seats, list) and seat in seats:
            output.append(overlap)
    return output


def _patch_event(
    seq: int,
    seat: str,
    path: str,
    dropped: bool,
    bundle: dict[str, Any],
    step: NormalizedAtifStep | None,
    finish_epoch: float | None,
    other_feature_file: bool,
) -> NormalizedWorldEvent:
    details = as_dict(bundle.get("details"))
    apply_ok = as_dict(details.get("apply_ok")).get(seat)
    epoch = step.ts_epoch if step and step.ts_epoch is not None else finish_epoch
    ts_iso, ts_epoch = epoch_to_iso_utc(epoch)
    detail: dict[str, Any] = {
        "merge_ok": details.get("merge_ok") if isinstance(details.get("merge_ok"), bool) else None,
        "strategy": as_str(details.get("strategy")),
        "hunk_overlaps": _overlap_detail(bundle, seat, path),
        "other_feature_file": other_feature_file,
        "dropped": dropped,
    }
    if isinstance(apply_ok, bool):
        detail["apply_ok"] = apply_ok
    if step is not None:
        detail["atif_step_id"] = step.step_id
    return NormalizedWorldEvent(
        seq=seq,
        ts=ts_iso,
        ts_epoch=ts_epoch,
        actor=seat,
        kind="artifact_write",
        target=f"file:{path}",
        visibility="world_audit",
        accepted=True,
        phase="play",
        source_format="cooperbench_patch",
        raw_kind="patch_file",
        action_signature=f"patch_file:{path}",
        files=[path],
        detail=detail,
    )


def _patch_events(
    bundle: dict[str, Any],
    steps_by_seat: dict[str, list[NormalizedAtifStep]],
    result: dict[str, Any] | None,
    aliases: dict[str, str],
    start_seq: int,
) -> list[NormalizedWorldEvent]:
    details = as_dict(bundle.get("details"))
    patch_files = _file_map(details.get("patch_files"))
    dropped_files = _file_map(details.get("dropped_files"))
    latest = _latest_mutating_steps(steps_by_seat)
    finishes = _seat_finish_epochs(result)
    output: list[NormalizedWorldEvent] = []
    for source, dropped in ((patch_files, False), (dropped_files, True)):
        for raw_seat, paths in list(source.items())[:_MAX_SEATS]:
            seat = aliases.get(raw_seat, raw_seat)
            step = latest.get(raw_seat) or latest.get(seat)
            finish = finishes.get(raw_seat) or finishes.get(seat)
            for path in paths[:_MAX_FILES]:
                other = any(
                    other_seat != raw_seat and path in other_paths
                    for other_seat, other_paths in patch_files.items()
                )
                output.append(
                    _patch_event(
                        start_seq + len(output), seat, path, dropped, bundle, step, finish, other
                    )
                )
    return output


def parse_cooperbench_world_log(
    root: Path,
    steps_by_seat: dict[str, list[NormalizedAtifStep]],
    member_aliases: dict[str, str] | None,
    result: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> list[NormalizedWorldEvent]:
    aliases = member_aliases or {}
    bundle = load_cooperbench_bundle(
        root,
        fallback_start_epoch=_execution_start(result, config),
        step_coop_epochs=_coop_step_epochs(steps_by_seat),
    )
    raw_events = bundle.get("events")
    rows = raw_events if isinstance(raw_events, list) else []
    messages = as_dict(bundle.get("messages_by_id"))
    events = [
        _cooper_event(index, as_dict(row), messages, aliases)
        for index, row in enumerate(rows[:_MAX_EVENTS], start=1)
    ]
    events.extend(_patch_events(bundle, steps_by_seat, result, aliases, len(events) + 1))
    return events

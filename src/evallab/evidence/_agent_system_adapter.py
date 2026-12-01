from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from seatcore.agent_system import load_agent_system_bundle

from ._bespoke_adapter import BespokeExtraContext
from ._multiagent_io import (
    MemberRecord,
    NormalizedAtifStep,
    TrajectoryStatus,
    as_dict,
    as_str,
    epoch_to_iso_utc,
    parse_atif_file,
    safe_regular_file,
    sanitize_json_value,
    valid_member_name,
)
from ._olam_members import _is_no_model_agent, _resolve_member_usage
from .world_events import EventKind, NormalizedWorldEvent

_MAX_AGENTS = 256
_MAX_EVENTS = 200_000


@dataclass
class AgentSystemExtraContext(BespokeExtraContext):
    rewards: dict[str, float] | None = None
    reward_valid: bool | None = None
    reward_source: str | None = None
    reward_problems: list[str] = field(default_factory=list)


def _record_map(result: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    records = as_dict(as_dict(result.get("system_result")).get("agents")) if result else {}
    return {str(name): as_dict(record) for name, record in records.items()}


def _identity(
    trajectory: dict[str, Any], record: dict[str, Any], root_info: dict[str, Any]
) -> tuple[str | None, str | None, str | None, str | None]:
    info = as_dict(record.get("agent_info"))
    traj_info = as_dict(trajectory.get("agent")) or as_dict(trajectory.get("agent_info"))
    model = as_dict(info.get("model_info"))
    traj_model = as_dict(traj_info.get("model_info"))
    root_model = as_dict(root_info.get("model_info"))
    agent_name = (
        as_str(info.get("name"))
        or as_str(traj_info.get("name"))
        or as_str(root_info.get("name"))
    )
    model_name = (
        as_str(model.get("name"))
        or as_str(traj_info.get("model_name"))
        or as_str(traj_model.get("name"))
        or as_str(root_model.get("name"))
    )
    provider = (
        as_str(model.get("provider"))
        or as_str(traj_model.get("provider"))
        or as_str(root_model.get("provider"))
    )
    if provider is None and model_name and "/" in model_name:
        provider = model_name.split("/", 1)[0]
    role = as_str(record.get("role")) or as_str(as_dict(traj_info.get("extra")).get("role"))
    return agent_name, model_name, provider, role


def _parse_member_trajectory(
    root: Path, name: str, relative: str, error: object
) -> tuple[TrajectoryStatus, list[str], str | None, list[NormalizedAtifStep], dict[str, Any], str | None]:
    if isinstance(error, str) and error:
        status: TrajectoryStatus = "missing" if error == "missing" else "invalid"
        return status, [f"trajectory_{error}"], None, [], {}, None
    parts = tuple(PurePosixPath(relative).parts)
    path = safe_regular_file(root, *parts)
    status, _rel, issues, version, steps, metrics, model = parse_atif_file(name, path, root)
    if valid_member_name(name) is None:
        status = "invalid"
        issues = sorted({*issues, "invalid_member_name"})
    return status, issues, version, steps, metrics, model


def _build_member(
    root: Path,
    raw: dict[str, Any],
    record: dict[str, Any],
    result: dict[str, Any] | None,
) -> tuple[MemberRecord, list[NormalizedAtifStep]]:
    name = str(raw["name"])
    relative = str(raw["trajectory_path"])
    trajectory = as_dict(raw.get("trajectory"))
    status, issues, version, steps, metrics, traj_model = _parse_member_trajectory(
        root, name, relative, raw.get("error")
    )
    root_info = as_dict(result.get("agent_info")) if result else {}
    agent_name, model_name, provider, role = _identity(trajectory, record, root_info)
    model_name = model_name or traj_model
    agent_result = as_dict(record.get("agent_result"))
    execution = as_dict(record.get("agent_execution"))
    if not execution and result:
        execution = as_dict(result.get("agent_execution"))
    exception = as_dict(record.get("exception_info"))
    no_model = _is_no_model_agent(agent_name) and not (model_name or provider)
    usage = _resolve_member_usage(
        agent_result, metrics, primary_source="system_result", is_known_no_model=no_model
    )
    error = raw.get("error")
    under_test = not isinstance(error, str) and status == "present"
    exit_code = record.get("exit_code")
    member = MemberRecord(
        member_id=name,
        display_name=agent_name if agent_name and agent_name != name else None,
        role=role,
        under_test=under_test,
        agent_name=agent_name,
        harness=agent_name,
        model_name=model_name,
        model_provider=provider,
        ran_model=bool(model_name or provider or (agent_name and not _is_no_model_agent(agent_name))),
        logs_downloaded=record.get("logs_downloaded") if isinstance(record.get("logs_downloaded"), bool) else None,
        trajectory_path=relative,
        trajectory_status=status,
        trajectory_issues=issues,
        atif_schema_version=version,
        n_steps=len(steps) if status == "present" else None,
        n_tool_calls=sum(len(step.tool_calls) for step in steps) if status == "present" else None,
        oracle_log_present=safe_regular_file(root, "agent", name, "oracle.txt") is not None,
        started_at=as_str(execution.get("started_at")),
        finished_at=as_str(execution.get("finished_at")),
        exception_type=as_str(exception.get("exception_type")),
        exception_message=as_str(exception.get("exception_message")),
        exit_code=exit_code if type(exit_code) is int else None,
        stopped=record.get("stopped") if isinstance(record.get("stopped"), bool) else None,
        lost=record.get("lost") is True,
        usage=usage,
        final_metrics=sanitize_json_value(metrics),
        extra=sanitize_json_value(as_dict(trajectory.get("extra"))),
    )
    return member, steps


def _merge_rewards(
    bundle: dict[str, Any],
    rewards: dict[str, float] | None,
    reward_valid: bool | None,
    reward_source: str | None,
    reward_problems: list[str],
) -> AgentSystemExtraContext:
    merged = dict(rewards or {})
    grades = bundle.get("grades")
    for grade in (grades if isinstance(grades, list) else []):
        row = as_dict(grade)
        key = f"system/grading/{row['step']}/{row['worker']}"
        merged[key] = float(row["reward"])
    errors = [str(error) for error in bundle.get("errors", [])]
    reward_problems.extend(
        f"agent_system_reward:{error}" for error in errors if "system/grading/" in error
    )
    has_grades = bool(grades)
    source = (
        "+".join(filter(None, (reward_source, "agent_system_grades")))
        if has_grades
        else reward_source
    )
    valid = bool(merged) and reward_valid is not False
    return AgentSystemExtraContext(
        rewards=merged or None,
        reward_valid=valid,
        reward_source=source,
        reward_problems=sorted(set(reward_problems)),
    )


def read_agent_system_members(
    root: Path,
    result: dict[str, Any] | None,
    anomalies: list[str],
    rewards: dict[str, float] | None,
    reward_valid: bool | None,
    reward_source: str | None,
    reward_problems: list[str],
) -> tuple[list[MemberRecord], dict[str, list[NormalizedAtifStep]], AgentSystemExtraContext]:
    bundle = load_agent_system_bundle(root)
    errors = [str(error) for error in bundle.get("errors", [])]
    anomalies.extend(f"agent_system_bundle:{error}" for error in errors)
    bad_lines = bundle.get("events_bad_lines")
    if type(bad_lines) is int and bad_lines > 0:
        anomalies.append(f"agent_system_events:invalid_lines={bad_lines}")
    records = _record_map(result)
    members: list[MemberRecord] = []
    member_steps: dict[str, list[NormalizedAtifStep]] = {}
    for raw in bundle.get("agents", [])[:_MAX_AGENTS]:
        row = as_dict(raw)
        name = str(row["name"])
        member, steps = _build_member(root, row, records.get(name, {}), result)
        members.append(member)
        member_steps[name] = steps
        if member.trajectory_status == "invalid" and not row.get("error"):
            anomalies.append(f"agent_system_trajectory:{name}:invalid")
    extra = _merge_rewards(bundle, rewards, reward_valid, reward_source, reward_problems)
    return members, member_steps, extra


def _event_kind(raw: dict[str, Any]) -> EventKind:
    role = raw.get("role")
    kind = raw.get("kind")
    method = str(raw.get("method") or "").upper()
    if role == "msg":
        return "message_fetch" if method in ("GET", "MGET", "LRANGE") else "message_post"
    if role == "read":
        return "world_read"
    if kind == "commits":
        return "artifact_write"
    if role == "act":
        return "world_action"
    return "world_internal"


def _normalize_event(raw: dict[str, Any]) -> NormalizedWorldEvent:
    kind = _event_kind(raw)
    raw_kind = as_str(raw.get("kind")) or "unknown"
    target = as_str(raw.get("target"))
    actor = as_str(raw.get("seat"))
    service = as_str(raw.get("service")) or "unknown"
    method = as_str(raw.get("method")) or ""
    ts_iso, ts_epoch = epoch_to_iso_utc(raw.get("t"))
    is_message = kind in ("message_post", "message_fetch")
    signature = None if kind == "world_internal" else f"{service}:{raw_kind}:{method}:{target or ''}"
    return NormalizedWorldEvent(
        seq=int(raw["seq"]),
        ts=ts_iso,
        ts_epoch=ts_epoch,
        actor=actor,
        kind=kind,
        target=target,
        msg_id=target if kind == "message_post" else None,
        visibility="public" if is_message else "world_audit",
        accepted=raw.get("ok") is not False,
        phase="play",
        source_format="agent_system",
        raw_kind=raw_kind,
        fetched_msg_ids=[target] if kind == "message_fetch" and target else [],
        text=as_str(raw.get("text")),
        action_signature=signature,
        authenticated=actor is not None,
        branch=target if raw_kind == "branches" else None,
        commit_sha=target if raw_kind == "commits" else None,
        detail={
            "service": service,
            "role": as_str(raw.get("role")) or "other",
            "recognized": raw.get("recognized") is True,
            "method": method,
        },
    )


def _is_event_error(error: str) -> bool:
    return (
        error.startswith("system/")
        and not error.startswith("system/grading/")
        and not error.startswith("system/snapshots/")
    ) or "agent system event" in error


def normalize_agent_system_events(
    bundle: dict[str, Any], parse_errors: list[str]
) -> tuple[list[NormalizedWorldEvent], bool]:
    for error in bundle.get("errors", []):
        text = str(error)
        if _is_event_error(text):
            parse_errors.append(f"agent_system:{text}")
    bad_lines = bundle.get("events_bad_lines")
    if type(bad_lines) is int and bad_lines > 0:
        parse_errors.append(f"agent_system:invalid_lines={bad_lines}")
    events: list[NormalizedWorldEvent] = []
    for raw in bundle.get("events", [])[:_MAX_EVENTS]:
        row = as_dict(raw)
        if type(row.get("seq")) is not int or row["seq"] < 1:
            parse_errors.append("agent_system:invalid_event_seq")
            continue
        events.append(_normalize_event(row))
    present = bool(events or bad_lines or any(_is_event_error(str(e)) for e in bundle.get("errors", [])))
    return events, present

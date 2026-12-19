from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LFS_HEAD = "version https://git-lfs"
COMPLETE_TOOLS = frozenset({"mark_task_complete", "task_complete"})


@dataclass(frozen=True, slots=True)
class Call:
    step_id: int | None
    timestamp: datetime | None
    prompt_tokens: int
    completion_tokens: int | None
    cached_tokens: int | None
    cost_usd: float | None
    llm_calls: int | None = None
    stream: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class Trajectory:
    path: Path
    problem: str | None = None
    schema_version: str | None = None
    agent: str | None = None
    agent_version: str | None = None
    model: str | None = None
    n_steps: int = 0
    calls: tuple[Call, ...] = ()
    total_prompt_tokens: int | None = None
    total_completion_tokens: int | None = None
    total_cached_tokens: int | None = None
    total_cost_usd: float | None = None
    continued: bool = False
    subagents: int = 0
    agent_steps: int = 0
    last_agent_at: datetime | None = None
    last_step_at: datetime | None = None
    marked_complete: bool = False
    root_calls: int | None = None
    ambiguous_root: bool = False
    identities: tuple[tuple[str | None, str], ...] = ()
    incomplete_metrics: bool = False
    component_paths: tuple[Path, ...] = ()
    nested_ids: tuple[str, ...] = ()
    document_digests: tuple[str, ...] = ()

    @property
    def activity_at(self) -> datetime | None:
        if self.ambiguous_root:
            return None
        return self.last_agent_at if self.root_calls is not None else self.last_agent_at or self.last_step_at

    def request_count(self, known: int | None, model: bool) -> int | None:
        if self.ambiguous_root or known:
            return known
        if self.root_calls is not None:
            return self.root_calls if model else known
        if model and known == 0 and self.calls:
            return len(self.calls)
        return self.agent_steps if known is None else known


def _amount(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) and out >= 0 else None


def _count(value: Any) -> int | None:
    amount = _amount(value)
    return None if amount is None else int(amount)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _call(step: Mapping[str, Any]) -> Call | None:
    metrics = _mapping(step.get("metrics"))
    prompt = _count(metrics.get("prompt_tokens"))
    if step.get("source") != "agent" or not prompt or step.get("is_copied_context") is True:
        return None
    assert prompt > 0
    return Call(
        step_id=_count(step.get("step_id")),
        timestamp=_time(step.get("timestamp")),
        prompt_tokens=prompt,
        completion_tokens=_count(metrics.get("completion_tokens")),
        cached_tokens=_count(metrics.get("cached_tokens")),
        cost_usd=_amount(metrics.get("cost_usd")),
        llm_calls=_count(step.get("llm_call_count")),
    )


def _latest(steps: list[Mapping[str, Any]]) -> datetime | None:
    stamps = [stamp for step in steps if (stamp := _time(step.get("timestamp"))) is not None]
    return max(stamps) if stamps else None


def _completes(step: Mapping[str, Any]) -> bool:
    calls = step.get("tool_calls")
    if not isinstance(calls, list):
        return False
    names = [c.get("function_name") for c in calls if isinstance(c, Mapping)]
    return any(isinstance(name, str) and name in COMPLETE_TOOLS for name in names)


def parse_trajectory(path: Path, data: Mapping[str, Any]) -> Trajectory:
    steps = data.get("steps")
    steps = [step for step in steps if isinstance(step, Mapping)] if isinstance(steps, list) else []
    agent, totals = _mapping(data.get("agent")), _mapping(data.get("final_metrics"))
    subagents = data.get("subagent_trajectories")
    session, identity = _text(data.get("session_id")), _text(data.get("trajectory_id"))
    acted = [step for step in steps if step.get("source") == "agent" and step.get("is_copied_context") is not True]
    return Trajectory(
        path=path,
        schema_version=_text(data.get("schema_version")),
        agent=_text(agent.get("name")),
        agent_version=_text(agent.get("version")),
        model=_text(agent.get("model_name")),
        n_steps=len(steps),
        calls=tuple(call for step in steps if (call := _call(step)) is not None),
        total_prompt_tokens=_count(totals.get("total_prompt_tokens")),
        total_completion_tokens=_count(totals.get("total_completion_tokens")),
        total_cached_tokens=_count(totals.get("total_cached_tokens")),
        total_cost_usd=_amount(totals.get("total_cost_usd")),
        continued=bool(data.get("continued_trajectory_ref")),
        subagents=len(subagents) if isinstance(subagents, list) else 0,
        agent_steps=len(acted),
        identities=((session, identity),) if session and identity else (),
        last_agent_at=_latest(acted),
        last_step_at=_latest(steps),
        marked_complete=bool(acted) and _completes(acted[-1]),
    )


def unlisted_seat_logs(trial_dir: Path, seats: tuple[str, ...]) -> tuple[str, ...] | None:
    assert seats
    roster = frozenset(seats)
    root = trial_dir / "seats"
    if root.is_symlink():
        return None
    pending: list[tuple[str, Path]] = []
    found: set[str] = set()
    remaining = 4096
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                remaining -= 1
                if remaining < 0:
                    return None
                if entry.name in roster or not entry.is_dir(follow_symlinks=False):
                    continue
                agent = Path(entry.path) / "agent"
                if not agent.is_symlink() and agent.is_dir():
                    pending.append((entry.name, agent))
        while pending:
            seat, folder = pending.pop()
            with os.scandir(folder) as entries:
                for entry in entries:
                    remaining -= 1
                    if remaining < 0:
                        return None
                    if entry.is_file(follow_symlinks=False):
                        found.add(seat)
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append((seat, Path(entry.path)))
    except OSError:
        return None
    assert found.isdisjoint(roster)
    return tuple(sorted(found))


def coordination_result(trial_dir: Path) -> Mapping[str, Any]:
    from tidegauge import atif_v2 as v2

    limit = 1 << 20
    path = trial_dir / "result.json"
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        before = os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError("unsupported projection result")
        raw = f.read(limit + 1)
        after = os.fstat(f.fileno())
        if len(raw) != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
            raise ValueError("projection result changed")
    return _mapping(json.loads(raw, object_pairs_hook=v2._fields, parse_constant=v2._constant))


def read_trajectory(
    trial_dir: Path, *, system_seat: str | None = None, system_path: str | None = None
) -> Trajectory | None:
    if system_path is not None:
        relative = Path(system_path)
    else:
        seat_path = Path("agent") / system_seat if system_seat is not None else Path("agent")
        relative = seat_path / "trajectory.json"
    if relative.is_absolute() or ".." in relative.parts:
        return Trajectory(relative, problem="unreadable: traversal")
    path = trial_dir / relative
    current = trial_dir
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return Trajectory(path, problem="unreadable: symlink")
    from tidegauge import atif_v2

    candidate = path if system_path is not None else path.with_name(atif_v2.NATIVE)
    try:
        if system_path is None or candidate.name.endswith((".atif.jsonl", ".atif-e.jsonl")):
            return atif_v2.read_document(candidate).summary(candidate)
    except FileNotFoundError:
        if system_path is not None:
            return None
    except atif_v2.Invalid as error:
        return Trajectory(candidate, problem=f"unreadable: {error}")
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return Trajectory(candidate, problem="unreadable: invalid v2 trajectory")
    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read(len(LFS_HEAD)) == LFS_HEAD:
                return Trajectory(path, problem="Git LFS pointer")
            handle.seek(0)
            data = json.load(handle)
    except (FileNotFoundError, NotADirectoryError):
        events = path.with_name(atif_v2.EVENTS)
        if system_path is None and (events.is_symlink() or events.is_file()):
            return Trajectory(events, problem="event stream needs consolidation")
        return None
    except (OSError, ValueError, RecursionError) as error:
        return Trajectory(path, problem=f"unreadable: {type(error).__name__}")
    if not isinstance(data, Mapping) or not isinstance(data.get("schema_version"), str):
        return Trajectory(path, problem="not ATIF: no schema_version")
    try:
        return parse_trajectory(path, data)
    except (TypeError, ValueError, AttributeError, OverflowError) as error:
        return Trajectory(path, problem=f"unexpected shape: {error}")

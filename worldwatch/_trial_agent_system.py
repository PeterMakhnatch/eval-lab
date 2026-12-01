from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from worldwatch.model import MAX_SEATS, is_no_model_name, parse_iso_utc


def _agent_atif(trial_dir: Path, agent: Mapping[str, Any]) -> Any:
    from worldwatch._trial import AtifSummary, read_atif_summary

    rel = agent.get("trajectory_path")
    assert isinstance(rel, str) and rel and not Path(rel).is_absolute() and ".." not in Path(rel).parts
    path = trial_dir / rel
    atif = read_atif_summary(path, root=trial_dir)
    error = agent.get("error")
    if isinstance(error, str) and error and atif is not None and atif.problem is None:
        return AtifSummary(path=path, problem=error)
    if atif is None and isinstance(error, str) and error:
        return AtifSummary(path=path, problem=error)
    return atif


def build_agent_system_trial(
    trial_dir: Path,
    result: Mapping[str, Any],
) -> tuple[tuple[Any, ...], dict[str, Any], dict[str, float]]:
    from seatcore.agent_system import load_agent_system_bundle
    from worldwatch._trial import SeatInfo, _read_exit_code, _valid_seat_token

    loaded = load_agent_system_bundle(trial_dir)
    agents = loaded.get("agents")
    assert isinstance(agents, list) and len(agents) <= MAX_SEATS
    execution = result.get("agent_execution")
    timing = execution if isinstance(execution, Mapping) else {}
    root_info = result.get("agent_info")
    root_agent = root_info if isinstance(root_info, Mapping) else {}
    root_model_info = root_agent.get("model_info")
    root_model = root_model_info.get("name") if isinstance(root_model_info, Mapping) else None
    root_agent_name = root_agent.get("name")
    started = parse_iso_utc(timing.get("started_at"))
    finished = parse_iso_utc(timing.get("finished_at"))
    seats = []
    for raw in agents:
        assert isinstance(raw, dict) and isinstance(raw.get("name"), str)
        name = raw["name"]
        atif = _agent_atif(trial_dir, raw)
        trajectory = raw.get("trajectory")
        traj_doc = trajectory if isinstance(trajectory, Mapping) else {}
        agent_doc = traj_doc.get("agent")
        agent_info = agent_doc if isinstance(agent_doc, Mapping) else {}
        harness = agent_info.get("name")
        agent_name = str(harness) if isinstance(harness, str) and harness else (
            str(root_agent_name) if isinstance(root_agent_name, str) and root_agent_name else name
        )
        model_name = atif.model_name if atif is not None and atif.model_name else (
            str(root_model) if isinstance(root_model, str) and root_model else None
        )
        exit_code, exit_error = (None, f"invalid seat name {name[:24]!r}")
        if _valid_seat_token(name):
            exit_code, exit_error = _read_exit_code(trial_dir / "agent" / name, root=trial_dir)
        raw_error = raw.get("error")
        if isinstance(raw_error, str) and raw_error:
            exit_error = raw_error
        llm_calls = atif.llm_calls if atif is not None and atif.problem is None else 0
        seats.append(SeatInfo(
            seat=name,
            facing=name,
            under_test=True,
            agent_name=agent_name,
            model_name=model_name,
            is_model=not is_no_model_name(agent_name) and bool(model_name or llm_calls),
            exception=None,
            started_at=started,
            finished_at=finished,
            exit_code=exit_code,
            exit_error=exit_error,
            in_seat_results=bool(result),
            atif=atif,
        ))
    grade_rewards = {}
    raw_grades = loaded.get("grades")
    assert isinstance(raw_grades, list)
    for grade in raw_grades:
        assert isinstance(grade, dict)
        key = f"system/grading/{grade['step']}/{grade['worker']}"
        grade_rewards[key] = float(grade["reward"])
    return tuple(seats), {"agent_system": loaded}, grade_rewards

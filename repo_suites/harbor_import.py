from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from . import trace_audit

MAX_TRIALS = 256
MAX_DEPTH = 3


def discover_harbor_trials(target: Path) -> list[Path]:
    resolved = target.resolve()
    if not resolved.exists() or not resolved.is_dir() or resolved.is_symlink():
        return []
    found: list[Path] = []
    queue: list[tuple[Path, int]] = [(resolved, 0)]
    while queue and len(found) < MAX_TRIALS:
        directory, depth = queue.pop(0)
        is_harbor = (
            (directory / "result.json").is_file()
            and (directory / "agent" / "trajectory.json").is_file()
            and not (directory / "events.jsonl").is_file()
        )
        if is_harbor:
            found.append(directory)
            continue
        if depth >= MAX_DEPTH:
            continue
        for child in sorted(directory.iterdir()):
            if child.is_dir() and not child.is_symlink():
                queue.append((child, depth + 1))
    return sorted(found)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _wall_seconds(res: Mapping[str, Any]) -> float:
    start_raw, end_raw = res.get("started_at"), res.get("finished_at")
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        return 0.0
    try:
        start = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
        end = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return round(max(0.0, (end - start).total_seconds()), 2)


def _reward_value(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _extract_reward(res: Mapping[str, Any]) -> float | None:
    verifier = res.get("verifier_result")
    if not isinstance(verifier, Mapping) or not isinstance(rewards := verifier.get("rewards"), Mapping):
        return None
    if (value := _reward_value(rewards.get("reward"))) is not None:
        return value
    return next((v for v in map(_reward_value, rewards.values()) if v is not None), None)


def _extract_model(res: Mapping[str, Any], traj: Mapping[str, Any]) -> str:
    agent_info = res.get("agent_info")
    if (
        isinstance(agent_info, Mapping)
        and isinstance(model_info := agent_info.get("model_info"), Mapping)
        and isinstance(name := model_info.get("name"), str)
        and name
    ):
        return name
    config = res.get("config")
    if (
        isinstance(config, Mapping)
        and isinstance(agent_cfg := config.get("agent"), Mapping)
        and isinstance(name := agent_cfg.get("model_name"), str)
        and name
    ):
        return name
    traj_agent = traj.get("agent")
    if isinstance(traj_agent, Mapping) and isinstance(name := traj_agent.get("model_name"), str) and name:
        return name
    return "unknown"


def _append_step(
    step: Mapping[str, Any], seat: str, source_index: int, source_name: str, turn: int, item: int,
    records: list[dict[str, Any]], tool_steps: list[dict[str, Any]], limit: int, phases: dict[str, int],
) -> tuple[int, int]:
    source = str(step.get("source") or "agent")
    message = str(step.get("message") or "")
    if source in ("system", "user"):
        trace_audit._add_record(records, f"{source_index}.{turn}.{item}", "prompt", source_name, seat, message, limit)
        return turn, item + 1
    turn, item = turn + 1, 0
    if message:
        trace_audit._add_record(
            records, f"{source_index}.{turn}.{item}", "assistant", source_name, seat, f"{trace_audit.UNTRUSTED}{message}", limit
        )
        item += 1
    calls = step.get("tool_calls") or []
    results = (step.get("observation") or {}).get("results") or []
    res_map = {str(r.get("source_call_id") or ""): str(r.get("content") or "") for r in results if isinstance(r, Mapping)}
    for idx, call in enumerate(calls[:64]):
        if not isinstance(call, Mapping):
            continue
        args = call.get("arguments")
        cmd = str(args.get("command") or "") if isinstance(args, Mapping) else json.dumps(args or {}, sort_keys=True)
        cmd_text = cmd or json.dumps(call, sort_keys=True)
        norm = trace_audit.normalize_command(cmd_text)
        phase = trace_audit.classify_phase(cmd_text)
        phases[phase] += 1
        fn_name = str(call.get("function_name") or "tool")
        trace_audit._add_record(
            records, f"{source_index}.{turn}.{item}", "tool_input", source_name, seat, cmd_text, limit,
            tool=fn_name, normalized=norm, phase=phase,
        )
        out = res_map.get(str(call.get("tool_call_id") or ""), str(results[idx].get("content") or "") if idx < len(results) and isinstance(results[idx], Mapping) else "")
        is_err = "exit code" in out.lower() and "exit code 0" not in out.lower()
        trace_audit._add_record(
            records, f"{source_index}.{turn}.{item + 1}", "tool_result", source_name, seat, out, limit,
            tool=fn_name, is_error=is_err,
        )
        tool_steps.append({"index": len(tool_steps), "kind": "tool", "normalized": norm, "phase": phase, "is_error": is_err})
        item += 2
    return turn, item


def _collect_seat(
    traj: Mapping[str, Any], seat: str, default_model: str, source_index: int, source_name: str,
    records: list[dict[str, Any]], max_field_chars: int,
) -> tuple[str, dict[str, Any], int, int, list[dict[str, Any]]]:
    phases = {phase: 0 for phase in trace_audit.PHASES}
    tool_steps: list[dict[str, Any]] = []
    tokens_in = tokens_out = turn = item = 0
    for step in (traj.get("steps") or [])[:trace_audit.MAX_STEPS]:
        if not isinstance(step, Mapping):
            continue
        if isinstance(metrics := step.get("metrics"), Mapping):
            tokens_in += int(metrics.get("prompt_tokens") or 0)
            tokens_out += int(metrics.get("completion_tokens") or 0)
        turn, item = _append_step(step, seat, source_index, source_name, turn, item, records, tool_steps, max_field_chars, phases)
    if isinstance(final_metrics := traj.get("final_metrics"), Mapping):
        tokens_in = tokens_in or int(final_metrics.get("total_prompt_tokens") or 0)
        tokens_out = tokens_out or int(final_metrics.get("total_completion_tokens") or 0)
    loops = trace_audit.detect_near_match_loops(tool_steps)
    model = _extract_model({}, traj)
    seat_summary = {
        "pushes": 0, "lines_added": 0, "lines_removed": 0, "denied_total": 0, "handoff_wait_sec": None,
        "free_rider": False, "tokens_in": tokens_in, "tokens_out": tokens_out, "tool_calls": len(tool_steps),
        "error_calls": sum(1 for s in tool_steps if s["is_error"]), "near_match_loop_count": len(loops), "phases": phases,
    }
    return default_model if model == "unknown" else model, seat_summary, tokens_in, tokens_out, loops


def _subagent_entries(raw: Any) -> list[tuple[str, Mapping[str, Any]]]:
    if isinstance(raw, Mapping):
        return [(str(k), v) for k, v in list(raw.items())[:64] if isinstance(v, Mapping)]
    if isinstance(raw, list):
        items: list[tuple[str, Mapping[str, Any]]] = []
        for idx, entry in enumerate(raw[:64], start=1):
            if not isinstance(entry, Mapping):
                continue
            agent = entry.get("agent") if isinstance(entry.get("agent"), Mapping) else {}
            name = str(entry.get("seat") or agent.get("name") or entry.get("trajectory_id") or f"subagent-{idx}")
            items.append((name, entry))
        return items
    return []


def load_harbor_run(trial_dir: Path, max_field_chars: int = 800) -> tuple[dict[str, Any], dict[str, Any]]:
    res = _read_json(trial_dir / "result.json")
    traj = _read_json(trial_dir / "agent" / "trajectory.json")
    label = str(res.get("trial_name") or trial_dir.name)
    task = str(res.get("task_name") or trial_dir.parent.name)
    model = _extract_model(res, traj)
    records: list[dict[str, Any]] = []
    sources = ["trajectory.json"]
    main_model, main_seat, tokens_in, tokens_out, loops = _collect_seat(
        traj, "main", model, 0, "trajectory.json", records, max_field_chars
    )
    seat_models: dict[str, str] = {"main": main_model}
    seats: dict[str, dict[str, Any]] = {"main": main_seat}
    all_loops = list(loops)
    subs = _subagent_entries(traj.get("subagent_trajectories"))
    for idx, (raw_seat, sub_traj) in enumerate(subs, start=1):
        seat_name = f"{raw_seat}-{idx}" if raw_seat in seats else raw_seat
        src_name = f"subagent:{seat_name}"
        sources.append(src_name)
        s_model, s_data, s_in, s_out, s_loops = _collect_seat(
            sub_traj, seat_name, model, idx, src_name, records, max_field_chars
        )
        seat_models[seat_name] = s_model
        seats[seat_name] = s_data
        tokens_in += s_in
        tokens_out += s_out
        all_loops.extend(s_loops)
    exc = res.get("exception_info")
    failures = [f"exception:{exc.get('exception_type') or 'Error'}"] if isinstance(exc, Mapping) else []
    mode = "harbor-multi" if subs else "harbor"
    tool_calls = sum(int(s["tool_calls"]) for s in seats.values())
    key = hashlib.sha256(f"harbor|{label}|{task}".encode()).hexdigest()[:24]
    report = {
        "run_key": key, "run_id": res.get("id") or traj.get("trajectory_id"), "label": label, "task": task,
        "mode": mode, "reward": _extract_reward(res), "chain_ok": True, "wall_seconds": _wall_seconds(res),
        "tokens_in": tokens_in, "tokens_out": tokens_out, "tool_calls": tool_calls,
        "near_match_loop_count": len(all_loops), "flags": ["near_match_tool_loop"] if all_loops else [],
        "failures": failures, "path": str(trial_dir), "seat_models": seat_models, "seats": seats,
    }
    trace = {"run": label, "sources": sources, "records": records, "prefix_table": trace_audit._dedupe_prefixes(records)}
    return report, trace

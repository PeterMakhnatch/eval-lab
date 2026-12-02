from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from tidegauge.atif import Trajectory, parse_trajectory
from tidegauge.model import Seat
from tidegauge.timeline import lag, stamp, summarize

USAGE = ("tokens_in", "tokens_cache", "tokens_out", "cost_usd")
ATIF_KEYS = ("total_prompt_tokens", "total_cached_tokens", "total_completion_tokens", "total_cost_usd")
CALL_KEYS = ("prompt_tokens", "cached_tokens", "completion_tokens", "cost_usd")
MAX_SEATS = 1024
MAX_TRAJECTORIES = 2048
MAX_DEPTH = 32
MAX_FILES = 4096
MAX_ROWS = 100_000
MAX_FILE_ROWS = 10_000
MAX_LINE_BYTES = 1_048_576
MAX_JSON_BYTES = 16_777_216
KINDS = frozenset({"commits", "branches", "issues", "pulls", "comments", "reviews", "reactions", "topics", "posts", "likes", "commands", "channels", "messages"})
SINGULAR = {"commits": "commit", "branches": "branch", "issues": "issue", "pulls": "pull", "comments": "comment", "reviews": "review", "reactions": "reaction", "topics": "topic", "posts": "post", "likes": "like", "commands": "command", "channels": "channel", "messages": "message"}
URL_REF = re.compile(r"/(issues|pulls?|comments)/(\d+)(?:/reviews/(\d+))?(?:[/?#]|$)")
def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number >= 0 else None
def _count(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None
def _moment(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        if re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip()):
            return datetime.fromtimestamp(float(value), UTC)
        return datetime.fromisoformat(value.strip())
    except (ValueError, OverflowError, OSError):
        return None
def _aware(value: Any) -> datetime | None:
    moment = _moment(value)
    return moment if moment is None or moment.tzinfo else moment.replace(tzinfo=UTC)
def _problem(problems: list[dict[str, Any]], path: str, error: str, line: int | None = None) -> None:
    normalized = path.replace("\\", "/")
    if PurePosixPath(normalized).is_absolute() or ".." in PurePosixPath(normalized).parts:
        normalized = PurePosixPath(normalized).name
    problems.append({"path": normalized or "invalid", "line": line, "error": error})
def _safe(root: Path, relative: str) -> Path:
    if not relative or "\\" in relative or "\x00" in relative or PurePosixPath(relative).is_absolute():
        raise ValueError("unsafe path")
    parts = PurePosixPath(relative).parts
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("unsafe path")
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symlink refused")
    return current
def _read_json(root: Path, relative: str, problems: list[dict[str, Any]]) -> Any:
    try:
        path = _safe(root, relative)
        with open(path, "rb") as handle:
            raw = handle.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("file size limit")
        return json.loads(raw, parse_constant=lambda value: None)
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError, RecursionError) as error:
        _problem(problems, relative, str(error))
        return None
def _load_inputs(path: Path, result: Mapping[str, Any] | None, config: Mapping[str, Any] | None, problems: list[dict[str, Any]]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    loaded_result = _read_json(path, "result.json", problems) if result is None else result
    config_path = path / "config.json"
    loaded_config = _read_json(path, "config.json", problems) if config is None and (config_path.exists() or config_path.is_symlink()) else config
    if loaded_config is None:
        loaded_config = _mapping(loaded_result).get("config")
    return _mapping(loaded_result), _mapping(loaded_config)
def _atif(root: Path, relative: str, problems: list[dict[str, Any]], cache: dict[str, tuple[Trajectory, Mapping[str, Any]] | None]) -> tuple[Trajectory, Mapping[str, Any]] | None:
    if relative in cache:
        return cache[relative]
    data = _read_json(root, relative, problems)
    if not isinstance(data, Mapping):
        cache[relative] = None
        return None
    try:
        parsed = parse_trajectory(_safe(root, relative), data)
    except (OSError, ValueError, TypeError) as error:
        _problem(problems, relative, str(error))
        cache[relative] = None
        return None
    cache[relative] = (parsed, data)
    return cache[relative]
def _child_refs(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    found = []
    steps = data.get("steps")
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, Mapping):
            continue
        observation = _mapping(step.get("observation"))
        results = observation.get("results") or step.get("observation_results") or []
        for result in results if isinstance(results, list) else []:
            refs = _mapping(result).get("subagent_trajectory_ref") or []
            found.extend(ref for ref in refs if isinstance(ref, Mapping))
    return found
def _directories(root: Path, relative: str, problems: list[dict[str, Any]]) -> list[tuple[str, Path]]:
    try:
        directory = _safe(root, relative)
        children = sorted(directory.iterdir(), key=lambda item: item.name)
        out = []
        for child in children:
            if child.is_symlink():
                _problem(problems, f"{relative}/{child.name}", "symlink refused")
            elif child.is_dir():
                out.append((child.name, child))
        return out
    except (OSError, ValueError) as error:
        if Path(relative).name != "system":
            _problem(problems, relative, str(error))
        return []
def _has_services(path: Path) -> bool:
    try:
        system = _safe(path, "system")
        return any(child.is_dir() and not child.is_symlink() and child.name not in ("grading", "snapshots") for child in system.iterdir())
    except (OSError, ValueError):
        return False
def _identity(record: Mapping[str, Any], trajectory: Trajectory | None, configured: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    info = _mapping(record.get("info"))
    agent = info.get("name") or configured.get("name") or (trajectory.agent if trajectory else None)
    version = info.get("version") or configured.get("version") or (trajectory.agent_version if trajectory else None)
    model = _mapping(info.get("model_info")).get("name") or info.get("model_name") or configured.get("model_name") or _mapping(configured.get("model_info")).get("name") or (trajectory.model if trajectory else None)
    return agent, version, model
def _usage(record: Mapping[str, Any], trajectory: Trajectory | None) -> list[float | None]:
    context = _mapping(record.get("usage"))
    keys = ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd")
    values = [_number(context.get(key)) for key in keys]
    if any(value is not None for value in values) or trajectory is None:
        return values
    final = [getattr(trajectory, key) for key in ATIF_KEYS]
    if any(value is not None for value in final):
        return final
    return [_call_total([getattr(call, key) for call in trajectory.calls]) for key in CALL_KEYS]
def _sum(values: Any) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) if known else None
def _call_total(values: Sequence[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    if not known or len(known) != len(values):
        return None
    total = sum(known)
    return total if math.isfinite(total) else None
def _new_seat(name: str) -> dict[str, Any]:
    return {"seat": name, "executions": [], "dependencies": 0, "handoffs": 0, "dependency_lags": [], "handoff_lags": []}
def _discover(path: Path, root: tuple[Trajectory, Mapping[str, Any]] | None, problems: list[dict[str, Any]], cache: dict[str, Any]) -> list[dict[str, Any]]:
    if root is None:
        return []
    trajectory, data = root
    pending = [("agent/trajectory.json", ref) for ref in _child_refs(data)]
    records = []
    seen = {"agent/trajectory.json"}
    cursor = 0
    while cursor < len(pending) and len(seen) < MAX_TRAJECTORIES:
        containing, ref = pending[cursor]
        cursor += 1
        target = ref.get("trajectory_path")
        if not isinstance(target, str):
            continue
        relative = str(PurePosixPath(containing).parent / target)
        if relative in seen:
            continue
        seen.add(relative)
        loaded = _atif(path, relative, problems, cache)
        name = ref.get("trajectory_id") or PurePosixPath(relative).parent.name
        records.append({"agent_id": str(name), "trajectory_path": relative})
        if loaded:
            pending.extend((relative, child) for child in _child_refs(loaded[1]))
    if not records:
        name = trajectory.agent or "agent"
        records.append({"agent_id": name, "trajectory_path": "agent/trajectory.json"})
    return records
def _build(path: Path, result: Mapping[str, Any], config: Mapping[str, Any], problems: list[dict[str, Any]]) -> dict[str, Any] | None:
    cache: dict[str, Any] = {}
    root = _atif(path, "agent/trajectory.json", problems, cache)
    system_result = _mapping(result.get("system_result"))
    system_info = _mapping(result.get("system_info"))
    detected = bool(system_result or system_info or _has_services(path) or (root and _child_refs(root[1])))
    if not detected:
        return None
    raw_agents = system_result.get("agents")
    records = [dict(record, _execution=key) for key, record in sorted(raw_agents.items()) if isinstance(record, Mapping)] if isinstance(raw_agents, Mapping) else []
    entry = system_info.get("entry")
    records.sort(key=lambda record: (record.get("agent_id") != entry, str(record.get("agent_id")), record.get("_execution", "")))
    if not records:
        records = _discover(path, root, problems, cache)
    seats: dict[str, dict[str, Any]] = {}
    claimed: set[str] = set()
    for record in records[:MAX_SEATS]:
        name = record.get("agent_id") or record.get("_execution")
        if not isinstance(name, str) or not name:
            continue
        relative = record.get("trajectory_path")
        fallback = f"agent/{name}/trajectory.json"
        if isinstance(relative, str) and relative != fallback:
            try:
                if not _safe(path, relative).is_file() and _safe(path, fallback).is_file():
                    relative = fallback
            except ValueError:
                pass
        loaded = _atif(path, relative, problems, cache) if isinstance(relative, str) else None
        trajectory = loaded[0] if loaded else None
        execution = dict(record)
        execution["_trajectory"] = trajectory
        execution["_trajectory_path"] = relative if isinstance(relative, str) else None
        execution["_usage"] = _usage(record, trajectory if relative not in claimed else None)
        if relative:
            claimed.add(relative)
        seats.setdefault(name, _new_seat(name))["executions"].append(execution)
    return {"seats": seats, "info": system_info, "result": system_result, "config": config, "root": root}
def _totals(executions: Sequence[Mapping[str, Any]], used: Sequence[bool]) -> tuple[list[float | None], list[str]]:
    rows = [execution["_usage"] for execution in executions]
    totals = []
    partial = []
    for index, key in enumerate(USAGE):
        subtotal = _sum(row[index] for row in rows)
        complete = all(row[index] is not None and execution.get("usage_complete") is not False for row, execution, model in zip(rows, executions, used, strict=True) if model)
        totals.append(subtotal if complete else None)
        if subtotal is not None and not complete:
            partial.append(key)
    return totals, partial
def _fields(built: Mapping[str, Any]) -> dict[str, Any]:
    seats = list(built["seats"].values())
    if not seats:
        return {}
    identities, usages, runs = [], [], []
    for seat in seats:
        executions = seat["executions"]
        info = _mapping(built["info"].get("agents")).get(seat["seat"])
        identities.append([_identity(execution, execution["_trajectory"], _mapping(info)) for execution in executions])
        used = [identities[-1][index][2] is not None or any(value is not None for value in execution["_usage"]) for index, execution in enumerate(executions)]
        totals, _ = _totals(executions, used)
        usages.append((totals, used))
        runs.append(_seat_run(seat, used, built["config"]))
    who = [next((item for item in reversed(rows) if any(value is not None for value in item)), (None, None, None)) for rows in identities]
    return _field_output(seats, who, usages, runs)
def _seat_run(seat: Mapping[str, Any], used: Sequence[bool], config: Mapping[str, Any]) -> Seat:
    executions = seat["executions"]
    trajectories = {execution["_trajectory_path"]: execution["_trajectory"] for execution in executions if execution["_trajectory"]}
    starts = [_aware(execution.get("started_at")) for execution in executions]
    ends = [_aware(execution.get("finished_at")) for execution in executions]
    errors = [str(execution["error"]) for execution in executions if execution.get("error")]
    max_turns = _count(_mapping(_mapping(config.get("agent")).get("kwargs")).get("max_turns"))
    return Seat(seat["seat"], any(used), errors[-1] if errors else None, min((x for x in starts if x), default=None), max((x for x in ends if x), default=None), _count(_sum(t.n_steps for t in trajectories.values())), max_turns, _count(_sum(len(t.calls) for t in trajectories.values())), agent_steps=_count(_sum(t.agent_steps for t in trajectories.values())), last_step_at=max((t.last_agent_at or t.last_step_at for t in trajectories.values() if t.last_agent_at or t.last_step_at), default=None))
def _field_output(seats: Sequence[Mapping[str, Any]], who: Sequence[Sequence[Any]], usages: Sequence[Any], runs: Sequence[Seat]) -> dict[str, Any]:
    names = tuple(seat["seat"] for seat in seats)
    totals = [None if any(any(row[1]) and row[0][index] is None for row in usages) else _sum(row[0][index] for row in usages) for index in range(4)]
    partial = tuple(key for index, key in enumerate(USAGE) if totals[index] is None and any(row[0][index] is None and _sum(execution["_usage"][index] for execution in seat["executions"]) is not None for seat, row in zip(seats, usages, strict=True)))

    def roster(index: int) -> str:
        return ",".join(f"{name}={item[index] or '-'}" for name, item in zip(names, who, strict=True))
    errors = {seat["seat"]: str(execution["error"]) for seat in seats for execution in seat["executions"] if execution.get("error")}
    return {"agent": roster(0), "agent_version": roster(1) if any(item[1] not in (None, "unknown") for item in who) else "unknown", "model": roster(2), **{key: value if value is None or key == "cost_usd" else int(value) for key, value in zip(USAGE, totals, strict=True)}, "seats": names, "model_seats": tuple(name for name, row in zip(names, usages, strict=True) if any(row[1])), "seat_exceptions": errors, "partial_usage": partial, "seat_runs": tuple(runs)}
def fields(path: Path, result: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    built = _build(path, result, config, [])
    return _fields(built) if built else {}
def _get(data: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        data = _mapping(data).get(part)
    return data
def _event_id(service: str, scope: str, kind: str, value: Any) -> str:
    return ":".join(part for part in (service, scope, kind, str(value)) if part)
def _url_ref(service: str, scope: str, url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    found = URL_REF.search(url)
    if not found:
        return None
    group, number, review = found.groups()
    kind = "pull" if group == "pull" else SINGULAR[group]
    return _event_id(service, scope, "review" if review else kind, review or number)
def _scope(relative: str) -> str:
    parts = PurePosixPath(relative).parts
    if "repos" in parts:
        index = parts.index("repos")
        return "/".join(parts[index + 1:-1])
    if len(parts) > 2 and parts[-2] == "channels":
        return PurePosixPath(relative).stem
    return ""
def _seq(row: Mapping[str, Any]) -> int | str | None:
    seq = row.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, (int, str)):
        return None
    return seq if seq != "" and (isinstance(seq, str) or seq >= 0) else None
def _event(service: str, relative: str, line: int, row: Mapping[str, Any]) -> dict[str, Any] | None:
    stem = PurePosixPath(relative).stem
    named = stem in KINDS and (stem != "messages" or row.get("source_id") is None)
    kind = "message" if not named and ("/channels/" in f"/{relative}" or row.get("source_id") is not None and service != "store") else "command" if not named and row.get("source_id") is not None else SINGULAR.get(stem)
    if kind is None:
        return None
    scope = _scope(relative)
    source = "source_id" if kind in ("message", "command") else "sha" if kind == "commit" else "name" if kind == "branch" else "number" if kind in ("issue", "pull") else "id"
    value = row.get(source)
    if kind == "like":
        value = None if row.get("post_id") is None or row.get("username") is None else f"{row.get('post_id')}:{row.get('username')}"
    if kind == "channel" and scope:
        kind = "message"
    if value is None:
        value = _seq(row)
    if value is None:
        return None
    actor_keys = {"commit": "author.login", "post": "username", "like": "username", "message": "user", "command": "user"}
    time_keys = {"commit": "commit.author.date", "review": "submitted_at", "message": "ts", "command": "time", "channel": "created"}
    actor = _get(row, actor_keys.get(kind, "user.login"))
    if not isinstance(actor, str) and isinstance(row.get("seat"), str) and row.get("seat"):
        actor = row.get("seat")
    moment = _aware(_get(row, time_keys.get(kind, "created_at"))) or _aware(row.get("t"))
    refs = []
    if kind == "commit":
        refs = [_event_id(service, scope, kind, parent.get("sha")) for parent in row.get("parents") or [] if isinstance(parent, Mapping) and parent.get("sha")]
    elif kind == "branch":
        refs = [_event_id(service, scope, "commit", _get(row, "commit.sha"))]
    elif kind == "comment":
        refs = [_url_ref(service, scope, row.get("issue_url"))]
    elif kind == "review":
        refs = [_url_ref(service, scope, row.get("pull_request_url"))]
    elif kind == "reaction":
        refs = [_url_ref(service, scope, row.get("subject_url"))]
    elif kind == "post":
        refs = [_event_id(service, "", "topic", row.get("topic_id"))]
        if row.get("reply_to_post_number") is not None:
            refs.append(f"@{row.get('topic_id')}:{row.get('reply_to_post_number')}")
    elif kind == "like":
        refs = [_event_id(service, "", "post", row.get("post_id"))]
    elif kind == "message" and row.get("thread_source_id"):
        refs = [_event_id(service, scope, kind, row.get("thread_source_id"))]
    identifier = _event_id(service, scope, kind, value)
    return {"timestamp": stamp(moment), "service": service, "kind": kind, "id": identifier, "actor": actor if isinstance(actor, str) else None, "refs": [], "path": relative, "line": line, "data": dict(row), "_moment": moment, "_refs": [ref for ref in refs if ref]}
def _service_files(path: Path, problems: list[dict[str, Any]]) -> list[tuple[str, str]]:
    pending = [(name, f"system/{name}", child, 0) for name, child in reversed(_directories(path, "system", problems)) if name not in ("grading", "snapshots")]
    files = []
    while pending and len(files) < MAX_FILES:
        service, relative, directory, depth = pending.pop()
        try:
            children = sorted(directory.iterdir(), key=lambda item: item.name, reverse=True)
        except OSError as error:
            _problem(problems, relative, str(error))
            continue
        for child in children:
            target = f"{relative}/{child.name}"
            if child.is_symlink():
                _problem(problems, target, "symlink refused")
            elif child.is_dir() and depth < MAX_DEPTH:
                pending.append((service, target, child, depth + 1))
            elif child.is_file() and child.suffix == ".jsonl":
                files.append((service, target))
            if len(files) >= MAX_FILES:
                _problem(problems, relative, "file limit")
                break
    return sorted(files, key=lambda item: (item[1], item[0]))
def _events(path: Path, problems: list[dict[str, Any]]) -> list[dict[str, Any]]:
    events, rows = [], 0
    for service, relative in _service_files(path, problems):
        try:
            with open(_safe(path, relative), "rb") as handle:
                for line in range(1, MAX_FILE_ROWS + 2):
                    raw = handle.readline(MAX_LINE_BYTES + 1)
                    if not raw or rows >= MAX_ROWS:
                        break
                    rows += 1
                    if len(raw) > MAX_LINE_BYTES:
                        _problem(problems, relative, "line size limit", line)
                        continue
                    try:
                        row = json.loads(raw, parse_constant=lambda value: None)
                        if not isinstance(row, Mapping):
                            raise ValueError("row is not an object")
                    except (ValueError, UnicodeError, json.JSONDecodeError, RecursionError) as error:
                        _problem(problems, relative, str(error), line)
                        continue
                    event = _event(service, relative, line, row)
                    if event:
                        events.append(event)
                    elif PurePosixPath(relative).stem in KINDS or row.get("source_id") is not None:
                        _problem(problems, relative, "missing event identity", line)
        except (OSError, ValueError) as error:
            _problem(problems, relative, str(error))
    return events
def _dependencies(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_id = {event["id"]: event for event in events}
    posts = {(str(event["data"].get("topic_id")), str(event["data"].get("post_number"))): event["id"] for event in events if event["kind"] == "post"}
    for event in events:
        event["refs"] = sorted({posts.get(tuple(ref[1:].split(":", 1)), ref) if ref.startswith("@") else ref for ref in event.pop("_refs")} & by_id.keys())
    events.sort(key=lambda event: (event["timestamp"] is None, event["timestamp"] or "", event["path"], event["line"], event["id"]))
    dependencies = []
    for event in events:
        for ref in event["refs"]:
            other = by_id[ref]
            dependencies.append({"event": event["id"], "depends_on": ref, "seconds": lag(other["_moment"], event["_moment"]), "actor": event["actor"], "dependency_actor": other["actor"]})
    for event in events:
        event.pop("_moment")
    handoffs = [dependency for dependency in dependencies if dependency["actor"] is not None and dependency["dependency_actor"] is not None and dependency["actor"] != dependency["dependency_actor"]]
    return dependencies, handoffs
def _attribute(seats: dict[str, dict[str, Any]], dependencies: Sequence[Mapping[str, Any]], handoffs: Sequence[Mapping[str, Any]]) -> None:
    accounts = {name.lower().replace("_", "-").replace(".", "-"): name for name in seats}
    for kind, lag_key, rows in (("dependencies", "dependency_lags", dependencies), ("handoffs", "handoff_lags", handoffs)):
        for row in rows:
            name = accounts.get(str(row["actor"]).lower().replace("_", "-").replace(".", "-"))
            if name is not None:
                seats[name][kind] += 1
                seats[name][lag_key].append(row["seconds"])
def _seat_report(seat: Mapping[str, Any], info: Mapping[str, Any]) -> dict[str, Any]:
    executions = seat["executions"]
    identities = [_identity(execution, execution["_trajectory"], info) for execution in executions]
    used = [identity[2] is not None or any(value is not None for value in execution["_usage"]) for identity, execution in zip(identities, executions, strict=True)]
    totals, _ = _totals(executions, used)
    trajectories = {execution["_trajectory_path"]: execution["_trajectory"] for execution in executions if execution["_trajectory"]}
    identity = next((item for item in reversed(identities) if any(item)), (None, None, None))
    starts = [_aware(execution.get("started_at")) for execution in executions]
    ends = [_aware(execution.get("finished_at")) for execution in executions]
    state = "usable" if any(t.calls for t in trajectories.values()) else "no-call-metrics" if trajectories else "unreadable" if any(execution["_trajectory_path"] for execution in executions) else "missing"
    return {"seat": seat["seat"], "executions": len(executions), "agent": identity[0], "agent_version": identity[1], "model": identity[2], **{key: value if value is None or key == "cost_usd" else int(value) for key, value in zip(USAGE, totals, strict=True)}, "turns": _count(_sum(t.n_steps for t in trajectories.values())), "calls": _count(_sum(len(t.calls) for t in trajectories.values())), "agent_steps": _count(_sum(t.agent_steps for t in trajectories.values())), "started_at": stamp(min((x for x in starts if x), default=None)), "finished_at": stamp(max((x for x in ends if x), default=None)), "usage_complete": all(execution.get("usage_complete") is not False and all(value is not None for value in execution["_usage"]) for execution, model in zip(executions, used, strict=True) if model), "trajectory": state, "dependencies": seat["dependencies"], "handoffs": seat["handoffs"], "dependency_lag_seconds": summarize(seat["dependency_lags"]), "handoff_lag_seconds": summarize(seat["handoff_lags"])}
def _grades(path: Path, result: Mapping[str, Any], config: Mapping[str, Any], problems: list[dict[str, Any]]) -> list[dict[str, Any]]:
    extra = _mapping(result.get("extra"))
    recorded = _mapping(extra.get("grading"))
    root = path / "system" / "grading"
    if not recorded and not root.exists() and not root.is_symlink():
        return []
    keys = set()
    for worker, value in recorded.items():
        output = _mapping(value).get("output_dir")
        parts = PurePosixPath(output).parts if isinstance(output, str) else ()
        keys.add((parts[-2] if len(parts) >= 2 else "main", str(worker)))
    for step, _ in _directories(path, "system/grading", problems):
        keys.update((step, worker) for worker, _ in _directories(path, f"system/grading/{step}", problems))
    grades = []
    score_key = _mapping(config.get("system")).get("score_key") or "reward"
    for step, worker in sorted(keys):
        relative = f"system/grading/{step}/{worker}"
        metadata = _mapping(recorded.get(worker))
        reward_path = f"{relative}/reward.json"
        if not (path / reward_path).exists():
            reward_path = f"{relative}/verifier/reward.json"
        data = _read_json(path, reward_path, problems)
        reward = _get(data, f"rewards.{score_key}") if isinstance(_get(data, "rewards"), Mapping) else _mapping(data).get(score_key, _mapping(data).get("reward"))
        grades.append({"step": step, "worker": worker, "reward": _number(reward), "path": relative, "error": metadata.get("error") or (None if _number(reward) is not None else "missing reward")})
    return grades
def read_system(path: Path, result: Mapping[str, Any] | None = None, config: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    problems: list[dict[str, Any]] = []
    result, config = _load_inputs(path, result, config, problems)
    built = _build(path, result, config, problems)
    if built is None:
        return None
    events = _events(path, problems)
    dependencies, handoffs = _dependencies(events)
    _attribute(built["seats"], dependencies, handoffs)
    configured = _mapping(built["info"].get("agents"))
    seats = [_seat_report(seat, _mapping(configured.get(name))) for name, seat in sorted(built["seats"].items())]
    return {"name": built["info"].get("name"), "version": built["info"].get("version"), "ended_by": built["result"].get("ended_by"), "seats": seats, "events": events, "dependencies": dependencies, "handoffs": handoffs, "grades": _grades(path, built["result"], config, problems), "metrics": {"dependencies": len(dependencies), "handoffs": len(handoffs), "dependency_lag_seconds": summarize([row["seconds"] for row in dependencies]), "handoff_lag_seconds": summarize([row["seconds"] for row in handoffs])}, "problems": sorted(problems, key=lambda problem: (problem["path"], problem["line"] or 0, problem["error"]))}

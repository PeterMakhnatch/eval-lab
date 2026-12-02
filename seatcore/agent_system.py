from __future__ import annotations

import math
import os
import stat
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any

import seatcore.io as _io

_MAX_AGENTS, _MAX_DEPTH = 256, 8
_MAX_DIR_ENTRIES, _MAX_TREE_ENTRIES = 1_024, 8_192
_MAX_FILES, _MAX_ERRORS = 4_096, 256
_MAX_EVENTS, _MAX_EVENT_FILE_LINES = 200_000, 200_000
_MAX_EVENT_FILE_BYTES, _MAX_EVENT_BYTES, _MAX_JSON_BYTES = 16_777_216, 67_108_864, 16_777_216
_MAX_REF_STEPS, _MAX_REF_RESULTS, _MAX_REFERENCES = 4_096, 16, 4_096
_MAX_TEXT = 240
_RESERVED_SYSTEM_DIRS = frozenset({"grading", "snapshots"})
_EVENT_ROLES = {"branches": "act", "commands": "act", "comments": "msg", "commits": "act", "issues": "act", "likes": "act", "messages": "msg", "posts": "msg", "pulls": "act", "reactions": "act", "reviews": "msg", "topics": "act", "channels": "other"}
_READ_COMMANDS = frozenset({"GET", "MGET", "HGET", "HGETALL", "HMGET", "LRANGE", "SMEMBERS", "ZRANGE", "EXISTS", "TTL", "TYPE", "SCAN", "HSCAN", "SSCAN", "ZSCAN"})


def _directory_error(path: Path, root: Path) -> str | None:
    ancestor_error = _io.check_no_symlink_ancestors(path, root=root)
    if ancestor_error is not None:
        return ancestor_error
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"cannot stat directory: {exc.strerror or exc}"
    if stat.S_ISLNK(info.st_mode):
        return "directory is a symlink"
    if not stat.S_ISDIR(info.st_mode):
        return "not a directory"
    return None


def _read_json(path: Path, root: Path, errors: list[str], label: str) -> dict[str, Any] | None:
    document, error = _io.read_tolerant_json_object(path, max_bytes=_MAX_JSON_BYTES, root=root)
    if error is not None:
        errors.append(f"{label}: {error}")
    return document


def _agent_reference(raw: Any, errors: list[str]) -> tuple[str, str] | None:
    if not isinstance(raw, str):
        return None
    parts = raw.split("/")
    if raw.startswith("/") or "\\" in raw or "\x00" in raw or any(part in ("", ".", "..") for part in parts):
        errors.append(f"unsafe agent trajectory reference: {raw}")
        return None
    if len(parts) == 2 and parts[1] == "trajectory.json":
        name = parts[0]
    elif len(parts) == 3 and parts[0] == "agent" and parts[2] == "trajectory.json":
        name = parts[1]
    else:
        errors.append(f"invalid agent trajectory reference: {raw}")
        return None
    return name, f"agent/{name}/trajectory.json"


def _root_references(document: dict[str, Any], errors: list[str]) -> dict[str, str]:
    references: dict[str, str] = {}
    steps = document.get("steps")
    if not isinstance(steps, list):
        return references
    scanned = 0
    for step in islice(steps, _MAX_REF_STEPS):
        if not isinstance(step, dict):
            continue
        observation = step.get("observation")
        results = observation.get("results") if isinstance(observation, dict) else None
        if not isinstance(results, list):
            continue
        for result in islice(results, _MAX_REF_RESULTS):
            raw_refs = result.get("subagent_trajectory_ref") if isinstance(result, dict) else None
            if not isinstance(raw_refs, list):
                continue
            for raw_ref in raw_refs:
                scanned += 1
                if scanned > _MAX_REFERENCES:
                    errors.append("agent trajectory references exceed the scan bound")
                    return references
                raw_path = raw_ref.get("trajectory_path") if isinstance(raw_ref, dict) else None
                raw_agent = raw_ref.get("agent") if isinstance(raw_ref, dict) else None
                reference = _agent_reference(raw_path, errors)
                if reference is None:
                    continue
                name, path = reference
                if isinstance(raw_agent, str) and raw_agent != name:
                    errors.append(f"conflicting agent trajectory references for {raw_agent}")
                    continue
                previous = references.setdefault(name, path)
                if previous != path:
                    errors.append(f"conflicting agent trajectory references for {name}")
                if len(references) > _MAX_AGENTS:
                    errors.append("agent trajectory references exceed the agent bound")
                    references.pop(name, None)
                    return references
    return references


def _record_references(document: dict[str, Any] | None, errors: list[str]) -> dict[str, str]:
    references: dict[str, str] = {}
    system_result = document.get("system_result") if isinstance(document, dict) else None
    records = system_result.get("agents") if isinstance(system_result, dict) else None
    if not isinstance(records, dict):
        return references
    for key in sorted(records, key=str)[:_MAX_AGENTS]:
        record = records[key]
        raw_path = record.get("trajectory_path") if isinstance(record, dict) else None
        reference = _agent_reference(raw_path, errors)
        if reference is not None:
            name, path = reference
            references[name] = path
    if len(records) > _MAX_AGENTS:
        errors.append("system_result agents exceed the agent bound")
    return references


def _has_service_directory(trial_dir: Path) -> bool:
    system = trial_dir / "system"
    if _directory_error(system, trial_dir) is not None:
        return False
    try:
        with os.scandir(system) as entries:
            limited = list(islice(entries, _MAX_DIR_ENTRIES + 1))
    except OSError:
        return False
    if len(limited) > _MAX_DIR_ENTRIES:
        return False
    return any(
        entry.name not in _RESERVED_SYSTEM_DIRS
        and not entry.is_symlink()
        and entry.is_dir(follow_symlinks=False)
        for entry in limited
    )


def _has_multiple_agents(trial_dir: Path) -> bool:
    errors: list[str] = []
    document = _read_json(trial_dir / "agent/trajectory.json", trial_dir, errors, "agent/trajectory.json")
    return document is not None and len(_root_references(document, errors)) >= 2


def detect_agent_system_trial(trial_dir: Path, result_doc: dict[str, Any] | None = None) -> bool:
    base = Path(trial_dir)
    if _directory_error(base, base) is not None:
        return False
    document = result_doc
    if document is None:
        document, error = _io.read_tolerant_json_object(base / "result.json", max_bytes=_MAX_JSON_BYTES, root=base)
        if error is not None:
            document = None
    if isinstance(document, dict) and any(key in document for key in ("system_info", "system_result")):
        return True
    return _has_service_directory(base) or _has_multiple_agents(base)


def _directory_entries(path: Path, relative: PurePosixPath) -> tuple[list[os.DirEntry[str]], str | None]:
    try:
        with os.scandir(path) as entries:
            limited = list(islice(entries, _MAX_DIR_ENTRIES + 1))
    except OSError as exc:
        return [], f"{relative}: cannot read directory: {exc.strerror or exc}"
    if len(limited) > _MAX_DIR_ENTRIES:
        return [], f"{relative}: exceeds {_MAX_DIR_ENTRIES} directory entries"
    return sorted(limited, key=lambda entry: entry.name), None


def _walk_files(base: Path, start: Path, suffix: str, errors: list[str]) -> list[tuple[Path, PurePosixPath, int]]:
    root_error = _directory_error(start, base)
    if root_error is not None:
        if root_error != "missing":
            errors.append(f"{start.relative_to(base)}: {root_error}")
        return []
    start_rel = PurePosixPath(start.relative_to(base).as_posix())
    stack = [(start, start_rel, 0)]
    files: list[tuple[Path, PurePosixPath, int]] = []
    visited = 0
    while stack and visited < _MAX_TREE_ENTRIES:
        directory, relative, depth = stack.pop()
        directory_error = _directory_error(directory, base)
        if directory_error is not None:
            errors.append(f"{relative}: {directory_error}")
            continue
        entries, error = _directory_entries(directory, relative)
        if error is not None:
            errors.append(error)
            continue
        for entry in reversed(entries):
            if visited >= _MAX_TREE_ENTRIES:
                errors.append(f"{start_rel}: exceeds {_MAX_TREE_ENTRIES} tree entries")
                stack.clear()
                break
            child_rel = relative / entry.name
            if relative == PurePosixPath("system") and entry.name in _RESERVED_SYSTEM_DIRS:
                continue
            visited += 1
            if entry.is_symlink():
                errors.append(f"{child_rel}: symlink is not followed")
                continue
            if entry.is_dir(follow_symlinks=False):
                if depth >= _MAX_DEPTH:
                    errors.append(f"{child_rel}: exceeds depth {_MAX_DEPTH}")
                else:
                    stack.append((Path(entry.path), child_rel, depth + 1))
                continue
            if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(suffix):
                continue
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError as exc:
                errors.append(f"{child_rel}: cannot stat file: {exc.strerror or exc}")
                continue
            files.append((Path(entry.path), child_rel, size))
    files.sort(key=lambda item: item[1].as_posix())
    if len(files) > _MAX_FILES:
        errors.append(f"{start_rel}: exceeds {_MAX_FILES} files")
        return files[:_MAX_FILES]
    return files


def _string_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return str(value)
    return None


def _actor(row: dict[str, Any]) -> str | None:
    for key in ("seat", "agent", "username", "user", "creator", "author", "sender"):
        value = row.get(key)
        if isinstance(value, dict):
            value = value.get("login") or value.get("name")
        if (text := _string_value(value)) is not None:
            return text
    return None


def _epoch(raw: Any) -> float | None:
    try:
        return _io.parse_iso_epoch(raw)
    except (OverflowError, ValueError):
        return None


def _event_time(row: dict[str, Any]) -> float | None:
    for key in ("timestamp", "created_at", "time", "ts", "t", "submitted_at", "updated_at", "deleted_at"):
        if key in row and (value := _epoch(row[key])) is not None:
            return value
    commit = row.get("commit")
    author = commit.get("author") if isinstance(commit, dict) else None
    return _epoch(author.get("date")) if isinstance(author, dict) else None


def _event_kind(relative: PurePosixPath) -> str:
    if relative.name.endswith(".jsonl") and relative.parent.name == "channels":
        return "messages"
    return relative.name[:-6]


def _event_role(kind: str, row: dict[str, Any]) -> tuple[str, str]:
    role = _EVENT_ROLES.get(kind, "other")
    command = ""
    if kind == "commands":
        args = row.get("args")
        command = args[0].upper() if isinstance(args, list) and args and isinstance(args[0], str) else ""
        if command in _READ_COMMANDS:
            role = "read"
        elif command == "PUBLISH":
            role = "msg"
    method = command or ("GET" if role == "read" else "POST")
    return role, method


def _event_target(row: dict[str, Any], relative: PurePosixPath) -> str | None:
    for key in ("target", "path", "channel", "topic_id", "post_id", "source_id", "id", "number", "sha"):
        if (value := _string_value(row.get(key))) is not None:
            return value
    parts = relative.parts
    for marker in ("repos", "channels"):
        if marker in parts and parts.index(marker) + 1 < len(parts) - 1:
            return parts[parts.index(marker) + 1]
    return None


def _event_text(row: dict[str, Any]) -> str | None:
    value: Any = None
    for key in ("text", "body", "raw", "content", "message"):
        if isinstance(row.get(key), str) and row[key]:
            value = row[key]
            break
    commit = row.get("commit")
    if value is None and isinstance(commit, dict) and isinstance(commit.get("message"), str):
        value = commit["message"]
    if not isinstance(value, str):
        return None
    return value if len(value) <= _MAX_TEXT else value[: _MAX_TEXT - 3] + "..."


def _normalize_event(row: dict[str, Any], relative: PurePosixPath) -> dict[str, Any]:
    kind = _event_kind(relative)
    role, method = _event_role(kind, row)
    raw_method = row.get("method")
    if isinstance(raw_method, str) and raw_method:
        method = raw_method.upper()
    status = row.get("status")
    ok = row.get("ok") is not False
    if isinstance(status, int) and not isinstance(status, bool):
        ok = 200 <= status < 300
    event = {
        "seq": 0,
        "t": _event_time(row),
        "seat": _actor(row),
        "service": relative.parts[1],
        "kind": kind,
        "target": _event_target(row, relative),
        "ok": ok,
        "method": method if kind in _EVENT_ROLES else (raw_method if isinstance(raw_method, str) else ""),
        "role": role,
        "recognized": kind in _EVENT_ROLES,
    }
    if (text := _event_text(row)) is not None:
        event["text"] = text
    return event


def _load_events(base: Path, errors: list[str]) -> tuple[list[dict[str, Any]], int]:
    events: list[dict[str, Any]] = []
    bad_lines = 0
    used_bytes = 0
    files = _walk_files(base, base / "system", ".jsonl", errors)
    for path, relative, size in files:
        if len(relative.parts) < 3:
            continue
        if len(events) >= _MAX_EVENTS or used_bytes + size > _MAX_EVENT_BYTES:
            errors.append("agent system event bounds exhausted")
            break
        used_bytes += size
        remaining = min(_MAX_EVENT_FILE_LINES, _MAX_EVENTS - len(events))
        rows, bad, error = _io.parse_jsonl_tolerant(
            path, root=base, max_lines=remaining, max_bytes=_MAX_EVENT_FILE_BYTES
        )
        bad_lines += bad
        if error is not None:
            errors.append(f"{relative}: {error}")
        for row in rows:
            event = _normalize_event(row, relative)
            event["seq"] = len(events) + 1
            events.append(event)
    return events, bad_lines


def _finite_reward(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        reward = float(value)
    except (OverflowError, ValueError):
        return None
    return reward if math.isfinite(reward) else None


def _load_grades(base: Path, errors: list[str]) -> list[dict[str, Any]]:
    grades: list[dict[str, Any]] = []
    grading = base / "system/grading"
    files = _walk_files(base, grading, ".json", errors)
    for path, relative, _size in files:
        parts = relative.parts
        if len(parts) != 5 or parts[-1] != "reward.json":
            continue
        label = relative.as_posix()
        document = _read_json(path, base, errors, label)
        reward = _finite_reward(document.get("reward")) if document is not None else None
        if reward is None:
            if document is not None:
                errors.append(f"{label}: missing finite reward")
            continue
        grades.append({"step": parts[-3], "worker": parts[-2], "reward": reward, "path": label})
    return sorted(grades, key=lambda grade: (grade["step"], grade["worker"], grade["path"]))


def load_agent_system_bundle(trial_dir: Path) -> dict[str, Any]:
    base = Path(trial_dir)
    errors: list[str] = []
    if (root_error := _directory_error(base, base)) is not None:
        errors.append(f"trial: {root_error}")
        result = None
        references: dict[str, str] = {}
    else:
        result = _read_json(base / "result.json", base, errors, "result.json")
        root = _read_json(base / "agent/trajectory.json", base, errors, "agent/trajectory.json")
        references = _root_references(root, errors) if root is not None else {}
        for name, path in _record_references(result, errors).items():
            if references.setdefault(name, path) != path:
                errors.append(f"conflicting agent trajectory references for {name}")
    agents: list[dict[str, Any]] = []
    for name in sorted(references)[:_MAX_AGENTS]:
        relative = references[name]
        trajectory, error = _io.read_tolerant_json_object(base / relative, max_bytes=_MAX_JSON_BYTES, root=base)
        if trajectory is None and error is None:
            error = "missing"
        if error is not None:
            errors.append(f"{relative}: {error}")
        agents.append({"name": name, "trajectory_path": relative, "trajectory": trajectory, "error": error})
    events, bad_lines = _load_events(base, errors) if root_error is None else ([], 0)
    grades = _load_grades(base, errors) if root_error is None else []
    system_info = result.get("system_info") if isinstance(result, dict) else None
    raw_name = system_info.get("name") if isinstance(system_info, dict) else None
    return {
        "system_name": raw_name if isinstance(raw_name, str) else None,
        "agents": agents,
        "events": events,
        "grades": grades,
        "errors": sorted(set(errors))[:_MAX_ERRORS],
        "events_bad_lines": bad_lines,
    }

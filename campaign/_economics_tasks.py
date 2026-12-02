from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from campaign._economics_io import InputError


def _label(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128:
        raise InputError("invalid raw evidence label")
    return value


def _canonical(name: str, path: Path | None, declared: dict[str, Any]) -> str:
    tasks = declared.get("tasks")
    if not isinstance(tasks, str) or not tasks:
        return name
    condition = Path(tasks).name
    parts = name.split("__")
    role = declared.get("role")
    path_matches = path is not None and Path(os.path.expanduser(str(path.parent))) == Path(os.path.expanduser(tasks))
    if len(parts) == 3 and all(parts) and parts[1] == condition and (path is None or path_matches):
        family, _, instance = parts
        if instance.startswith("i") and instance[1:].isdigit():
            return f"{family}-{instance}"
        return f"{family}__{instance}"
    if not path_matches:
        return name
    mode = {"S1": "solo", "S0k": "silent", "Sk_guard": "team-guard"}.get(role) if isinstance(role, str) else None
    for suffix in sorted({condition, mode or condition}, key=lambda v: (-len(v), v)):
        if suffix and name.endswith(f"-{suffix}") and len(name) > len(suffix) + 1:
            return name[:-(len(suffix) + 1)]
    return name


def _task_pair(task: Any, declared: dict[str, Any]) -> tuple[str, str] | None:
    if not isinstance(task, dict):
        return None
    path = task.get("path")
    if isinstance(path, str) and path:
        name = _label(Path(path).name)
        if name is not None:
            return _canonical(name, Path(path), declared), name
    raw = _label(task.get("name"))
    return (_canonical(raw, None, declared), raw) if raw else None


def _task_name(task: Any, declared: dict[str, Any]) -> str | None:
    pair = _task_pair(task, declared)
    return pair[0] if pair else None


def _task(folder: Path, config: dict[str, Any], result: dict[str, Any], declared: dict[str, Any]) -> tuple[str, str]:
    embedded = result.get("config")
    if not isinstance(embedded, dict):
        embedded = {}
    for doc in (result, config, embedded):
        task_id = doc.get("task_id")
        if isinstance(task_id, str):
            return _label(task_id) or "", task_id
    for task in (config.get("task"), embedded.get("task"), result.get("task_id")):
        if (pair := _task_pair(task, declared)) is not None:
            return pair
    raw = _label(result.get("task_name")) or _label(folder.name.rsplit("__", 1)[0])
    if raw is None:
        raise InputError("raw trial has no task ID")
    return _canonical(raw, None, declared), raw

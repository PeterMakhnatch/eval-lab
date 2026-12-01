from __future__ import annotations

import json
import math
import os
import re
import shlex
import stat
import tomllib
from collections.abc import Mapping
from pathlib import Path
from statistics import median
from typing import Any

from seatcore.agent_system import detect_agent_system_trial
from seatcore.io import (
    check_no_symlink_ancestors,
    parse_iso_epoch,
    parse_jsonl_tolerant,
    read_regular_text,
    read_tolerant_json_object,
)

COOPERBENCH_EVENT_PATHS = (
    "artifacts/logs/cooperbench/events.jsonl",
    "verifier/events.jsonl",
)
COOPERBENCH_MESSAGE_PATHS = (
    "artifacts/logs/cooperbench/messages.jsonl",
    "verifier/messages.jsonl",
)
COOPERBENCH_DETAILS_REL = "verifier/details.json"
COOPERBENCH_ATTRIBUTION_REL = "verifier/seat-attribution.json"
COOPERBENCH_PATCH_DIR_REL = "verifier/patches"
COOPERBENCH_EVENT_KINDS = frozenset(
    {"send", "recv", "peek", "denied", "bad_token", "events_capped"}
)

_DETAIL_MARKERS = frozenset(
    {"merge_ok", "patch_files", "apply_ok", "feature1_passed", "feature2_passed", "dropped_files"}
)
_MODE_KEYS = frozenset({"comms_mode", "communication_mode", "communications_mode"})
_MODES = frozenset({"talk", "silent", "solo"})
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")
_MAX_ROWS = 200_000
_MAX_FILES = 128
_MAX_HUNKS = 10_000
_MAX_OVERLAPS = 10_000


def find_cooperbench_log(trial_dir: Path, rel_paths: tuple[str, ...]) -> Path | None:
    base = Path(trial_dir)
    for relative in rel_paths[:16]:
        candidate = base / relative
        if check_no_symlink_ancestors(candidate, root=base) is not None:
            continue
        try:
            info = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            return candidate
    return None


def _patch_files_present(trial_dir: Path) -> bool:
    patch_dir = trial_dir / COOPERBENCH_PATCH_DIR_REL
    if check_no_symlink_ancestors(patch_dir, root=trial_dir) is not None:
        return False
    try:
        with os.scandir(patch_dir) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_FILES:
                    break
                if entry.name.endswith(".patch") and entry.is_file(follow_symlinks=False):
                    return True
    except OSError:
        return False
    return False


def _read_marker_documents(
    trial_dir: Path,
    result_doc: dict[str, Any] | None,
    config_doc: dict[str, Any] | None,
    lock_doc: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    documents = (result_doc, config_doc, lock_doc)
    loaded: list[dict[str, Any] | None] = []
    for document, name in zip(documents, ("result.json", "config.json", "lock.json"), strict=True):
        if document is not None:
            loaded.append(document)
        else:
            value, error = read_tolerant_json_object(trial_dir / name, root=trial_dir)
            loaded.append(value if error is None else None)
    return loaded[0], loaded[1], loaded[2]


def _task_marker_present(documents: tuple[dict[str, Any] | None, ...]) -> bool:
    for document in documents:
        if not isinstance(document, dict):
            continue
        task_name = document.get("task_name")
        if isinstance(task_name, str) and "cooperbench" in task_name.lower():
            return True
        task = document.get("task")
        if isinstance(task, dict):
            task_path = task.get("path")
            if isinstance(task_path, str) and "cooperbench" in task_path.lower():
                return True
    return False


def _manifest_marker_present(trial_dir: Path) -> bool:
    text, error = read_regular_text(
        trial_dir / "artifacts/manifest.json", max_bytes=4_194_304, root=trial_dir
    )
    return error is None and text is not None and "/logs/cooperbench" in text


def _event_marker_present(trial_dir: Path) -> bool:
    path = trial_dir / "verifier/events.jsonl"
    text, error = read_regular_text(path, max_bytes=16_777_216, root=trial_dir)
    if error is not None or text is None:
        return False
    for line in text.splitlines()[:1_000]:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            return False
        return (
            row.get("kind") in COOPERBENCH_EVENT_KINDS
            and isinstance(row.get("data"), dict)
            and "method" not in row
            and "ok" not in row
        )
    return False


def has_cooperbench_markers(
    trial_dir: Path,
    result_doc: dict[str, Any] | None = None,
    config_doc: dict[str, Any] | None = None,
    lock_doc: dict[str, Any] | None = None,
) -> bool:
    base = Path(trial_dir)
    artifact_logs = (*COOPERBENCH_EVENT_PATHS[:1], *COOPERBENCH_MESSAGE_PATHS[:1])
    if find_cooperbench_log(base, artifact_logs) is not None:
        return True
    if find_cooperbench_log(base, (COOPERBENCH_ATTRIBUTION_REL,)) is not None:
        return True
    if _patch_files_present(base):
        return True
    details, details_error = read_tolerant_json_object(base / COOPERBENCH_DETAILS_REL, root=base)
    if details_error is None and details is not None and _DETAIL_MARKERS.intersection(details):
        return True
    documents = _read_marker_documents(base, result_doc, config_doc, lock_doc)
    return (
        _task_marker_present(documents)
        or _manifest_marker_present(base)
        or _event_marker_present(base)
    )


def detect_ecosystem(
    trial_dir: Path,
    result_doc: dict[str, Any] | None = None,
    config_doc: dict[str, Any] | None = None,
    lock_doc: dict[str, Any] | None = None,
) -> str | None:
    if has_cooperbench_markers(trial_dir, result_doc, config_doc, lock_doc):
        return "cooperbench"
    if detect_agent_system_trial(trial_dir, result_doc):
        return "agent_system"
    return None


def _declared_mode(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    pending: list[tuple[dict[str, Any], int]] = [(value, 0)]
    for _ in range(4_096):
        if not pending:
            break
        document, depth = pending.pop()
        for key, raw_mode in document.items():
            if key in _MODE_KEYS and isinstance(raw_mode, str):
                mode = raw_mode.strip().lower()
                if mode in _MODES:
                    return mode
        if depth < 8:
            for nested in document.values():
                if isinstance(nested, dict):
                    pending.append((nested, depth + 1))
    return None


def _task_toml_mode(config_doc: dict[str, Any] | None, trial_dir: Path) -> str | None:
    if not isinstance(config_doc, dict) or not isinstance(config_doc.get("task"), dict):
        return None
    raw_path = config_doc["task"].get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    task_dir = Path(raw_path)
    if not task_dir.is_absolute():
        task_dir = trial_dir / task_dir
    text, error = read_regular_text(task_dir / "task.toml", max_bytes=1_048_576)
    if error is not None or text is None:
        return None
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    declared = _declared_mode(document)
    if declared is not None:
        return declared
    for key in ("task", "metadata", "cooperbench"):
        nested = document.get(key)
        if isinstance(nested, dict) and nested.get("mode") in _MODES:
            return nested["mode"]
    return document.get("mode") if document.get("mode") in _MODES else None


def infer_comms_mode(
    trial_dir: Path,
    *,
    details: dict[str, Any] | None,
    n_seats: int,
    event_rows: list[dict[str, Any]],
    config_doc: dict[str, Any] | None = None,
) -> str | None:
    assert 0 <= n_seats <= 64
    base = Path(trial_dir)
    if details is None:
        details, _ = read_tolerant_json_object(base / COOPERBENCH_DETAILS_REL, root=base)
    if config_doc is None:
        config_doc, _ = read_tolerant_json_object(base / "config.json", root=base)
    attribution, attribution_error = read_tolerant_json_object(
        base / COOPERBENCH_ATTRIBUTION_REL, root=base
    )
    for document in (details, attribution if attribution_error is None else None, config_doc):
        declared = _declared_mode(document)
        if declared is not None:
            return declared
    declared = _task_toml_mode(config_doc, Path(trial_dir))
    if declared is not None:
        return declared
    rows = event_rows[:_MAX_ROWS]
    if n_seats == 1:
        return "solo"
    if n_seats >= 2 and any(row.get("kind") == "send" for row in rows):
        return "talk"
    if n_seats >= 2 and not any(row.get("kind") in {"send", "recv"} for row in rows):
        return "silent"
    return None


def _event_times(event_rows: list[dict[str, Any]]) -> list[float]:
    times: list[float] = []
    for row in event_rows[:_MAX_ROWS]:
        value = parse_iso_epoch(row.get("t"))
        if value is not None:
            times.append(value)
    return times


def _flatten_step_epochs(step_coop_epochs: Any) -> list[float]:
    if isinstance(step_coop_epochs, Mapping):
        candidates: list[Any] = []
        for values in list(step_coop_epochs.values())[:64]:
            if isinstance(values, (list, tuple)):
                candidates.extend(values[:_MAX_ROWS])
    elif isinstance(step_coop_epochs, (list, tuple)):
        candidates = list(step_coop_epochs[:_MAX_ROWS])
    else:
        candidates = []
    epochs = [parse_iso_epoch(value) for value in candidates[:_MAX_ROWS]]
    return [value for value in epochs if value is not None]


def anchor_cooperbench_epoch(
    event_rows: list[dict[str, Any]],
    messages_by_id: dict[str, dict[str, Any]],
    fallback_start_epoch: Any,
    step_coop_epochs: Any = None,
) -> tuple[float | None, str]:
    event_times = _event_times(event_rows)
    deltas: list[float] = []
    for row in event_rows[:_MAX_ROWS]:
        data = row.get("data")
        if row.get("kind") != "send" or not isinstance(data, dict):
            continue
        message = messages_by_id.get(str(data.get("id")))
        event_time = parse_iso_epoch(row.get("t"))
        message_time = parse_iso_epoch(message.get("timestamp")) if message else None
        if event_time is not None and message_time is not None:
            deltas.append(message_time - event_time)
    if deltas:
        return float(median(deltas)), "messages_exact"
    step_epochs = _flatten_step_epochs(step_coop_epochs)
    if step_epochs and event_times:
        return min(step_epochs) - min(event_times), "atif_coop_steps"
    fallback = parse_iso_epoch(fallback_start_epoch)
    if fallback is not None:
        return fallback, "execution_start"
    return None, "none"


def _diff_path(raw: str, prefix: str) -> str | None:
    token = raw.strip().split("\t", 1)[0]
    try:
        parts = shlex.split(token)
    except ValueError:
        return None
    if not parts:
        return None
    path = parts[0]
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith(prefix) else path


def parse_unified_diff_hunks(patch_text: str) -> dict[str, tuple[tuple[int, int], ...]]:
    assert isinstance(patch_text, str)
    hunks: dict[str, list[tuple[int, int]]] = {}
    old_path: str | None = None
    new_path: str | None = None
    for line in patch_text.splitlines()[:_MAX_ROWS]:
        if line.startswith("diff --git "):
            old_path = None
            new_path = None
        elif line.startswith("--- "):
            old_path = _diff_path(line[4:], "a/")
        elif line.startswith("+++ "):
            new_path = _diff_path(line[4:], "b/")
        elif line.startswith("@@ "):
            match = _HUNK_RE.match(line)
            file_path = new_path or old_path
            if match is None or file_path is None or len(hunks) >= _MAX_FILES:
                continue
            start = int(match.group(1))
            length = int(match.group(2) or "1")
            file_hunks = hunks.setdefault(file_path, [])
            if len(file_hunks) < _MAX_HUNKS:
                file_hunks.append((start, length))
    return {name: tuple(ranges) for name, ranges in sorted(hunks.items())}


def find_hunk_overlaps(
    hunks_by_seat: dict[str, dict[str, tuple[tuple[int, int], ...]]]
) -> list[dict[str, Any]]:
    seats = sorted(hunks_by_seat)[:64]
    overlaps: list[dict[str, Any]] = []
    for left_index, left_seat in enumerate(seats):
        for right_seat in seats[left_index + 1 :]:
            left_files = hunks_by_seat[left_seat]
            right_files = hunks_by_seat[right_seat]
            common_files = sorted(left_files.keys() & right_files.keys())[:2_048]
            for file_path in common_files:
                for a_start, a_length in left_files[file_path][:4_096]:
                    for b_start, b_length in right_files[file_path][:4_096]:
                        a_end = a_start + a_length
                        b_end = b_start + b_length
                        if a_start < b_end and b_start < a_end:
                            overlaps.append(
                                {
                                    "file": file_path,
                                    "seats": [left_seat, right_seat],
                                    "ranges": [[a_start, a_end], [b_start, b_end]],
                                }
                            )
                            if len(overlaps) >= _MAX_OVERLAPS:
                                return overlaps
    return overlaps


def _count_seats(trial_dir: Path, config_doc: dict[str, Any] | None, details: dict[str, Any] | None) -> int:
    seats_dir = trial_dir / "seats"
    if check_no_symlink_ancestors(seats_dir, root=trial_dir) is None:
        try:
            with os.scandir(seats_dir) as entries:
                names = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
                if names:
                    return min(len(names[:64]), 64)
        except OSError:
            pass
    if isinstance(config_doc, dict) and isinstance(config_doc.get("participants"), list):
        return min(len(config_doc["participants"]), 64)
    if isinstance(details, dict) and isinstance(details.get("patch_files"), dict):
        return min(len(details["patch_files"]), 64)
    return 0


def _load_patch_hunks(trial_dir: Path) -> tuple[dict[str, dict[str, tuple[tuple[int, int], ...]]], list[str]]:
    hunks: dict[str, dict[str, tuple[tuple[int, int], ...]]] = {}
    errors: list[str] = []
    patch_dir = trial_dir / COOPERBENCH_PATCH_DIR_REL
    if check_no_symlink_ancestors(patch_dir, root=trial_dir) is not None:
        return hunks, errors
    try:
        names = sorted(
            entry.name
            for entry in os.scandir(patch_dir)
            if entry.name.endswith(".patch") and entry.name != "merged.patch"
        )
    except OSError:
        return hunks, errors
    for name in names[:_MAX_FILES]:
        relative = f"{COOPERBENCH_PATCH_DIR_REL}/{name}"
        text, error = read_regular_text(trial_dir / relative, max_bytes=16_777_216, root=trial_dir)
        if error is not None:
            errors.append(f"{relative}: {error}")
        elif text is not None:
            hunks[Path(name).stem] = parse_unified_diff_hunks(text)
    return hunks, errors


def _json_output_hunks(
    hunks: dict[str, dict[str, tuple[tuple[int, int], ...]]]
) -> dict[str, dict[str, list[list[int]]]]:
    return {
        seat: {name: [[start, length] for start, length in ranges] for name, ranges in files.items()}
        for seat, files in hunks.items()
    }


def load_cooperbench_bundle(
    trial_dir: Path, *, fallback_start_epoch: Any = None, step_coop_epochs: Any = None
) -> dict[str, Any]:
    base = Path(trial_dir)
    errors: list[str] = []
    details, details_error = read_tolerant_json_object(base / COOPERBENCH_DETAILS_REL, root=base)
    attribution, attribution_error = read_tolerant_json_object(
        base / COOPERBENCH_ATTRIBUTION_REL, root=base
    )
    config_doc, config_error = read_tolerant_json_object(base / "config.json", root=base)
    for name, error in (
        (COOPERBENCH_DETAILS_REL, details_error),
        (COOPERBENCH_ATTRIBUTION_REL, attribution_error),
        ("config.json", config_error),
    ):
        if error is not None:
            errors.append(f"{name}: {error}")
    events_path = find_cooperbench_log(base, COOPERBENCH_EVENT_PATHS)
    if events_path is None:
        event_rows, events_bad_lines, events_error = [], 0, "missing"
    else:
        event_rows, events_bad_lines, events_error = parse_jsonl_tolerant(events_path, root=base)
        if events_error is not None and events_error != "missing":
            errors.append(f"events: {events_error}")
    messages_path = find_cooperbench_log(base, COOPERBENCH_MESSAGE_PATHS)
    if messages_path is None:
        messages: list[dict[str, Any]] = []
    else:
        messages, _, messages_error = parse_jsonl_tolerant(messages_path, root=base)
        if messages_error is not None:
            errors.append(f"messages: {messages_error}")
    messages_by_id = {
        row["id"]: row
        for row in messages[:_MAX_ROWS]
        if isinstance(row.get("id"), str) and row["id"]
    }
    anchor, anchor_source = anchor_cooperbench_epoch(
        event_rows, messages_by_id, fallback_start_epoch, step_coop_epochs
    )
    events: list[dict[str, Any]] = []
    for row in event_rows:
        event_time = parse_iso_epoch(row.get("t"))
        epoch = anchor + event_time if anchor is not None and event_time is not None else None
        events.append(dict(row, epoch=epoch))
    hunks, patch_errors = _load_patch_hunks(base)
    errors.extend(patch_errors)
    n_seats = _count_seats(base, config_doc, details)
    return {
        "events": events,
        "events_path": events_path.relative_to(base).as_posix() if events_path else None,
        "events_bad_lines": events_bad_lines,
        "events_error": events_error,
        "messages": messages,
        "messages_by_id": messages_by_id,
        "messages_path": messages_path.relative_to(base).as_posix() if messages_path else None,
        "anchor_epoch": anchor,
        "anchor_source": anchor_source,
        "details": details,
        "attribution": attribution,
        "hunks": _json_output_hunks(hunks),
        "hunk_overlaps": find_hunk_overlaps(hunks),
        "comms_mode": infer_comms_mode(
            base, details=details, n_seats=n_seats, event_rows=event_rows, config_doc=config_doc
        ),
        "errors": errors,
    }


def _holdout_start_epoch(board_rows: list[dict[str, Any]]) -> tuple[bool, float | None]:
    marker = False
    start_epoch = None
    for row in board_rows[:_MAX_ROWS]:
        if row.get("event") == "holdout_start" or row.get("type") == "holdout_start":
            marker = True
            if start_epoch is None:
                start_epoch = parse_iso_epoch(row.get("ts"))
    return marker, start_epoch


def _finite_wall(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def load_bespoke_holdout_messages(
    trial_dir: Path, board_rows: list[dict[str, Any]], fallback_start_epoch: Any
) -> list[dict[str, Any]]:
    base = Path(trial_dir)
    marker, start_epoch = _holdout_start_epoch(board_rows)
    marker_paths = tuple(f"artifacts/app/tools/{name}" for name in ("holdout.py", "holdout_hub_plugin.py", "game_plugin.py"))
    marker = marker or find_cooperbench_log(base, marker_paths) is not None
    if not marker:
        return []
    anchor = start_epoch if start_epoch is not None else parse_iso_epoch(fallback_start_epoch)
    if anchor is None:
        return []
    rows, _, error = parse_jsonl_tolerant(base / "verifier/messages.jsonl", root=base)
    if error is not None and error != "missing":
        return []
    output: list[dict[str, Any]] = []
    for row in rows[:_MAX_ROWS]:
        wall = _finite_wall(row.get("wall"))
        if wall is None:
            continue
        output.append(dict(row, ts=anchor + wall, sender_seat=row.get("seat"), source="holdout_messages"))
    return sorted(output, key=lambda row: row["ts"])

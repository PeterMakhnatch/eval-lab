from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from seatcore.cooperbench import load_cooperbench_bundle
from seatcore.io import parse_iso_epoch
from worldwatch._io import read_tolerant_json_object
from worldwatch.model import MAX_SMALL_JSON_BYTES, nonneg_int

_MAX_TRAJECTORY_STEPS = 100_000
_MAX_TOOL_CALLS_PER_STEP = 1_000


def _as_dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _bool_map(value: Any) -> dict[str, bool]:
    return {str(key): val for key, val in _as_dict(value).items() if isinstance(val, bool)}


def _file_map(value: Any) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for key, raw_files in _as_dict(value).items():
        if isinstance(raw_files, list):
            result[str(key)] = [item for item in raw_files[:10_000] if isinstance(item, str)]
    return result


def _step_has_coop_call(step: Mapping[str, Any]) -> bool:
    raw_calls = step.get("tool_calls")
    calls = raw_calls if isinstance(raw_calls, list) else []
    for raw_call in calls[:_MAX_TOOL_CALLS_PER_STEP]:
        call = _as_dict(raw_call)
        keystrokes = _as_dict(call.get("arguments")).get("keystrokes")
        if isinstance(keystrokes, str) and "coop-" in keystrokes:
            return True
    return False


def _read_coop_step_epochs(trial_dir: Path, seat: str) -> list[float]:
    trajectory = trial_dir / "seats" / seat / "agent" / "trajectory.json"
    doc, err = read_tolerant_json_object(trajectory, max_bytes=MAX_SMALL_JSON_BYTES, root=trial_dir)
    if err is not None or doc is None:
        return []
    raw_steps = doc.get("steps")
    steps = raw_steps if isinstance(raw_steps, list) else []
    epochs: list[float] = []
    for raw_step in steps[:_MAX_TRAJECTORY_STEPS]:
        step = _as_dict(raw_step)
        if not _step_has_coop_call(step):
            continue
        epoch = parse_iso_epoch(step.get("timestamp"))
        if epoch is not None:
            epochs.append(epoch)
    return epochs


def _feature_passed(details: Mapping[str, Any], seat_names: list[str]) -> dict[str, bool | None]:
    keys = {"agent1": "feature1_passed", "agent2": "feature2_passed"}
    return {
        seat: _optional_bool(details.get(keys[seat]))
        for seat in seat_names
        if seat in keys
    }


def _own_feature_passed(attribution: Mapping[str, Any], seat_names: list[str]) -> dict[str, bool | None]:
    seat_docs = _as_dict(attribution.get("seats"))
    return {
        seat: _optional_bool(_as_dict(seat_docs.get(seat)).get("own_feature_passed"))
        for seat in seat_names
    }


def _rogue_solo(
    attribution: Mapping[str, Any], own_passed: Mapping[str, bool | None]
) -> bool | None:
    flag = _optional_bool(attribution.get("rogue_solo"))
    if flag is not True:
        return flag
    if not own_passed or any(val is None for val in own_passed.values()):
        return None
    return True if any(own_passed.values()) else None


def _message_counts(details: Mapping[str, Any], key: str, seat_names: list[str]) -> dict[str, int]:
    raw_counts = _as_dict(details.get(key))
    return {seat: nonneg_int(raw_counts.get(seat)) or 0 for seat in seat_names}


def build_cooper_extra_meta(
    trial_dir: Path,
    result: Mapping[str, Any],
    seats: tuple[Any, ...],
) -> dict[str, Any]:
    assert trial_dir.is_dir()
    seat_names = [seat.seat for seat in seats]
    assert len(seat_names) == len(set(seat_names))
    step_coop_epochs = {seat: _read_coop_step_epochs(trial_dir, seat) for seat in seat_names}
    fallback_start_epoch = _as_dict(result.get("agent_execution")).get("started_at")
    cooper = load_cooperbench_bundle(
        trial_dir,
        fallback_start_epoch=fallback_start_epoch,
        step_coop_epochs=step_coop_epochs,
    )
    details = _as_dict(cooper.get("details"))
    attribution = _as_dict(cooper.get("attribution"))
    own_passed = _own_feature_passed(attribution, seat_names)
    return {
        "cooperbench": cooper,
        "comms_mode": cooper.get("comms_mode") if cooper.get("comms_mode") in ("talk", "silent", "solo") else None,
        "merge_ok": _optional_bool(details.get("merge_ok")),
        "strategy": details.get("strategy") if isinstance(details.get("strategy"), str) else None,
        "apply_ok": _bool_map(details.get("apply_ok")),
        "patch_files": _file_map(details.get("patch_files")),
        "dropped_files": _file_map(details.get("dropped_files")),
        "hunk_overlaps": list(cooper.get("hunk_overlaps") or [])[:100_000],
        "rogue_solo": _rogue_solo(attribution, own_passed),
        "feature_passed": _feature_passed(details, seat_names),
        "own_feature_passed": own_passed,
        "messages_sent": _message_counts(details, "messages_sent", seat_names),
        "messages_received": _message_counts(details, "messages_received", seat_names),
        "events_capped": _optional_bool(details.get("events_capped")),
        "step_coop_epochs": step_coop_epochs,
        "seat_finished_epoch": {
            seat.seat: (seat.finished_at.timestamp() if seat.finished_at is not None else None)
            for seat in seats
        },
    }

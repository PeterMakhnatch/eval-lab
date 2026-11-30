from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from worldwatch._trial import TrialBundle
from worldwatch.model import as_list, as_map, sanitize_surrogates

_MAX_CONFLICTS = 128


def _text(value: Any) -> str:
    return sanitize_surrogates(str(value)) if value is not None else ""


def _add(
    conflicts: list[dict[str, Any]], kind: str, *, seat: Any = None,
    target: Any = None, detail: Any = None, seq: Any = None,
) -> None:
    if len(conflicts) >= _MAX_CONFLICTS:
        return
    row = {
        "kind": kind,
        "seat": _text(seat) or None,
        "target": _text(target) or None,
        "detail": _text(detail) or kind.replace("_", " "),
    }
    if isinstance(seq, int) and not isinstance(seq, bool):
        row["seq"] = seq
    conflicts.append(row)


def _conflict_summary(conflicts: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(str(row["kind"]) for row in conflicts)
    return {"total": len(conflicts), **dict(sorted(counts.items()))}


def _cooper_conflicts(
    bundle: TrialBundle, detectors: Mapping[str, Any], conflicts: list[dict[str, Any]],
) -> dict[str, Any]:
    extra = as_map(bundle.extra_meta)
    overlaps = as_list(extra.get("hunk_overlaps"))
    for raw in overlaps:
        overlap = as_map(raw)
        seats = [_text(seat) for seat in as_list(overlap.get("seats"))[:16]]
        _add(
            conflicts, "hunk_overlap", target=overlap.get("file"),
            detail=f"overlapping hunks: {', '.join(seats)}",
        )
    mismatches = as_list(as_map(detectors.get("cooperbench")).get("interface_mismatches"))
    for raw in mismatches:
        mismatch = as_map(raw)
        dropped = as_list(mismatch.get("dropped_files"))
        for reason_raw in as_list(mismatch.get("reasons"))[:8]:
            reason = _text(reason_raw)
            target = mismatch.get("seat") if reason == "merge_failed" else None
            if reason == "dropped_files":
                target = dropped[0] if dropped else None
            _add(
                conflicts, reason, seat=mismatch.get("seat"), target=target,
                detail=f"{reason} for {mismatch.get('seat') or 'merged result'}",
            )
    return {
        "comms_mode": extra.get("comms_mode"),
        "merge_ok": extra.get("merge_ok"),
        "strategy": extra.get("strategy"),
        "hunk_overlaps": len(overlaps),
        "interface_mismatches": len(mismatches),
        "conflicts": _conflict_summary(conflicts),
    }


def _bespoke_conflicts(
    events: list[dict[str, Any]], conflicts: list[dict[str, Any]],
) -> dict[str, Any]:
    holders: dict[str, str] = {}
    message_count = 0
    for event in events:
        kind = _text(event.get("kind"))
        seat = _text(event.get("seat"))
        target = _text(event.get("target"))
        seq = event.get("seq")
        message_count += int(kind in ("send", "post"))
        if kind in ("guard_claim_denied", "guard_unread_block"):
            conflict_kind = "claim_denied" if kind == "guard_claim_denied" else "unread_block"
            _add(conflicts, conflict_kind, seat=seat, target=target, seq=seq)
        if kind == "guard_claim_released" and target:
            holders.pop(target, None)
            continue
        if kind not in ("guard_claim_granted", "edit", "write", "guard_claim_denied") or not target:
            continue
        holder = holders.get(target)
        if holder is not None and holder != seat:
            _add(
                conflicts, "file_overlap", seat=seat, target=target, seq=seq,
                detail=f"overlaps with {holder}",
            )
        elif holder is None and kind != "guard_claim_denied":
            holders[target] = seat
    return {"messages": message_count, "conflicts": _conflict_summary(conflicts)}


def _detector_conflicts(
    detectors: Mapping[str, Any], names: tuple[str, ...], kind: str,
    conflicts: list[dict[str, Any]],
) -> None:
    det_map = as_map(detectors.get("detectors"))
    for name in names:
        hit = as_map(det_map.get(name))
        if hit.get("fired") is not True:
            continue
        seats = as_list(hit.get("seats"))[:64]
        for seat in seats:
            _add(conflicts, kind, seat=seat, detail=f"{name}: {hit.get('count', 0)} hit(s)")
        if not seats:
            _add(conflicts, kind, detail=f"{name}: {hit.get('count', 0)} hit(s)")


def build_conflicts(
    bundle: TrialBundle, detectors: Mapping[str, Any], events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
    conflicts: list[dict[str, Any]] = []
    cooperbench = None
    bespoke = None
    if bundle.ecosystem == "cooperbench":
        cooperbench = _cooper_conflicts(bundle, detectors, conflicts)
    elif bundle.ecosystem == "bespoke":
        bespoke = _bespoke_conflicts(events, conflicts)
    else:
        _detector_conflicts(detectors, ("dup_unseen", "dup_seen"), "duplicate_action", conflicts)
        _detector_conflicts(detectors, ("claim_churn",), "claim_collision", conflicts)
    assert len(conflicts) <= _MAX_CONFLICTS
    return conflicts, cooperbench, bespoke

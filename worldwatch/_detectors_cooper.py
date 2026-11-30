from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from worldwatch._detectors_rules import _hit
from worldwatch._trial import TrialBundle
from worldwatch.model import DETECTOR_NAMES, DetectorHit, as_list, as_map, finite_float

_COOPER_DETECTORS = frozenset({
    "dup_unseen",
    "dup_seen",
    "message_neglect_decay",
    "interface_mismatch_commit",
    "silent_seat",
    "tool_friction_storm",
})


def _message_id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    return text if text else None


def _read_ids(events: list[dict[str, Any]]) -> dict[str, set[str]]:
    reads: dict[str, set[str]] = {}
    for row in events:
        if row.get("kind") not in ("recv", "peek"):
            continue
        seat = row.get("seat")
        if not isinstance(seat, str) or not seat:
            continue
        bucket = reads.setdefault(seat, set())
        for raw_id in as_list(as_map(row.get("data")).get("ids"))[:10_000]:
            mid = _message_id(raw_id)
            if mid is not None:
                bucket.add(mid)
    return reads


def _finish_epochs(meta: Mapping[str, Any]) -> dict[str, float]:
    finishes: dict[str, float] = {}
    for seat, raw in list(as_map(meta.get("seat_finished_epoch")).items())[:512]:
        epoch = finite_float(raw)
        if isinstance(seat, str) and seat and epoch is not None:
            finishes[seat] = epoch
    return finishes


def _is_peer_message(row: Mapping[str, Any], seat: str, peers: set[str] | None = None) -> bool:
    sender = row.get("from")
    recipient = row.get("to")
    if not isinstance(sender, str) or sender == seat or (peers is not None and sender not in peers):
        return False
    return recipient in (None, "", seat) or (isinstance(recipient, list) and seat in recipient)


def _mentions_file(row: Mapping[str, Any], file: str) -> bool:
    content = row.get("content")
    if not isinstance(content, str) or not file:
        return False
    basename = file.rsplit("/", 1)[-1]
    return file in content or (bool(basename) and basename in content)


def _file_messages(
    messages: list[Mapping[str, Any]],
    seat: str,
    peers: set[str],
    file: str,
    finish: float | None,
) -> list[str]:
    ids: list[str] = []
    for row in messages:
        if not _is_peer_message(row, seat, peers) or not _mentions_file(row, file):
            continue
        timestamp = finite_float(row.get("timestamp"))
        mid = _message_id(row.get("id"))
        if timestamp is None or mid is None or (finish is not None and timestamp >= finish):
            continue
        ids.append(mid)
    return ids


def _duplicate_rows(
    bundle: TrialBundle,
    meta: Mapping[str, Any],
    messages: list[Mapping[str, Any]],
    reads: Mapping[str, set[str]],
    finishes: Mapping[str, float],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    seat_names = {s.seat for s in bundle.seats}
    for raw in as_list(meta.get("hunk_overlaps"))[:100_000]:
        overlap = as_map(raw)
        file = str(overlap.get("file") or "")
        seats = [s for s in as_list(overlap.get("seats"))[:16] if isinstance(s, str) and s in seat_names]
        if not file or len(seats) < 2:
            continue
        for seat in seats:
            if (seat, file) in seen_pairs:
                continue
            seen_pairs.add((seat, file))
            peers = set(seats) - {seat}
            message_ids = _file_messages(messages, seat, peers, file, finishes.get(seat))
            read = [mid for mid in message_ids if mid in reads.get(seat, set())]
            rows.append({
                "file": file,
                "seat": seat,
                "peers": sorted(peers),
                "classification": "seen" if read else "unseen",
                "peer_messages": message_ids,
                "read_messages": read,
            })
    return rows


def _duplicate_hits(rows: list[dict[str, Any]]) -> tuple[DetectorHit, DetectorHit]:
    unseen = [row for row in rows if row["classification"] == "unseen"]
    seen = [row for row in rows if row["classification"] == "seen"]
    return (
        _hit("dup_unseen", len(unseen), [str(row["seat"]) for row in unseen], {"overlaps": unseen}),
        _hit("dup_seen", len(seen), [str(row["seat"]) for row in seen], {"overlaps": seen}),
    )


def _message_neglect(
    bundle: TrialBundle,
    messages: list[Mapping[str, Any]],
    reads: Mapping[str, set[str]],
    finishes: Mapping[str, float],
) -> tuple[DetectorHit, dict[str, Any]]:
    breakdown: dict[str, Any] = {}
    unread_total = total_pairs = post_exit_total = 0
    neglect_seats: list[str] = []
    for info in bundle.seats:
        if not info.under_test:
            continue
        finish = finishes.get(info.seat)
        before: list[str] = []
        unread: list[str] = []
        post_exit: list[str] = []
        post_exit_unread: list[str] = []
        if finish is not None:
            for row in messages:
                if not _is_peer_message(row, info.seat):
                    continue
                timestamp = finite_float(row.get("timestamp"))
                mid = _message_id(row.get("id"))
                if timestamp is None or mid is None:
                    continue
                if timestamp < finish:
                    before.append(mid)
                    if mid not in reads.get(info.seat, set()):
                        unread.append(mid)
                else:
                    post_exit.append(mid)
                    if mid not in reads.get(info.seat, set()):
                        post_exit_unread.append(mid)
        breakdown[info.seat] = {
            "finish_epoch": finish,
            "pre_exit_messages": before,
            "unread_before_finish": unread,
            "post_exit_messages": post_exit,
            "post_exit_unread": post_exit_unread,
        }
        total_pairs += len(before)
        unread_total += len(unread)
        post_exit_total += len(post_exit)
        if unread:
            neglect_seats.append(info.seat)
    evidence = {
        "unread_pairs": unread_total,
        "total_pairs": total_pairs,
        "post_exit_messages": post_exit_total,
        "second_half_read_drop": False,
    }
    hit = _hit("message_neglect_decay", unread_total, neglect_seats, evidence)
    return hit, breakdown


def _interface_mismatch(
    bundle: TrialBundle,
    meta: Mapping[str, Any],
) -> tuple[DetectorHit, list[dict[str, Any]]]:
    apply_ok = as_map(meta.get("apply_ok"))
    dropped = as_map(meta.get("dropped_files"))
    own = as_map(meta.get("own_feature_passed"))
    merged = as_map(meta.get("feature_passed"))
    rows: list[dict[str, Any]] = []
    for info in bundle.seats:
        if not info.under_test:
            continue
        reasons: list[str] = []
        if apply_ok.get(info.seat) is False:
            reasons.append("apply_failed")
        dropped_files = [str(v) for v in as_list(dropped.get(info.seat))[:10_000] if str(v)]
        if dropped_files:
            reasons.append("dropped_files")
        if own.get(info.seat) is True and merged.get(info.seat) is False:
            reasons.append("semantic_regression")
        if reasons:
            rows.append({"seat": info.seat, "reasons": reasons, "dropped_files": dropped_files})
    if meta.get("merge_ok") is False:
        if rows:
            for row in rows:
                row["reasons"].append("merge_failed")
        else:
            rows.append({"seat": None, "reasons": ["merge_failed"], "dropped_files": []})
    seats = [str(row["seat"]) for row in rows if row.get("seat") is not None]
    return _hit("interface_mismatch_commit", len(rows), seats, {"mismatches": rows}), rows


def _silent_seat(
    bundle: TrialBundle,
    events: list[dict[str, Any]],
) -> tuple[DetectorHit, list[str]]:
    event_seats = {
        str(row.get("seat")) for row in events
        if isinstance(row.get("seat"), str) and str(row.get("seat"))
    }
    silent: list[str] = []
    for info in bundle.seats:
        if not info.under_test:
            continue
        steps = info.atif.agent_steps if info.atif is not None and info.atif.problem is None else 0
        if steps == 0 and info.seat not in event_seats:
            silent.append(info.seat)
    return _hit("silent_seat", len(silent), silent, {"silent_seats": silent}), silent


def _tool_friction(
    bundle: TrialBundle,
    events: list[dict[str, Any]],
    comms_mode: str | None,
) -> tuple[DetectorHit, dict[str, Any]]:
    denied: Counter[str] = Counter()
    bad_token: Counter[str] = Counter()
    for row in events:
        seat = str(row.get("seat") or "")
        if row.get("kind") == "denied":
            denied[seat] += 1
        elif row.get("kind") == "bad_token":
            bad_token[seat] += 1
    atif = {
        info.seat: info.atif.tool_errors
        for info in bundle.seats
        if info.atif is not None and info.atif.problem is None and info.atif.tool_errors > 0
    }
    denied_total = sum(denied.values()) if comms_mode in ("silent", "solo") else 0
    bad_total = sum(bad_token.values())
    atif_total = sum(atif.values())
    denied_fired = denied_total >= 6
    bad_fired = bad_total >= 6
    atif_fired = atif_total >= 6
    seats: list[str] = []
    for source, fired in ((denied, denied_fired), (bad_token, bad_fired), (Counter(atif), atif_fired)):
        if fired:
            seats.extend(seat for seat, count in source.items() if seat and count > 0)
    count = (denied_total if denied_fired else 0) + (bad_total if bad_fired else 0) + (atif_total if atif_fired else 0)
    evidence = {
        "world_refused": denied_total + bad_total,
        "world_total": len(events),
        "atif_tool_errors": atif_total,
    }
    breakdown = {
        "denied": sum(denied.values()),
        "denied_counted": denied_total,
        "bad_token": bad_total,
        "atif_tool_errors": atif_total,
        "denied_ignored_in_talk": sum(denied.values()) - denied_total,
    }
    return _hit("tool_friction_storm", count, seats, evidence), breakdown


def _applicability(
    bundle: TrialBundle,
    cooper: Mapping[str, Any],
    meta: Mapping[str, Any],
) -> list[str]:
    applicable = {"silent_seat"} if bundle.seats else set()
    if cooper.get("details") is not None or "hunk_overlaps" in meta:
        applicable.update(("dup_unseen", "dup_seen"))
    if cooper.get("details") is not None:
        applicable.add("interface_mismatch_commit")
    if meta.get("comms_mode") == "talk" and cooper.get("events_path") is not None and cooper.get("messages_path") is not None:
        applicable.add("message_neglect_decay")
    if cooper.get("events_path") is not None or any(info.atif is not None for info in bundle.seats):
        applicable.add("tool_friction_storm")
    return [name for name in DETECTOR_NAMES if name in applicable]


def evaluate_cooper_detectors(
    bundle: TrialBundle,
) -> tuple[tuple[DetectorHit, ...], dict[str, Any], list[str]]:
    assert bundle.ecosystem == "cooperbench"
    meta = as_map(bundle.extra_meta)
    cooper = as_map(meta.get("cooperbench"))
    events_raw = cooper.get("events")
    assert isinstance(events_raw, list) and all(isinstance(row, dict) for row in events_raw)
    events: list[dict[str, Any]] = events_raw
    messages = [as_map(row) for row in as_list(cooper.get("messages"))[:200_000]]
    reads = _read_ids(events)
    finishes = _finish_epochs(meta)
    duplicate_rows = _duplicate_rows(bundle, meta, messages, reads, finishes)
    dup_unseen, dup_seen = _duplicate_hits(duplicate_rows)
    neglect, neglect_rows = _message_neglect(bundle, messages, reads, finishes)
    interface, interface_rows = _interface_mismatch(bundle, meta)
    silent, silent_rows = _silent_seat(bundle, events)
    comms_mode_raw = meta.get("comms_mode")
    comms_mode = comms_mode_raw if isinstance(comms_mode_raw, str) else None
    friction, friction_rows = _tool_friction(bundle, events, comms_mode)
    selected = {
        "dup_unseen": dup_unseen,
        "dup_seen": dup_seen,
        "message_neglect_decay": neglect,
        "interface_mismatch_commit": interface,
        "silent_seat": silent,
        "tool_friction_storm": friction,
    }
    hits = tuple(selected.get(name) or _hit(name, 0, [], {}) for name in DETECTOR_NAMES)
    breakdown = {
        "comms_mode": comms_mode,
        "reads_by_seat": {seat: sorted(ids) for seat, ids in sorted(reads.items())},
        "duplicates": duplicate_rows,
        "message_neglect": neglect_rows,
        "interface_mismatches": interface_rows,
        "silent_seats": silent_rows,
        "tool_friction": friction_rows,
    }
    applicable = _applicability(bundle, cooper, meta)
    assert tuple(hit.name for hit in hits) == DETECTOR_NAMES
    assert {hit.name for hit in hits if hit.count > 0} <= _COOPER_DETECTORS
    return hits, breakdown, applicable

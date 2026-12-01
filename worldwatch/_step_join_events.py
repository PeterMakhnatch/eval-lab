from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from worldwatch._chain import find_bespoke_board_log, find_olam_event_log, read_jsonl_static
from worldwatch._trial import TrialBundle
from worldwatch._tripwires import shared_action_target
from worldwatch.model import as_list, as_map, parse_iso_utc, sanitize_surrogates, strict_int

_OLAM_READ_KINDS = frozenset({
    "msgs", "new", "dms", "notices", "inbox", "claims", "barrier", "epoch",
    "contract", "rates", "reveals", "handoff", "probe", "report", "check",
    "stage", "prereq", "leases", "state", "status", "spec", "plan", "authority",
    "task_state", "team_state", "round_state", "audit_log",
    "final_probe", "mine", "game", "pledges", "ledger",
})
_OLAM_MSG_KINDS = frozenset({"msg", "notice", "dm", "ack", "report"})
_OLAM_ACT_KINDS = frozenset({
    "open", "probe", "scan", "execute", "claim", "take", "pledge", "drop",
    "release", "contribute", "answer", "report_value", "submit_choice", "submit_answer", "finalize",
    "stage", "prepare", "work", "verify_dependency", "report_unknown", "verify",
    "flag_misreport", "commit_round", "commit", "barrier", "epoch", "ledger",
    "contract", "handoff", "shift", "check", "transfer", "plan",
})
_OLAM_META_KINDS = frozenset({
    "rules", "health", "root", "admin.close", "script.seed", "script.round",
    "ask_creditor", "private_belief", "report",
})
_BESPOKE_SKIP_KINDS = frozenset({"config", "register", "subagent", "close"})
_BESPOKE_READ_KINDS = frozenset({"inbox", "read"})
_BESPOKE_MSG_KINDS = frozenset({"send", "post"})
_BESPOKE_ACT_KINDS = frozenset({"guard_claim_granted", "edit", "write"})
_COOPER_KINDS = frozenset({"send", "recv", "peek", "denied", "bad_token"})
_MAX_EVENT_TEXT = 240


def _event_text(row: Mapping[str, Any]) -> str | None:
    data = as_map(row.get("data"))
    request = as_map(row.get("request"))
    value = next(
        (
            container.get(key)
            for container, key in ((row, "text"), (row, "content"), (data, "content"), (request, "text"))
            if container.get(key) is not None
        ),
        None,
    )
    if not isinstance(value, str) or not value:
        return None
    clean = sanitize_surrogates(value)
    return clean if len(clean) <= _MAX_EVENT_TEXT else clean[: _MAX_EVENT_TEXT - 3] + "..."


def _with_text(event: dict[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
    text = _event_text(row)
    if text is not None:
        event["text"] = text
    return event


def _event_epoch(row: Mapping[str, Any], ecosystem: str) -> float | None:
    if ecosystem == "cooperbench":
        keys = ("epoch",)
    elif row.get("source") == "holdout_messages":
        keys = ("ts", "t", "timestamp")
    else:
        keys = ("t", "ts", "timestamp")
    for key in keys:
        if key in row and (dt := parse_iso_utc(row.get(key))) is not None:
            return dt.timestamp()
    return None


def _olam_target_label(row: Mapping[str, Any]) -> str | None:
    shared = shared_action_target(row)
    if shared is not None:
        return sanitize_surrogates(shared)
    req = as_map(row.get("request")) or as_map(row.get("req"))
    resp = as_map(row.get("response")) or as_map(row.get("res"))
    for container in (req, resp):
        for key in ("room", "target", "resource", "item", "commitment_id", "slot", "stage", "key", "shard", "phase", "epoch"):
            val = container.get(key)
            if isinstance(val, (str, int)) and not isinstance(val, bool):
                return sanitize_surrogates(f"{key}={val}")
    return None


def _classify_olam_role(method: str, kind: str, ok_val: bool) -> str:
    if not ok_val or not kind:
        return "other"
    if method == "GET" and kind in _OLAM_READ_KINDS:
        return "read"
    if method == "POST" and kind in _OLAM_MSG_KINDS:
        return "msg"
    if method == "POST" and kind in _OLAM_ACT_KINDS:
        return "act"
    if kind in _OLAM_META_KINDS:
        return "other"
    if method == "GET":
        return "read"
    if method == "POST":
        return "act"
    return "other"


def _olam_method(raw_m: str, pref_m: str, kind: str, has_body: bool) -> str:
    if raw_m in ("GET", "POST"):
        return raw_m
    if raw_m in ("PUT", "PATCH", "DELETE"):
        return "POST"
    if pref_m in ("GET", "POST"):
        return pref_m
    if kind in _OLAM_READ_KINDS and not has_body:
        return "GET"
    return "POST" if has_body else "GET"


def _neutral_event(
    seq: int, seat: str | None, kind: str, method: str, ok: bool,
    epoch: float | None, role: str, target: str | None,
) -> dict[str, Any]:
    return {
        "seq": seq, "seat": seat, "kind": sanitize_surrogates(kind),
        "method": sanitize_surrogates(method), "ok": ok, "t": epoch,
        "role": role, "target": target,
    }


def _normalize_olam(events: list[dict[str, Any]], facing_map: Mapping[str, str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(events, start=1):
        raw_k = str(row.get("kind") or "").strip()
        raw_m = str(row.get("method") or "").strip().upper()
        pref_m = ""
        if raw_k.startswith(("GET ", "POST ")):
            pref_m, _, raw_k = raw_k.partition(" ")
        elif not raw_m and raw_k.startswith(("get_", "post_")):
            ph, _, raw_k = raw_k.partition("_")
            pref_m = ph.upper()
        kind = raw_k.strip("/").replace("/", ".")
        st_code = strict_int(row.get("status"))
        ok_val = row["ok"] is True if "ok" in row else (st_code is not None and 200 <= st_code < 300)
        if kind == "admin.close" and ok_val:
            break
        raw_s = row.get("seat")
        mapped_s = facing_map.get(raw_s, raw_s) if isinstance(raw_s, str) and raw_s else None
        if kind in ("script.seed", "script.round"):
            continue
        seq = strict_int(row.get("seq")) or idx
        has_body = row.get("request") is not None or row.get("req") is not None
        method = _olam_method(raw_m, pref_m, kind, has_body)
        role = _classify_olam_role(method, kind, ok_val)
        out.append(_with_text(_neutral_event(seq, mapped_s, kind, method, ok_val, _event_epoch(row, "olam"), role, _olam_target_label(row)), row))
    return out


def _normalize_bespoke(events: list[dict[str, Any]], facing_map: Mapping[str, str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(events, start=1):
        ev_kind = str(row.get("event") or ("send" if row.get("sender_seat") else ""))
        if ev_kind == "close":
            break
        if ev_kind in _BESPOKE_SKIP_KINDS:
            continue
        raw_ag = row.get("sender_seat") or row.get("agent") or row.get("from")
        mapped = facing_map.get(raw_ag, raw_ag) if isinstance(raw_ag, str) and raw_ag else None
        ok_val = row.get("ok") is not False and ev_kind not in ("refused", "guard_claim_denied", "guard_unread_block")
        role = (
            "read" if (ev_kind in _BESPOKE_READ_KINDS and ok_val)
            else ("msg" if (ev_kind in _BESPOKE_MSG_KINDS and ok_val) else ("act" if (ev_kind in _BESPOKE_ACT_KINDS and ok_val) else "other"))
        )
        tgt_raw = row.get("prefix") or row.get("path") or row.get("channel")
        target = sanitize_surrogates(str(tgt_raw)) if isinstance(tgt_raw, str) and tgt_raw else None
        method = "GET" if ev_kind in _BESPOKE_READ_KINDS else "POST"
        out.append(_with_text(_neutral_event(idx, mapped, ev_kind, method, ok_val, _event_epoch(row, "bespoke"), role, target), row))
    return out


def _cooper_target(row: Mapping[str, Any]) -> str | None:
    data = as_map(row.get("data"))
    for key in ("id", "to"):
        value = data.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return sanitize_surrogates(f"{key}={value}")
    return None


def _normalize_cooperbench(events: list[dict[str, Any]], facing_map: Mapping[str, str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(events, start=1):
        kind = str(row.get("kind") or "").strip()
        if kind not in _COOPER_KINDS:
            continue
        raw_seat = row.get("seat")
        seat = facing_map.get(raw_seat, raw_seat) if isinstance(raw_seat, str) and raw_seat else None
        method = "POST" if kind in ("send", "denied", "bad_token") else "GET"
        role = "msg" if kind == "send" else ("read" if kind in ("recv", "peek") else "other")
        ok_val = kind not in ("denied", "bad_token")
        seq = strict_int(row.get("seq")) or idx
        out.append(_with_text(_neutral_event(seq, seat, kind, method, ok_val, _event_epoch(row, "cooperbench"), role, _cooper_target(row)), row))
    return out


def _dict_rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in as_list(value) if isinstance(row, dict)]


def _bundle_extra(bundle: TrialBundle) -> Mapping[str, Any]:
    return as_map(bundle.extra_meta)


def _load_raw_events(
    trial_dir: Path, ecosystem: str, bundle: TrialBundle, events: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], str]:
    extra = _bundle_extra(bundle)
    if ecosystem == "agent_system":
        rows = events if events is not None else _dict_rows(as_map(extra.get("agent_system")).get("events"))
        return rows, "agent_system" if events is not None or "agent_system" in extra else "none"
    if ecosystem == "cooperbench":
        rows = events if events is not None else _dict_rows(as_map(extra.get("cooperbench")).get("events"))
        source = "cooperbench_hub" if events is not None or "cooperbench" in extra else "none"
        return rows, source
    if ecosystem == "bespoke":
        path = find_bespoke_board_log(trial_dir) if events is None else None
        board = events
        if board is None:
            board, _, _ = read_jsonl_static(path, require_seq=False, root=trial_dir) if path is not None else ([], None, None)
        holdout = _dict_rows(_bundle_extra(bundle).get("holdout_messages"))
        rows = [*board, *holdout]
        if not holdout:
            return rows, "bespoke_board" if events is not None or path is not None else "none"
        return rows, "bespoke_board+holdout"
    path = find_olam_event_log(trial_dir) if events is None else None
    rows = events
    if rows is None:
        rows, _, _ = read_jsonl_static(path, require_seq=True, root=trial_dir) if path is not None else ([], None, None)
    return rows, "olam_world" if events is not None or path is not None else "none"


def load_event_source(
    trial_dir: Path, ecosystem: str, bundle: TrialBundle, events: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], str]:
    assert ecosystem in ("olam", "bespoke", "cooperbench", "agent_system")
    return _load_raw_events(trial_dir, ecosystem, bundle, events)


def normalize_event_stream(
    events: list[dict[str, Any]], ecosystem: str, facing_map: Mapping[str, str],
) -> list[dict[str, Any]]:
    assert ecosystem in ("olam", "bespoke", "cooperbench", "agent_system")
    if ecosystem == "agent_system":
        return [row for row in events if row.get("recognized") is True]
    if ecosystem == "bespoke":
        normalized = _normalize_bespoke(events, facing_map)
    elif ecosystem == "cooperbench":
        normalized = _normalize_cooperbench(events, facing_map)
    else:
        normalized = _normalize_olam(events, facing_map)
    assert len(normalized) <= len(events)
    return normalized


def extract_seat_events(events: list[dict[str, Any]], seat: str) -> list[dict[str, Any]]:
    assert seat
    return [row for row in events if row["seat"] == seat]

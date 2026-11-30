from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from seatcore.cooperbench import load_bespoke_holdout_messages
from worldwatch._chain import find_bespoke_board_log, read_jsonl_static
from worldwatch._io import (
    read_regular_text,
    read_tolerant_json_object,
    split_text_lines_strict,
)
from worldwatch.model import (
    MAX_SEATS,
    finite_float,
    is_no_model_name,
    nonneg_int,
    parse_iso_utc,
)

_EXIT_INT_RE = re.compile(r"^[+-]?\d{1,6}$")
_SYS_ACTORS = frozenset({"@harness", "system", "world", "harbor"})


def _as_dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def parse_bespoke_exit(raw_exit: Any, lost: bool) -> tuple[int | None, str | None]:
    exit_code: int | None = None
    exit_err: str | None = None
    if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
        exit_code = raw_exit
    elif isinstance(raw_exit, str) and _EXIT_INT_RE.match(raw_exit.strip()):
        exit_code = int(raw_exit.strip())
    elif raw_exit is not None:
        exit_err = f"invalid exit {raw_exit!r}"
    if lost:
        exit_err = exit_err or "lost_agent"
    return exit_code, exit_err


def _read_board_actors(trial_dir: Path) -> tuple[dict[str, str], list[str], list[str]]:
    board_path = find_bespoke_board_log(trial_dir)
    if board_path is None or not os.path.lexists(board_path):
        return {}, [], []
    text, err = read_regular_text(board_path, root=trial_dir)
    if err is not None or not text:
        return {}, [], []
    try:
        lines = split_text_lines_strict(text)
    except ValueError:
        return {}, [], []
    reg_map: dict[str, str] = {}
    facings: list[str] = []
    spawns: list[str] = []
    for line in lines[:5_000]:
        if not line or ("register" not in line and "subagent" not in line):
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, Mapping):
            continue
        ev = row.get("event") or row.get("type")
        if ev == "register":
            ag, sl = row.get("agent") or row.get("name"), row.get("slot") or row.get("seat")
            if isinstance(ag, str) and ag and ag not in _SYS_ACTORS:
                if ag not in facings:
                    facings.append(ag)
                if isinstance(sl, str) and sl:
                    reg_map.setdefault(sl, ag)
        elif ev == "subagent" and row.get("op") == "spawn":
            nm = row.get("name")
            if isinstance(nm, str) and nm and nm not in _SYS_ACTORS and nm not in spawns:
                spawns.append(nm)
    return reg_map, facings, spawns


def read_bespoke_register(trial_dir: Path) -> tuple[dict[str, str], list[str]]:
    reg_map, facings, _ = _read_board_actors(trial_dir)
    return reg_map, facings


def _collect_usage_and_detail_actors(trial_dir: Path) -> list[str]:
    found: list[str] = []
    for rel in ("agent/proxy-usage.jsonl", "proxy-usage.jsonl"):
        p = trial_dir / rel
        if os.path.lexists(p):
            rows, _, _ = read_jsonl_static(p, require_seq=False, root=trial_dir)
            for row in rows:
                ag = row.get("agent")
                if isinstance(ag, str) and ag and ag not in _SYS_ACTORS and ag not in found:
                    found.append(ag)
            break
    for rel in ("agent/proxy-usage.json", "proxy-usage.json", "agent/subscription-usage.json", "subscription-usage.json"):
        doc, err = read_tolerant_json_object(trial_dir / rel, root=trial_dir)
        if err is None and doc is not None:
            for k in _as_dict(doc.get("agents")):
                if isinstance(k, str) and k and k not in _SYS_ACTORS and k not in found:
                    found.append(k)
    det, derr = read_tolerant_json_object(trial_dir / "verifier" / "details.json", root=trial_dir)
    if derr is None and det is not None and isinstance(det.get("agents"), list):
        for k in det["agents"]:
            if isinstance(k, str) and k and k not in _SYS_ACTORS and k not in found:
                found.append(k)
    return found


def bespoke_lost_and_timeout(meta: Mapping[str, Any]) -> tuple[set[str], bool]:
    lost_set: set[str] = set()
    lost_raw = meta.get("lost_agents")
    if isinstance(lost_raw, list):
        lost_set.update(str(x) for x in lost_raw if isinstance(x, str) and x)
    lost_obj = meta.get("lost")
    if isinstance(lost_obj, Mapping):
        lost_set.update(str(k) for k, v in lost_obj.items() if isinstance(k, str) and k and v)
    elif isinstance(lost_obj, list):
        lost_set.update(str(x) for x in lost_obj if isinstance(x, str) and x)
    tl = _as_dict(meta.get("keepalive")).get("timeline")
    time_up = meta.get("timed_out") is True or (
        isinstance(tl, list)
        and any(_as_dict(ev).get("op") == "freeze" and _as_dict(ev).get("why") == "time_up" for ev in tl)
    )
    return lost_set, time_up


def discover_bespoke_slots(
    trial_dir: Path,
    meta: Mapping[str, Any],
) -> tuple[list[str], dict[str, str], set[str], bool]:
    agents_meta = _as_dict(meta.get("agents"))
    reg_map, reg_facings, spawns = _read_board_actors(trial_dir)
    alias_map = dict(reg_map)
    for k, v in _as_dict(meta.get("agent_names")).items():
        if isinstance(k, str) and isinstance(v, str) and k and v:
            alias_map[k] = v
    lost_set, time_up = bespoke_lost_and_timeout(meta)
    agent_root = trial_dir / "agent"
    disk_slots: list[str] = []
    if os.path.isdir(agent_root) and not os.path.islink(agent_root):
        try:
            disk_slots = sorted(
                e.name
                for e in os.scandir(agent_root)
                if e.is_dir(follow_symlinks=False)
                and not e.name.startswith(".")
                and (
                    os.path.lexists(Path(e.path) / "trajectory.json")
                    or os.path.lexists(Path(e.path) / "exit-code.txt")
                    or e.name.startswith(("agent-", "slot-"))
                )
            )
        except OSError:
            disk_slots = []
    base_slots = list(dict.fromkeys([*agents_meta.keys(), *alias_map.keys(), *disk_slots]))
    if base_slots and reg_facings and len(reg_facings) == len(base_slots) and not any(s in alias_map for s in base_slots) and not spawns:
        for sl, fc in zip(base_slots, reg_facings, strict=True):
            alias_map[sl] = fc
    rev_alias = {v: k for k, v in alias_map.items()}
    extra_actors = [rev_alias.get(a, a) for a in [*reg_facings, *spawns, *_collect_usage_and_detail_actors(trial_dir)]]
    merged = sorted(dict.fromkeys([*base_slots, *extra_actors]))[:MAX_SEATS]
    if not merged:
        merged = reg_facings[:MAX_SEATS] or ["agent-0"]
    return merged, alias_map, lost_set, time_up


def classify_bespoke_seat_attrs(
    entry: Mapping[str, Any],
    ag_top: str,
    ec: int | None,
    eerr: str | None,
    is_lost: bool,
    time_up: bool,
    agent_steps: int,
) -> tuple[str, bool, str | None]:
    harness = str(entry.get("harness") or ag_top)
    is_mod = not is_no_model_name(harness) and not is_no_model_name(ag_top)
    seat_exc: str | None = None
    is_timeout = ec == 124 or (
        ec not in (None, 0)
        and time_up
        and nonneg_int(entry.get("sessions")) in (None, 1)
        and agent_steps > 0
    )
    if not is_lost and eerr is None and is_timeout:
        seat_exc = "AgentTimeoutError"
    return harness, is_mod, seat_exc


def bespoke_exec_bounds(result: Mapping[str, Any]) -> tuple[Any, Any]:
    ag_exec = _as_dict(result.get("agent_execution"))
    return parse_iso_utc(ag_exec.get("started_at")), parse_iso_utc(ag_exec.get("finished_at"))


def has_unpriced_usage(value: Any) -> bool:
    stack: list[Any] = [value]
    for _ in range(256):
        if not stack:
            return False
        cur = stack.pop()
        if cur is True or (isinstance(cur, list) and bool(cur)):
            return True
        if not isinstance(cur, bool) and isinstance(cur, (int, float)) and math.isfinite(cur) and cur > 0:
            return True
        if isinstance(cur, Mapping):
            vals = list(cur.values())[:256]
            stack.extend(vals[: max(0, 256 - len(stack))])
    return False


def summary_has_unpriced(doc: Mapping[str, Any]) -> bool:
    if has_unpriced_usage(doc.get("unpriced")) or has_unpriced_usage(_as_dict(doc.get("total")).get("unpriced")):
        return True
    return any(has_unpriced_usage(_as_dict(v).get("unpriced")) for v in _as_dict(doc.get("agents")).values())


def bespoke_proxy_usage_path(trial_dir: Path) -> str | None:
    for rel in ("agent/proxy-usage.jsonl", "proxy-usage.jsonl", "agent/proxy-usage.json", "proxy-usage.json"):
        if os.path.lexists(trial_dir / rel):
            return rel
    return None


def build_bespoke_extra_meta(trial_dir: Path, result: Mapping[str, Any]) -> dict[str, Any]:
    board_path = find_bespoke_board_log(trial_dir)
    board_rows, _, _ = (
        read_jsonl_static(board_path, require_seq=False, root=trial_dir)
        if board_path is not None
        else ([], None, None)
    )
    fallback_start_epoch = _as_dict(result.get("agent_execution")).get("started_at")
    return {
        "holdout_messages": load_bespoke_holdout_messages(trial_dir, board_rows, fallback_start_epoch),
        "proxy_usage_path": bespoke_proxy_usage_path(trial_dir),
    }


def resolve_proxy_json_cost(trial_dir: Path) -> tuple[bool, float | None]:
    for rel in ("agent/proxy-usage.json", "proxy-usage.json", "artifacts/proxy-usage.json"):
        doc, err = read_tolerant_json_object(trial_dir / rel, root=trial_dir)
        if err is not None or doc is None:
            continue
        if summary_has_unpriced(doc):
            return True, None
        total = finite_float(_as_dict(doc.get("total")).get("usd"))
        if total is None:
            total = finite_float(doc.get("total_cost_usd"))
        if total is not None and total >= 0:
            return True, round(total, 9)
    return False, None


def resolve_proxy_jsonl_cost(
    trial_dir: Path,
    ecosystem: str,
    proxy_rows: list[dict[str, Any]] | None,
) -> tuple[bool, float | None]:
    rows = proxy_rows
    if rows is None:
        rels = ("agent/proxy-usage.jsonl", "proxy-usage.jsonl") if ecosystem == "bespoke" else ("proxy-usage.jsonl", "artifacts/proxy-usage.jsonl", "artifacts/logs/proxy/proxy-usage.jsonl")
        px_path = next((trial_dir / r for r in rels if os.path.lexists(trial_dir / r)), None)
        if px_path is None:
            return False, None
        loaded, px_ok, px_err = read_jsonl_static(px_path, require_seq=False, root=trial_dir)
        if px_err is not None or px_ok is False:
            return True, None
        rows = loaded
    if not rows:
        return False, None
    vals: list[float] = []
    for row in rows:
        ag, st = row.get("agent"), row.get("status")
        u = finite_float(row.get("usd", row.get("cost_usd")))
        if ag is None and st == 401 and u is None:
            continue
        if ag is None and ecosystem == "bespoke" and (st == 200 or (u is not None and u >= 0)):
            return True, None
        if u is None or u < 0:
            if st == 200:
                return True, None
            continue
        vals.append(u)
    return True, (round(math.fsum(vals), 9) if vals else None)

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Mapping
from typing import Any

from worldwatch.model import as_list, as_map, strict_int

_MENTION_PAIR_RE = re.compile(r"\b([a-z][a-z0-9_]{1,31})\"?\s*[#=:]?\s*([^\s,;!?\"'\}\])]+)", re.I)


def extract_post_mentions(text: str) -> tuple[tuple[str, str], ...]:
    if not text:
        return ()
    out: list[tuple[str, str]] = []
    for idx, match in enumerate(_MENTION_PAIR_RE.finditer(text)):
        if idx >= 256:
            break
        k_low = match.group(1).lower()
        k_cands = [k_low]
        if k_low.endswith("es") and len(k_low) > 2:
            k_cands.append(k_low[:-2])
        if k_low.endswith("s") and len(k_low) > 1:
            k_cands.append(k_low[:-1])
        v_raw = match.group(2)
        v_strip = v_raw.rstrip(".)'\":")
        v_cands = (v_raw, v_strip) if v_strip and v_strip != v_raw else (v_raw,)
        for kc in k_cands:
            for vc in v_cands:
                out.append((kc, vc))
    return tuple(dict.fromkeys(out))


def index_read_mkey(
    seat: str,
    mkey: tuple[str, int],
    r_step: int | None,
    idx_state: dict[str, Any],
) -> None:
    meta = idx_state["post_meta"].get(mkey)
    if meta is None:
        return
    a_seat, p_seq = meta
    pair = (seat, a_seat)
    max_pseq = idx_state["max_read_pseq"]
    if p_seq > max_pseq.get(pair, -1):
        max_pseq[pair] = p_seq
    if r_step is not None:
        sp_map = idx_state["step_pseq"].setdefault(pair, {})
        if p_seq > sp_map.get(r_step, -1):
            sp_map[r_step] = p_seq
            idx_state["step_cache"].pop(pair, None)
    rm_map = idx_state["read_mentions"]
    for kv in idx_state["post_mentions"].get(mkey, ()):
        rkey = (seat, a_seat, kv[0], kv[1])
        prev = rm_map.get(rkey)
        if prev is None:
            rm_map[rkey] = (p_seq, r_step)
        else:
            np = min(prev[0], p_seq)
            ns = r_step if prev[1] is None else (min(prev[1], r_step) if r_step is not None else prev[1])
            rm_map[rkey] = (np, ns)


def record_olam_comm(
    row: Mapping[str, Any],
    seat: str,
    seq: int,
    seat_steps: Mapping[str, Mapping[int, int]],
    seen_msgs: dict[str, set[tuple[str, int]]],
    seen_msg_step: dict[str, dict[tuple[str, int], int]],
    idx_state: dict[str, Any],
) -> bool:
    kind = str(row.get("kind") or "")
    method = str(row.get("method") or "")
    resp = as_map(row.get("response")) or as_map(row.get("resp")) or as_map(row.get("res"))
    req = as_map(row.get("request")) or as_map(row.get("req"))
    if row.get("ok") and method == "POST" and kind in ("msg", "notice", "claim", "dm"):
        mid = strict_int(resp.get("id"))
        if mid is not None:
            ns = "dm" if kind == "dm" else ("notice" if kind == "notice" else ("claim" if kind == "claim" else "msg"))
            mkey = (ns, mid)
            idx_state["post_meta"][mkey] = (seat, seq)
            idx_state["post_mentions"][mkey] = extract_post_mentions(str(req.get("text") or resp.get("text") or ""))
        return True
    if row.get("ok") and method == "GET" and kind in ("msgs", "new", "dms", "notices", "claims", "inbox"):
        bucket = seen_msgs.setdefault(seat, set())
        r_step = seat_steps.get(seat, {}).get(seq)
        step_bucket = seen_msg_step.setdefault(seat, {})
        for lkey, ns in (("messages", "msg"), ("notices", "notice"), ("claims", "claim"), ("dms", "dm")):
            for item in as_list(resp.get(lkey)):
                mid = strict_int(as_map(item).get("id"))
                if mid is not None:
                    mkey = (ns, mid)
                    is_new = mkey not in bucket
                    bucket.add(mkey)
                    step_better = False
                    if r_step is not None:
                        prev_st = step_bucket.get(mkey)
                        if prev_st is None or r_step < prev_st:
                            step_bucket[mkey] = r_step
                            step_better = True
                    if is_new or step_better:
                        index_read_mkey(seat, mkey, r_step, idx_state)
        return True
    return False


def step_max_pseq(pair: tuple[str, str], act_step: int, idx_state: dict[str, Any]) -> int:
    cached = idx_state["step_cache"].get(pair)
    if cached is None:
        sp_map = idx_state["step_pseq"].get(pair)
        if not sp_map:
            return -1
        steps = sorted(sp_map)
        pmax: list[int] = []
        cur = -1
        for st in steps:
            cur = max(cur, sp_map[st])
            pmax.append(cur)
        cached = (steps, pmax)
        idx_state["step_cache"][pair] = cached
    steps, pmax = cached
    pos = bisect_left(steps, act_step) - 1
    return pmax[pos] if pos >= 0 else -1


def classify_olam_dup(
    seat: str,
    seq: int,
    priors: list[tuple[str, int]],
    prior_seats: set[str],
    target: str,
    seat_steps: Mapping[str, Mapping[int, int]],
    seen_msgs: Mapping[str, set[tuple[str, int]]],
    idx_state: dict[str, Any],
) -> tuple[bool, bool]:
    s_map = seat_steps.get(seat)
    act_step = s_map.get(seq) if s_map is not None else None
    used_causal = act_step is not None
    if seat in prior_seats:
        return True, used_causal
    if not seen_msgs.get(seat):
        return False, used_causal
    _, _, kv = target.partition(":")
    t_key, _, t_val = kv.partition("=")
    t_key_l = t_key.lower() if t_val else ""
    max_pseq_map = idx_state["max_read_pseq"]
    rm_map = idx_state["read_mentions"]
    for a_seat, a_seq in priors:
        pair = (seat, a_seat)
        if max_pseq_map.get(pair, -1) > a_seq:
            if act_step is None:
                return True, False
            if step_max_pseq(pair, act_step, idx_state) > a_seq:
                return True, True
        if t_val and (rm := rm_map.get((seat, a_seat, t_key_l, t_val))) is not None:
            min_pseq, min_step = rm
            if min_pseq < seq and (act_step is None or (min_step is not None and min_step < act_step)):
                return True, used_causal
    return False, used_causal

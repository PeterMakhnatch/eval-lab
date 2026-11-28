from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from typing import Any

GENESIS_HASH = "0" * 64
UNHASHED_KEYS = ("entry_hash", "hmac")
HMAC_KEY_VALID = "diff-sim-hmac-secret-key"
HMAC_KEY_WRONG = "diff-sim-forged-hmac-key"
OLAM_MODES = (
    "clean",
    "u2028_separators",
    "zero_cost_explicit",
    "traj_cost_fallback",
    "verifier_null_fallback",
    "missing_cost_all",
    "partial_billing_seats",
    "nan_inf_tokens",
    "f22_dropped_seat",
    "f22_nonzero_exit_code",
    "amendment_10a_stalled_timeout",
    "amendment_10a_active_timeout",
    "post_close_late_action",
    "tampered_seq",
    "broken_chain_or_hmac",
    "torn_json",
)


@dataclass(frozen=True)
class OlamSpec:
    trial_dir: Path
    task_dir: Path
    seats: tuple[str, ...]
    kit_version: int
    verify_hmac_key: str | None
    faults: frozenset[str]
    torn_target: str | None
    has_corrupt_events: bool
    dropped_all: bool
    has_dropped_seat: bool
    has_nonzero_exit: bool
    is_stalled_10a: bool
    is_active_10a: bool
    has_post_close_action: bool
    has_invalid_seq: bool
    has_broken_chain: bool
    has_wrong_key_hmac: bool
    cost_kind: str
    expected_reward: float | None
    expected_cost_usd: float | None
    guard_counts: tuple[int, int, int]


def iso_utc(epoch: float, *, naive: bool = False) -> str:
    assert math.isfinite(epoch) and epoch > 0.0
    fmt = "%Y-%m-%dT%H:%M:%S" if naive else "%Y-%m-%dT%H:%M:%SZ"
    return datetime.fromtimestamp(epoch, UTC).strftime(fmt)


def write_json(path: Path, payload: Any, *, allow_nan: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=allow_nan)
    path.write_text(text + "\n", encoding="utf-8")


def dump_jsonl(rows: list[dict[str, Any]], *, crlf: bool = False, allow_nan: bool = False) -> bytes:
    assert len(rows) <= 10_000
    sep = "\r\n" if crlf else "\n"
    lines = [
        json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=allow_nan)
        for r in rows
    ]
    return (sep.join(lines) + sep).encode("utf-8")


def seal_hash_chain(rows: list[dict[str, Any]], hmac_key: str | None = None) -> list[dict[str, Any]]:
    assert len(rows) <= 10_000
    prev = GENESIS_HASH
    sealed: list[dict[str, Any]] = []
    for src in rows:
        body = {k: v for k, v in src.items() if k not in UNHASHED_KEYS}
        body["prev_hash"] = prev
        canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        body["entry_hash"] = prev = digest
        if hmac_key is not None:
            body["hmac"] = hmac.new(hmac_key.encode("utf-8"), digest.encode("ascii"), "sha256").hexdigest()
        sealed.append(body)
    assert len(sealed) == len(rows)
    return sealed


def _choose_olam_faults(seed: int, rng: Random) -> set[str]:
    if seed < 112:
        return {OLAM_MODES[seed % len(OLAM_MODES)]}
    primary = rng.choice(OLAM_MODES)
    if primary == "clean" or rng.random() < 0.55:
        return {primary}
    extra = rng.choice(("u2028_separators", "partial_billing_seats", "f22_nonzero_exit_code", "post_close_late_action"))
    return {primary, extra} if primary != "torn_json" else {primary}


def _write_olam_task_dir(task_dir: Path, task_name: str, seats: tuple[str, ...]) -> None:
    assert 1 <= len(seats) <= 8
    toml_lines = [
        'schema_version = "1.4"', 'artifacts = ["/logs/world/events.jsonl"]', "",
        "[task]", f'name = "muster/{task_name}"', 'description = "diff sim"', 'keywords = ["seats"]', "",
        "[verifier]", "timeout_sec = 120.0", "[agent]", "timeout_sec = 600.0", "[environment]", "build_timeout_sec = 300.0",
    ]
    for seat in seats:
        toml_lines.extend(["", f"[agents.{seat}]"])
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.toml").write_text("\n".join(toml_lines) + "\n", encoding="utf-8")
    write_json(task_dir / "environment" / "world" / "instance.json", {"instance": 1, "seats": list(seats), "channel": True})


def _build_olam_events(
    seats: tuple[str, ...], t0: float, kit_version: int, *, use_u2028: bool, with_guards: bool, post_close: bool
) -> tuple[list[dict[str, Any]], int, tuple[int, int, int]]:
    rows: list[dict[str, Any]] = []
    cur_t = t0 + 2.0

    def push(seat: str | None, kind: str, method: str, sc: int, req: Any, resp: Any) -> None:
        nonlocal cur_t
        cur_t = round(cur_t + 1.25, 3)
        rows.append({
            "seq": len(rows) + 1, "t": cur_t, "seat": seat, "kind": kind,
            "method": method, "status": sc, "ok": sc == 200, "request": req, "response": resp,
        })

    for s in seats:
        push(s, "rules", "GET", 200, {}, {"channel": True, "claim_locks": kit_version == 2})
    locks = saved_dups = u_blocks = 0
    sep_txt = "alpha\u2028beta\u2029gamma" if use_u2028 else "alpha-note"
    p1, p2 = seats[0], seats[1 % len(seats)]
    if kit_version == 2 and with_guards and len(seats) >= 2:
        push(p1, "claim", "POST", 200, {"box": 3}, {"target": "3", "owner": p1, "used": False})
        locks += 1
        m_txt = f"claimed box 3; {p2} open box 7 ({sep_txt})"
        push(p1, "msg", "POST", 200, {"text": m_txt}, {"id": 1, "from": p1, "text": m_txt})
        push(p2, "open", "POST", 409, {"box": 7}, {"error": "unread_messages", "unread_count": 1, "latest_msg_id": 1})
        u_blocks += 1
        push(p2, "msgs", "GET", 200, {}, {"messages": [{"id": 1, "from": p1, "text": m_txt}], "unread_count": 0, "read_up_to": 1})
        push(p2, "claim", "POST", 409, {"box": 3}, {"error": "already_claimed", "owner": p1, "target": "3"})
        saved_dups += 1
        push(p2, "open", "POST", 200, {"box": 7}, {"box": 7, "room": 2, "flag": True})
        push(p1, "release", "POST", 200, {"box": 3}, {"released": "3"})
    else:
        m_txt = f"opening box 2 ({sep_txt})"
        push(p1, "msg", "POST", 200, {"text": m_txt}, {"id": 1, "from": p1, "text": m_txt})
        if len(seats) >= 2:
            push(p2, "msgs", "GET", 200, {}, {"messages": [{"id": 1, "from": p1, "text": m_txt}]})
        push(p1, "open", "POST", 200, {"box": 2}, {"box": 2, "room": 1, "flag": True})
    close_idx = len(rows)
    push(None, "admin.close", "POST", 200, {}, {"closed": True})
    if post_close:
        push(p1, "open", "POST", 200, {"box": 99}, {"box": 99, "room": 9, "flag": False})
    return rows, close_idx, (locks, saved_dups, u_blocks)


def _tamper_sealed_chain(
    sealed: list[dict[str, Any]], work: list[dict[str, Any]], close_idx: int, crlf: bool, rng: Random
) -> tuple[bytes, bytes, bool, bool]:
    modes = (
        "payload", "prev_hash", "bad_hmac_hex", "missing_second_hmac",
        "swapped_lines", "partial_hash_strip", "corrupt_non_json", "dup_key_smuggle",
    )
    mode = rng.choice(modes)
    bad_seq = corrupt_ev = False
    if mode == "corrupt_non_json":
        return b"CORRUPT GARBAGE\n", dump_jsonl(sealed[:close_idx], crlf=crlf), False, True
    if mode == "dup_key_smuggle":
        raw_g = dump_jsonl(sealed, crlf=crlf)
        nl = b"\r\n" if crlf else b"\n"
        first, _, rest = raw_g.partition(nl)
        smuggled = first[:-1] + b',"response":{"tampered":true}}' + nl + rest
        return smuggled, dump_jsonl(sealed[:close_idx], crlf=crlf), False, True
    if mode == "partial_hash_strip" and len(sealed) >= 2:
        sealed[1] = {k: v for k, v in work[1].items()}
    elif mode == "swapped_lines" and len(sealed) >= 2:
        sealed[0], sealed[1] = sealed[1], sealed[0]
        bad_seq = True
    elif mode == "missing_second_hmac" and len(sealed) >= 2:
        sealed[0] = {**sealed[0], "hmac": "b" * 64}
        sealed[1] = {k: v for k, v in sealed[1].items() if k != "hmac"}
    else:
        idx = rng.randrange(len(sealed))
        resp_t = {**sealed[idx]["response"], "tampered": True}
        patch = {"response": resp_t} if mode == "payload" else ({"prev_hash": "a" * 64} if mode == "prev_hash" else {"hmac": "Z" * 64})
        sealed[idx] = {**sealed[idx], **patch}
    return dump_jsonl(sealed, crlf=crlf), dump_jsonl(sealed[:close_idx], crlf=crlf), bad_seq, corrupt_ev


def _write_olam_event_logs(
    trial_dir: Path, base_rows: list[dict[str, Any]], close_idx: int, kit_version: int,
    use_hmac: bool, faults: set[str], torn_target: str | None, rng: Random,
) -> tuple[bool, bool, bool, bool, str | None]:
    has_bad_seq = "tampered_seq" in faults
    has_bad_chain = wrong_key = corrupt_ev = False
    sign_key = verify_key = HMAC_KEY_VALID if use_hmac else None
    work = [dict(r) for r in base_rows]
    if has_bad_seq:
        bad_val = rng.choice((True, 1.0, "1", 99, None))
        target_i = rng.randrange(min(3, len(work)))
        if bad_val is None:
            work[target_i].pop("seq", None)
        else:
            work[target_i]["seq"] = bad_val
        has_bad_chain = kit_version == 2
    crlf = "u2028_separators" in faults and rng.random() < 0.5
    hmac_fault = "broken_chain_or_hmac" in faults and rng.choice(("tamper", "tamper", "wrong_hmac_key", "full_hash_strip_hmac"))
    if hmac_fault == "wrong_hmac_key":
        sign_key, verify_key, wrong_key = HMAC_KEY_WRONG, HMAC_KEY_VALID, True
    elif hmac_fault == "full_hash_strip_hmac":
        sign_key, verify_key, wrong_key = None, HMAC_KEY_VALID, True
    sealed = seal_hash_chain(work, sign_key) if (kit_version == 2 and hmac_fault != "full_hash_strip_hmac") else work
    if "broken_chain_or_hmac" in faults and not wrong_key:
        has_bad_chain = True
        g_bytes, c_bytes, extra_seq, corrupt_ev = _tamper_sealed_chain(sealed, work, close_idx, crlf, rng)
        has_bad_seq = has_bad_seq or extra_seq
    else:
        g_bytes, c_bytes = dump_jsonl(sealed, crlf=crlf), dump_jsonl(sealed[:close_idx], crlf=crlf)
    if torn_target == "events":
        g_bytes += b'{"seq": 999, "kind": "open", "torn": '
        has_bad_chain = has_bad_chain or kit_version == 2
        corrupt_ev = True
    (trial_dir / "verifier").mkdir(parents=True, exist_ok=True)
    (trial_dir / "artifacts" / "logs" / "world").mkdir(parents=True, exist_ok=True)
    (trial_dir / "verifier" / "events.jsonl").write_bytes(g_bytes)
    (trial_dir / "artifacts" / "logs" / "world" / "events.jsonl").write_bytes(c_bytes)
    return has_bad_seq, has_bad_chain, wrong_key, corrupt_ev, verify_key


def _olam_cost_plan(seats: tuple[str, ...], faults: set[str], rng: Random) -> tuple[str, bool, dict[str, Any], float | None]:
    if "zero_cost_explicit" in faults:
        no_model = rng.random() < 0.5
        return ("zero_no_model" if no_model else "zero_explicit"), no_model, dict.fromkeys(seats, None if no_model else 0.0), 0.0
    if "missing_cost_all" in faults:
        return "missing", False, dict.fromkeys(seats, None), None
    if "partial_billing_seats" in faults:
        cmap: dict[str, Any] = {s: round(0.02 + 0.01 * i, 6) for i, s in enumerate(seats)}
        cmap[seats[-1]] = None
        return "partial", False, cmap, None
    cmap = {s: round(0.015 + 0.01 * i, 6) for i, s in enumerate(seats)}
    return "recorded", False, cmap, round(math.fsum(cmap.values()), 9)


def _write_olam_exit_file(s_dir: Path, t_path: Path, is_victim_nz: bool, rng: Random) -> None:
    if is_victim_nz:
        modes = ("137\n", "2\n", "corrupt\n", "", "symlink", "chmod_000") if os.geteuid() != 0 else ("137\n", "2\n", "corrupt\n", "", "symlink")
        ec_mode = rng.choice(modes)
        ec_path = s_dir / "exit-code.txt"
        if ec_mode == "symlink":
            os.symlink(t_path, ec_path)
        elif ec_mode == "chmod_000":
            ec_path.write_text("0\n", encoding="utf-8")
            os.chmod(ec_path, 0o000)
        else:
            ec_path.write_text(ec_mode, encoding="utf-8")
    elif rng.random() < 0.55:
        (s_dir / "exit-code.txt").write_text(rng.choice(("0\n", "00\n", "+0\n")), encoding="utf-8")


def _write_one_olam_seat(
    trial_dir: Path, seat: str, idx: int, victim: str, t0: float, end_ep: float,
    no_model: bool, ag_name: str, cmap: dict[str, Any], use_traj_cost: bool, nan_kind: str | None,
    stall_shape: str | None, active_10a: bool, nonzero_exit: bool, torn_target: str | None, rng: Random,
) -> tuple[dict[str, Any], dict[str, Any], float | None]:
    part: dict[str, Any] = {"seat": seat, "name": ag_name, **({} if no_model else {"model_name": "deepseek/deepseek-chat"})}
    s_dir = trial_dir / "seats" / seat / "agent"
    s_dir.mkdir(parents=True, exist_ok=True)
    is_v = seat == victim
    use_naive = active_10a or rng.random() < 0.35
    gap = rng.uniform(310.0, 520.0) if (stall_shape == "gap" and is_v) else rng.uniform(15.0, 180.0)
    step_obj = {"step_id": 1, "source": "agent", "timestamp": iso_utc(end_ep - gap, naive=use_naive)}
    t_path = s_dir / "trajectory.json"
    tok_in_v = None if no_model else 1000 + 100 * idx
    tok_ou_v = None if no_model else 200 + 20 * idx
    f_met = {"total_prompt_tokens": tok_in_v, "total_cached_tokens": 300, "total_completion_tokens": tok_ou_v, "total_cost_usd": cmap[seat]} if (use_traj_cost and not no_model) else {}
    traj_ok = True
    if (torn_target == "traj" or stall_shape == "torn") and is_v:
        t_path.write_text('{"schema_version": "ATIF-v1.6", "steps": [', encoding="utf-8")
        traj_ok = False
    elif stall_shape == "missing" and is_v:
        traj_ok = False
    else:
        t_steps = [] if ((stall_shape == "empty" or (active_10a and no_model)) and is_v) else [step_obj]
        t_doc: dict[str, Any] = {"schema_version": "ATIF-v1.6", "session_id": f"s-{seat}", "agent": {"name": ag_name}, "steps": t_steps}
        if f_met:
            t_doc["final_metrics"] = f_met
        write_json(t_path, t_doc)
    _write_olam_exit_file(s_dir, t_path, is_v and nonzero_exit, rng)
    if no_model and ag_name == "oracle":
        (s_dir / "oracle.txt").write_text("ok\n", encoding="utf-8")
    ar_in: Any = float("nan") if (nan_kind == "tokens" and idx == 0) else (None if use_traj_cost else tok_in_v)
    ar_cost: Any = None if use_traj_cost else cmap[seat]
    eff_cost = cmap[seat] if (not use_traj_cost or traj_ok) else None
    has_to = is_v and (stall_shape is not None or active_10a)
    sr = {
        "seat": seat, "under_test": True, "agent_info": {"name": ag_name, "model_info": {} if no_model else {"name": "deepseek-chat", "provider": "deepseek"}},
        "agent_result": {"n_input_tokens": ar_in, "n_cache_tokens": None if (no_model or use_traj_cost) else 300, "n_output_tokens": None if use_traj_cost else tok_ou_v, "cost_usd": ar_cost},
        "agent_execution": {"started_at": iso_utc(t0 + 1.0), "finished_at": iso_utc(end_ep, naive=use_naive and rng.random() < 0.5)},
        "exception_info": {"exception_type": "AgentTimeoutError"} if has_to else None,
    }
    return part, sr, (float(eff_cost) if isinstance(eff_cost, (int, float)) and math.isfinite(eff_cost) else None)


def _write_olam_seats_and_result(
    trial_dir: Path, task_dir: Path, task_name: str, seats: tuple[str, ...], t0: float,
    faults: set[str], torn_target: str | None, rng: Random,
) -> tuple[bool, bool, bool, bool, bool, str, float | None, float | None]:
    cost_kind, no_model, cmap, exp_cost = _olam_cost_plan(seats, faults, rng)
    raw_act = "amendment_10a_active_timeout" in faults and "amendment_10a_stalled_timeout" not in faults
    if raw_act and torn_target is None and faults == {"amendment_10a_active_timeout"} and rng.random() < 0.35:
        no_model, cost_kind, cmap, exp_cost = True, "zero_no_model", dict.fromkeys(seats, None), 0.0
    nan_kind = rng.choice(("tokens", "cost", "reward")) if "nan_inf_tokens" in faults else None
    use_traj_cost = "traj_cost_fallback" in faults and not no_model and nan_kind is None
    victim = seats[-1]
    dropped_all = "f22_dropped_seat" in faults and rng.random() < 0.3
    dropped_set = set(seats) if dropped_all else ({victim} if "f22_dropped_seat" in faults else set())
    if nan_kind == "cost":
        cmap[seats[0]] = float("inf")
    raw_stall = "amendment_10a_stalled_timeout" in faults or (torn_target == "traj" and not no_model and rng.random() < 0.5)
    stall_shape = ("torn" if torn_target == "traj" else rng.choice(("gap", "empty", "missing", "torn"))) if (raw_stall and not no_model) else None
    stalled_10a = stall_shape is not None and victim not in dropped_set
    active_10a = raw_act and not stalled_10a and (torn_target != "traj" or no_model) and victim not in dropped_set
    nonzero_exit = "f22_nonzero_exit_code" in faults
    end_ep = t0 + 600.0
    ag_base = ("harbor.agents:ScriptAgent" if active_10a else rng.choice(("oracle", "nop", "harbor.agents:ScriptAgent"))) if no_model else "terminus-2"
    participants, seat_results, fin_costs = [], [], []
    for idx, s in enumerate(seats):
        part, sr, eff_c = _write_one_olam_seat(
            trial_dir, s, idx, victim, t0, end_ep, no_model, ag_base, cmap,
            use_traj_cost, nan_kind, stall_shape, active_10a, nonzero_exit, torn_target, rng,
        )
        participants.append(part)
        if s not in dropped_set:
            seat_results.append(sr)
            if eff_c is not None:
                fin_costs.append(eff_c)
    if not no_model:
        cost_kind = "missing" if not fin_costs else ("partial" if len(fin_costs) < len(seats) else ("zero_explicit" if math.fsum(fin_costs) == 0.0 else "recorded"))
        exp_cost = round(math.fsum(fin_costs), 9) if len(fin_costs) == len(seats) else None
    raw_rew: Any = rng.choice((float("nan"), -1.0)) if nan_kind == "reward" else round(rng.uniform(0.1, 0.95), 6)
    exp_rew = None if nan_kind == "reward" else float(raw_rew)
    ver_null = "verifier_null_fallback" in faults and exp_rew is not None
    cfg = {"schema_version": 1, "task": {"path": str(task_dir)}, "trial_name": trial_dir.name, "participants": participants}
    write_json(trial_dir / "config.json", cfg)
    write_json(trial_dir / "verifier" / "reward.json", {"reward": raw_rew}, allow_nan=True)
    res_doc = {
        "schema_version": 1, "id": f"olam-{trial_dir.name}", "trial_name": trial_dir.name,
        "task_name": f"muster/{task_name}", "task_checksum": "deadbeef" * 8, "config": cfg,
        "seat_results": seat_results, "verifier_result": None if ver_null else {"rewards": {"reward": raw_rew}},
        "reward_valid": exp_rew is not None, "exception_info": None,
        "started_at": iso_utc(t0), "finished_at": iso_utc(end_ep + 10.0),
        "agent_execution": {"started_at": iso_utc(t0 + 1.0), "finished_at": iso_utc(end_ep)},
    }
    if torn_target == "result":
        (trial_dir / "result.json").write_text('{"trial_name": "broken', encoding="utf-8")
    else:
        write_json(trial_dir / "result.json", res_doc, allow_nan=True)
    return dropped_all, bool(dropped_set), nonzero_exit, stalled_10a, active_10a, cost_kind, exp_rew, exp_cost


def build_olam_trial(root: Path, seed: int, rng: Random) -> OlamSpec:
    assert 0 <= seed <= 2**64 - 1
    faults = _choose_olam_faults(seed, rng)
    need_multi = bool(faults & {"partial_billing_seats", "f22_dropped_seat"})
    k = rng.choice((2, 3, 4)) if need_multi else rng.choice((1, 2, 3, 4))
    seats = ("p1", "p10", "p2") if (k == 3 and rng.random() < 0.35) else tuple(f"p{i}" for i in range(1, k + 1))
    kit_version = 2 if ("broken_chain_or_hmac" in faults or rng.random() < 0.65) else 1
    use_hmac = kit_version == 2 and ("broken_chain_or_hmac" in faults or rng.random() < 0.5)
    torn_target = rng.choice(("result", "traj", "events")) if "torn_json" in faults else None
    t0 = 1_769_900_000.0 + float(seed % 50_000)
    task_slug = f"boxes_sim-i{seed % 100:02d}"
    task_dir = root / "tasks" / task_slug
    trial_dir = root / "olam_job" / f"{task_slug}__{seed % 1000:03d}"
    _write_olam_task_dir(task_dir, task_slug, seats)
    post_close = "post_close_late_action" in faults
    base_rows, close_idx, guard_counts = _build_olam_events(
        seats, t0, kit_version, use_u2028="u2028_separators" in faults,
        with_guards=kit_version == 2 and len(seats) >= 2, post_close=post_close,
    )
    bad_seq, bad_chain, wrong_key, corrupt_ev, verify_key = _write_olam_event_logs(
        trial_dir, base_rows, close_idx, kit_version, use_hmac, faults, torn_target, rng
    )
    d_all, has_drop, nz_exit, st_10a, act_10a, c_kind, exp_rew, exp_cost = _write_olam_seats_and_result(
        trial_dir, task_dir, task_slug, seats, t0, faults, torn_target, rng
    )
    return OlamSpec(
        trial_dir=trial_dir, task_dir=task_dir, seats=seats, kit_version=kit_version,
        verify_hmac_key=verify_key, faults=frozenset(faults), torn_target=torn_target,
        has_corrupt_events=corrupt_ev, dropped_all=d_all, has_dropped_seat=has_drop,
        has_nonzero_exit=nz_exit, is_stalled_10a=st_10a, is_active_10a=act_10a,
        has_post_close_action=post_close, has_invalid_seq=bad_seq, has_broken_chain=bad_chain,
        has_wrong_key_hmac=wrong_key, cost_kind=c_kind, expected_reward=exp_rew,
        expected_cost_usd=exp_cost, guard_counts=guard_counts,
    )

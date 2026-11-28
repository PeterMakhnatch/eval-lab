from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from tools._diff_sim_gen_olam import dump_jsonl, iso_utc, seal_hash_chain, write_json

FACING_NAMES = (
    "amber-cedar-hawk",
    "brisk-pine-otter",
    "calm-river-lynx",
    "dawn-stone-finch",
)
NAMED_DIRS = ("coder", "reviewer", "tester", "verifier")
BESPOKE_MODES = (
    "clean",
    "u2028_separators",
    "non_numeric_roster",
    "slot0_plus_registers",
    "verifier_null_and_sub_enforced",
    "zero_cost_explicit",
    "missing_cost",
    "partial_billing",
    "unattributed_proxy_row",
    "nan_inf_tokens",
    "f22_nonzero_exit_or_lost",
    "post_close_late_action",
    "torn_json",
    "chained_proxy_tamper",
)


@dataclass(frozen=True)
class BespokeSpec:
    trial_dir: Path
    slots: tuple[str, ...]
    faults: frozenset[str]
    torn_target: str | None
    cost_backend: str
    cost_kind: str
    expected_reward: float | None
    expected_cost_usd: float | None
    expected_marks: dict[str, float]
    has_seat_error: bool
    has_post_close_action: bool
    proxy_chain_state: str | None
    guard_counts: tuple[int, int, int]


def _choose_bespoke_faults(seed: int, rng: Random) -> set[str]:
    if seed < 112:
        return {BESPOKE_MODES[(seed // 2 + seed) % len(BESPOKE_MODES)]}
    primary = rng.choice(BESPOKE_MODES)
    if primary == "clean" or rng.random() < 0.55:
        return {primary}
    extra = rng.choice(("u2028_separators", "partial_billing", "f22_nonzero_exit_or_lost", "post_close_late_action"))
    return {primary, extra} if primary != "torn_json" else {primary}


def _select_bespoke_roster(
    faults: set[str], rng: Random
) -> tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    if "slot0_plus_registers" in faults:
        slots = ("agent-0", "helper-c", "worker-a", "worker-b")
        return "slot0_plus_registers", slots, slots, ("agent-0",)
    k = rng.choice((2, 3, 4)) if ("partial_billing" in faults or "non_numeric_roster" in faults) else rng.choice((1, 2, 3, 4))
    if "non_numeric_roster" in faults:
        slots = NAMED_DIRS[:k]
        return "non_numeric", slots, slots, slots
    if k == 3 and rng.random() < 0.35:
        slots = ("agent-0", "agent-10", "agent-2")
    else:
        slots = tuple(f"agent-{i}" for i in range(k))
    return "aliased", slots, FACING_NAMES[:k], slots


def _select_bespoke_backend(
    faults: set[str], nan_kind: str | None, torn_target: str | None, rng: Random
) -> str:
    if "verifier_null_and_sub_enforced" in faults and nan_kind is None and torn_target is None and "partial_billing" not in faults:
        return "subscription_enforced"
    if "slot0_plus_registers" in faults and nan_kind is None and torn_target is None and "partial_billing" not in faults and rng.random() < 0.5:
        return "no_model_ctrl"
    if "zero_cost_explicit" in faults and rng.random() < 0.45 and nan_kind is None and torn_target is None:
        return "no_model_ctrl"
    if "missing_cost" in faults:
        return rng.choice(("missing_none", "subscription_unbounded", "fake0_trajectories"))
    if "chained_proxy_tamper" in faults or nan_kind in ("tokens", "cost") or torn_target == "proxy_jsonl":
        return "proxy_jsonl"
    if "unattributed_proxy_row" in faults:
        return rng.choice(("proxy_jsonl", "metadata_cost"))
    if torn_target == "proxy_json":
        return "proxy_json"
    if "zero_cost_explicit" in faults or "partial_billing" in faults:
        return rng.choice(("proxy_jsonl", "proxy_json", "metadata_cost"))
    return rng.choice(("proxy_jsonl", "proxy_json", "proxy_json_total", "subscription_enforced", "metadata_cost"))


def _write_bespoke_board_and_trajs(
    trial_dir: Path, rmode: str, slots: tuple[str, ...], facings: tuple[str, ...], disk_slots: tuple[str, ...],
    t0: float, end_ep: float, faults: set[str], torn_target: str | None, ag_h: str, no_model: bool, rng: Random,
) -> tuple[int, int, int]:
    legacy = rmode == "aliased" and rng.random() < 0.25 and len(slots) >= 2
    sep_txt = "plan\u2028ready\u2029now" if "u2028_separators" in faults else "plan ready"
    brows: list[dict[str, Any]] = [{"ts": t0 + 1.0, "event": "config", "policy": "default"}]
    reg_list = ("worker-a", "worker-b") if rmode == "slot0_plus_registers" else facings
    for i, f in enumerate(reg_list):
        brows.append({"ts": t0 + 2.0 + i * 0.2, "event": "register", "agent": f, "role": "worker"})
    if rmode == "slot0_plus_registers":
        brows.append({"ts": t0 + 2.6, "event": "subagent", "op": "spawn", "name": "helper-c"})
    seq_base = 1
    if rmode in ("non_numeric", "slot0_plus_registers"):
        brows.append({"ts": t0 + 3.5, "event": "send", "seq": 1, "agent": "ghost-sender", "text": "unregistered"})
        seq_base = 2
    locks = saved_dups = u_blocks = 0
    f0, f1 = facings[0], facings[1 % len(facings)]
    if len(facings) >= 2 and not legacy:
        brows.append({"ts": t0 + 5.0, "event": "guard_claim_granted", "agent": f0, "prefix": "src/a.py"})
        locks += 1
        brows.append({"ts": t0 + 6.0, "event": "send", "seq": seq_base, "agent": f0, "text": f"claiming src/a.py {sep_txt}"})
        brows.append({"ts": t0 + 7.0, "event": "guard_unread_block", "agent": f1, "action": "edit"})
        u_blocks += 1
        brows.append({"ts": t0 + 8.0, "event": "inbox", "agent": f1, "seqs": [seq_base]})
        brows.append({"ts": t0 + 8.5, "event": "guard_unread_unblock", "agent": f1})
        brows.append({"ts": t0 + 9.0, "event": "guard_claim_denied", "agent": f1, "prefix": "src/a.py"})
        saved_dups += 1
        brows.append({"ts": t0 + 10.0, "event": "guard_claim_released", "agent": f0, "prefix": "src/a.py"})
    else:
        brows.append({"ts": t0 + 6.0, "event": "post" if legacy else "send", "seq": seq_base, ("from" if legacy else "agent"): f0, "text": f"hello {sep_txt}"})
        if len(facings) >= 2:
            brows.append({"ts": t0 + 8.0, "event": "read" if legacy else "inbox", "agent": f1, "seqs": [seq_base]})
    if "post_close_late_action" in faults:
        brows.append({"ts": end_ep + 15.0, "event": "send", "seq": seq_base + 1, "agent": f0, "text": "late msg"})
    b_bytes = dump_jsonl(brows, crlf="u2028_separators" in faults and rng.random() < 0.5)
    if torn_target == "board":
        b_bytes += b'{"ts": 9999, "event": "send", "torn": '
    b_path = trial_dir / "agent" / "board-events.jsonl"
    b_path.parent.mkdir(parents=True, exist_ok=True)
    b_path.write_bytes(b_bytes)
    ag_doc: dict[str, Any] = {"name": ag_h, **({} if no_model else {"model_name": "sim/bespoke-model"})}
    for idx, slot in enumerate(disk_slots):
        t_path = trial_dir / "agent" / slot / "trajectory.json"
        if torn_target == "traj" and slot == disk_slots[-1]:
            t_path.parent.mkdir(parents=True, exist_ok=True)
            t_path.write_text('{"schema_version": "ATIF-v1.6", "steps": [', encoding="utf-8")
        else:
            steps = [
                {"step_id": 1, "source": "agent", "timestamp": iso_utc(t0 + 8.2 + idx), "tool_calls": [{"function_name": "mcp__board__inbox", "arguments": {}}]},
                {"step_id": 2, "source": "agent", "timestamp": iso_utc(t0 + 12.0 + idx), "tool_calls": [{"function_name": "bash", "arguments": {"command": "ls"}}]},
            ]
            write_json(t_path, {"schema_version": "ATIF-v1.6", "session_id": f"b-{slot}", "agent": ag_doc, "steps": steps})
    return (locks, saved_dups, u_blocks)


def _write_bespoke_proxy_summary(
    trial_dir: Path, slots: tuple[str, ...], backend: str, t0: float, faults: set[str], torn_target: str | None, rng: Random
) -> tuple[str, float | None, str | None]:
    k = len(slots)
    if backend in ("subscription_unbounded", "subscription_enforced"):
        enforced = backend == "subscription_enforced"
        ag_s = {s: {"usd": 0.4, "requests": 1, "tokens": {"input": 400, "output": 50}, "unpriced": {}} for s in slots}
        write_json(trial_dir / "agent" / "subscription-usage.json", {"billed_as": "subscription" if enforced else "claude-subscription", "budget_enforced": enforced, "total": {"usd": round(0.4 * k, 6), "unpriced": {}}, "agents": ag_s})
        return ("recorded", round(0.4 * k, 9), None) if enforced else ("missing", None, None)
    if backend == "no_model_ctrl":
        return "zero_no_model", 0.0, None
    if backend in ("missing_none", "fake0_trajectories"):
        return "missing", None, None
    if backend == "metadata_cost":
        is_zero = "zero_cost_explicit" in faults
        unattr = "unattributed_proxy_row" in faults
        if unattr:
            (trial_dir / "agent" / "proxy-usage.jsonl").write_bytes(dump_jsonl([{"seq": 1, "ts": t0 + 9.5, "agent": None, "usd": 0.02, "status": 200}]))
        is_part = "partial_billing" in faults or unattr
        per_u = 0.0 if is_zero else 0.06
        return ("partial", None, None) if is_part else ("zero_explicit" if is_zero else "recorded", round(per_u * k, 9), None)
    if backend == "proxy_json_total":
        write_json(trial_dir / "agent" / "proxy-usage.json", {"budget_enforced": True, "total_cost_usd": 0.125})
        return "recorded", 0.125, None
    is_zero = "zero_cost_explicit" in faults
    is_part = "partial_billing" in faults
    per_u = 0.0 if is_zero else 0.05
    unp_zero = {"by_model": {"haiku": 0}, "reason": "none"}
    unp_top = {"by_model": {"haiku": 2}} if (is_part and rng.random() < 0.5) else unp_zero
    ag_p = {
        s: {
            "usd": per_u, "requests": 1, "tokens": {"input": 300, "output": 40, "cache_read": 20},
            "unpriced": {"by_model": {"haiku": 1}} if (is_part and unp_top is unp_zero and s == slots[-1]) else unp_zero,
        }
        for s in slots
    }
    if torn_target == "proxy_json":
        (trial_dir / "agent" / "proxy-usage.json").write_text('{"budget_enforced": ', encoding="utf-8")
        return "missing", None, None
    write_json(trial_dir / "agent" / "proxy-usage.json", {"budget_enforced": True, "total": {"usd": round(per_u * k, 6), "unpriced": unp_top}, "agents": ag_p})
    return ("partial", None, None) if is_part else ("zero_explicit" if is_zero else "recorded", round(per_u * k, 9), None)


def _write_bespoke_proxy_jsonl(
    trial_dir: Path, facings: tuple[str, ...], t0: float, faults: set[str],
    torn_target: str | None, nan_kind: str | None, rng: Random,
) -> tuple[str, float | None, str | None]:
    k = len(facings)
    is_zero = "zero_cost_explicit" in faults
    unattr_only = "unattributed_proxy_row" in faults or ("partial_billing" in faults and rng.random() < 0.45)
    is_part = "partial_billing" in faults or "unattributed_proxy_row" in faults
    sep_mod = "sim/model\u2028v1" if "u2028_separators" in faults else "sim/bespoke-model"
    prows: list[dict[str, Any]] = []
    usds: list[float] = []
    for i, f in enumerate(facings):
        u_val: Any = 0.0 if is_zero else round(0.03 + 0.01 * i, 6)
        if is_part and not unattr_only and i == k - 1:
            u_val = None
        if nan_kind == "cost" and i == 0:
            u_val = float("inf")
        in_tok: Any = float("nan") if (nan_kind == "tokens" and i == 0) else 320 + 10 * i
        if isinstance(u_val, float) and math.isfinite(u_val):
            usds.append(u_val)
        prows.append({"seq": i + 1, "ts": t0 + 7.0 + i, "agent": f, "model": sep_mod, "tokens": {"input": in_tok, "output": 45, "cache_read": 15}, "usd": u_val, "status": 200})
    if unattr_only:
        prows.append({"seq": len(prows) + 1, "ts": t0 + 9.5, "agent": None, "usd": 0.02, "status": 200})
    elif not is_part and nan_kind is None and rng.random() < 0.35:
        prows.append({"seq": len(prows) + 1, "ts": t0 + 9.5, "agent": None, "usd": None, "status": 401})
    chain_state: str | None = None
    if "chained_proxy_tamper" in faults and nan_kind is None:
        tamper = rng.random() < 0.5
        prows = seal_hash_chain(prows)
        if tamper:
            if len(prows) >= 2 and rng.random() < 0.5:
                prows[1] = {k2: v2 for k2, v2 in prows[1].items() if k2 not in ("prev_hash", "entry_hash", "hmac")}
            else:
                prows[0] = {**prows[0], "tampered": True}
        chain_state = "tampered" if tamper else "valid"
    p_bytes = dump_jsonl(prows, allow_nan=True)
    if torn_target == "proxy_jsonl":
        p_bytes += b'{"ts": 1099.0, "agent": "'
    (trial_dir / "agent" / "proxy-usage.jsonl").write_bytes(p_bytes)
    if is_part or nan_kind == "cost" or torn_target == "proxy_jsonl":
        return "partial", None, chain_state
    return ("zero_explicit" if is_zero else "recorded"), round(math.fsum(usds), 9), chain_state


def _write_bespoke_result_doc(
    trial_dir: Path, rmode: str, slots: tuple[str, ...], facings: tuple[str, ...], t0: float, end_ep: float,
    backend: str, ag_h: str, no_model: bool, has_err: bool, m30: float, raw_rew: Any, exp_rew: float | None,
    faults: set[str], torn_target: str | None, rng: Random,
) -> None:
    use_lost = has_err and rng.random() < 0.5
    is_zero = "zero_cost_explicit" in faults
    is_part_meta = "partial_billing" in faults and "unattributed_proxy_row" not in faults
    omit_meta_agents = rmode == "slot0_plus_registers" and not has_err and backend in ("proxy_jsonl", "proxy_json", "no_model_ctrl")
    agents_meta: dict[str, Any] = {}
    for s in (() if omit_meta_agents else slots):
        clean_exit: Any = rng.choice((0, "0", "00", "+0"))
        entry: dict[str, Any] = {
            "role": "worker", "harness": ag_h,
            **({} if no_model else {"model": "sim/bespoke-model"}),
            "exit": (137 if (has_err and not use_lost and s == slots[-1]) else clean_exit),
        }
        if backend == "fake0_trajectories":
            entry.update({"n_input_tokens": 300, "n_output_tokens": 40, "cost_usd": 0.0})
        elif backend == "metadata_cost":
            mc: Any = None if (is_part_meta and s == slots[-1]) else (0.0 if is_zero else 0.06)
            entry.update({"n_input_tokens": 300, "n_output_tokens": 40, "cost_usd": mc})
        agents_meta[s] = entry
    meta: dict[str, Any] = {
        "harness": ag_h, "orchestration": "async", "board_policy": "default", "agents": agents_meta,
        "cost_source": "trajectories" if backend == "fake0_trajectories" else "proxy",
        "marks": [{"mark": "m30", "mark_s": 1800, "reward": m30, "status": "graded"}],
    }
    if rmode == "aliased":
        meta["agent_names"] = dict(zip(slots, facings, strict=True))
    if use_lost:
        meta["lost_agents"] = [facings[-1]]
    if backend == "subscription_unbounded":
        meta["billed_as"] = "claude-subscription"
        meta["budget_enforced"] = False
    ver_null = "verifier_null_and_sub_enforced" in faults and exp_rew is not None
    res_doc = {
        "id": f"bsp-{trial_dir.name}", "trial_name": trial_dir.name, "task_name": "bespoke-task",
        "task_checksum": "cafebabe" * 8,
        "config": {
            "task": {"path": "bespoke-task"},
            "agent": {"import_path": ag_h if no_model else "multi_agent_harness.harbor.agent:TeamAgent"},
            "environment": {"import_path": "multi_agent_harness.harbor.environment:TeamEnvironment"},
        },
        "agent_info": {"name": ag_h if no_model else "TeamAgent", "version": "0.1.0"},
        "agent_result": {"metadata": meta},
        "verifier_result": None if ver_null else {"rewards": {"reward": raw_rew}},
        "reward_valid": exp_rew is not None, "exception_info": None,
        "started_at": iso_utc(t0), "finished_at": iso_utc(end_ep + 5.0),
        "agent_execution": {"started_at": iso_utc(t0 + 1.0), "finished_at": iso_utc(end_ep)},
    }
    if torn_target == "result":
        (trial_dir / "result.json").write_text('{"trial_name": "broken', encoding="utf-8")
    else:
        write_json(trial_dir / "result.json", res_doc, allow_nan=True)


def build_bespoke_trial(root: Path, seed: int, rng: Random) -> BespokeSpec:
    assert 0 <= seed <= 2**64 - 1
    faults = _choose_bespoke_faults(seed, rng)
    rmode, slots, facings, disk_slots = _select_bespoke_roster(faults, rng)
    t0 = 1_769_950_000.0 + float(seed % 50_000)
    end_ep = t0 + 120.0
    trial_dir = root / "bespoke_job" / f"bespoke-task__{seed % 1000:03d}"
    torn_target = rng.choice(("result", "proxy_jsonl", "proxy_json", "board", "traj")) if "torn_json" in faults else None
    nan_kind = rng.choice(("tokens", "cost", "reward")) if "nan_inf_tokens" in faults else None
    backend = _select_bespoke_backend(faults, nan_kind, torn_target, rng)
    no_model = backend == "no_model_ctrl"
    ag_h = rng.choice(("nop", "oracle", "harbor.agents:ScriptAgent")) if no_model else "claude-code"
    guard_counts = _write_bespoke_board_and_trajs(
        trial_dir, rmode, slots, facings, disk_slots, t0, end_ep, faults, torn_target, ag_h, no_model, rng
    )
    if backend == "proxy_jsonl":
        cost_kind, exp_cost, chain_state = _write_bespoke_proxy_jsonl(
            trial_dir, facings, t0, faults, torn_target, nan_kind, rng
        )
    else:
        cost_kind, exp_cost, chain_state = _write_bespoke_proxy_summary(
            trial_dir, slots, backend, t0, faults, torn_target, rng
        )
    raw_rew: Any = rng.choice((float("nan"), -1.0)) if nan_kind == "reward" else round(rng.uniform(0.15, 0.95), 6)
    exp_rew = None if nan_kind == "reward" else float(raw_rew)
    m30 = round((exp_rew or 0.4) * 0.5, 6)
    write_json(trial_dir / "marks" / "m30" / "reward.json", {"reward": m30})
    write_json(trial_dir / "verifier" / "reward.json", {"reward": raw_rew}, allow_nan=True)
    has_err = "f22_nonzero_exit_or_lost" in faults
    _write_bespoke_result_doc(
        trial_dir, rmode, slots, facings, t0, end_ep, backend, ag_h, no_model, has_err, m30, raw_rew, exp_rew, faults, torn_target, rng
    )
    return BespokeSpec(
        trial_dir=trial_dir, slots=slots, faults=frozenset(faults), torn_target=torn_target,
        cost_backend=backend, cost_kind=cost_kind, expected_reward=exp_rew,
        expected_cost_usd=exp_cost, expected_marks={"m30": m30}, has_seat_error=has_err,
        has_post_close_action="post_close_late_action" in faults,
        proxy_chain_state=chain_state, guard_counts=guard_counts,
    )

from __future__ import annotations

import json
import math
import shutil
import sys
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tidegauge.load as load_module
from tidegauge import _bespoke as bsp
from tidegauge.atif import read_trajectory
from tidegauge.load import _rfile, _safe_parse_trial, bespoke_telemetry, load_arm
from tidegauge.model import Problem
from tidegauge.sim_fixture import START, Outcome, Scenario, TrialSpec, write_job, write_json

BESPOKE_NAMES = ("amber-cedar-hawk", "brisk-pine-otter", "calm-river-lynx", "dawn-stone-finch")
def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
def _bespoke_board_and_trajectories(path: Path, slots: list[str], facings: list[str], silent: bool) -> None:
    board_rows: list[dict[str, object]] = [{"ts": 1000.0, "event": "config", "policy": "NoMessagesPolicy" if silent else "default"}]
    for i, f in enumerate(facings):
        board_rows.append({"ts": 1001.0 + i, "event": "register", "agent": f, "role": "worker"})
    if not silent:
        board_rows.append({"ts": 1010.0, "event": "send", "seq": 1, "agent": facings[0], "text": "plan ready"})
        if len(facings) > 1:
            board_rows.append({"ts": 1012.0, "event": "send", "seq": 2, "agent": facings[1], "text": "ack plan"})
            board_rows.append({"ts": 1015.0, "event": "inbox", "agent": facings[0], "seqs": [2]})
            board_rows.append({"ts": 1016.0, "event": "inbox", "agent": facings[1], "seqs": [1]})
    _write_jsonl(path / "agent" / "board-events.jsonl", board_rows)
    for idx, slot in enumerate(slots):
        sdir = path / "agent" / slot
        sdir.mkdir(parents=True, exist_ok=True)
        steps = [
            {"step_id": 1, "source": "agent", "timestamp": "1970-01-01T00:16:54Z", "tool_calls": [{"function_name": "mcp__board__inbox", "arguments": {}}], "metrics": {"prompt_tokens": 120, "cached_tokens": 40, "completion_tokens": 15}},
            {"step_id": 2, "source": "agent", "timestamp": f"1970-01-01T00:16:{57 + idx:02d}Z", "tool_calls": [{"function_name": "bash", "arguments": {"command": "git commit -am ok"}}], "metrics": {"prompt_tokens": 200, "cached_tokens": 100, "completion_tokens": 25}},
        ]
        write_json(sdir / "trajectory.json", {
            "schema_version": "ATIF-v1.6", "agent": {"name": "claude-code", "model_name": "sim/bespoke-model"}, "steps": steps,
            "final_metrics": {"total_prompt_tokens": 320, "total_cached_tokens": 140, "total_completion_tokens": 40},
        })
def _bespoke_usage_files(path: Path, slots: list[str], facings: list[str], cost_mode: str) -> None:
    k = len(slots)
    tok = {"input": 320, "output": 40, "cache_read": 140}
    if cost_mode in ("proxy_jsonl", "partial_unpriced"):
        partial = cost_mode == "partial_unpriced"
        _write_jsonl(
            path / "agent" / "proxy-usage.jsonl",
            [
                {
                    "ts": 1011.0 + i,
                    "agent": facings[i],
                    "model": "sim/bespoke-model",
                    "tokens": tok,
                    "usd": 0.04 if (not partial or i == 0) else None,
                    "status": 200,
                }
                for i in range(k)
            ],
        )
    elif cost_mode in ("proxy_json_zero", "standalone_no_result"):
        usd = 0.0 if cost_mode == "proxy_json_zero" else 0.04
        write_json(
            path / "agent" / "proxy-usage.json",
            {
                "budget_enforced": True,
                "total": {"usd": round(usd * k, 6), "requests": k, "unpriced": {}},
                "agents": {
                    s: {"usd": usd, "requests": 1, "tokens": tok, "unpriced": {}} for s in slots
                },
            },
        )
    elif cost_mode == "subscription_unbounded":
        write_json(
            path / "agent" / "subscription-usage.json",
            {
                "billed_as": "claude-subscription",
                "budget_enforced": False,
                "total": {"usd": 0.5 * k, "requests": k, "unpriced": {}},
                "agents": {
                    s: {"usd": 0.5, "requests": 1, "tokens": tok, "unpriced": {}} for s in slots
                },
            },
        )
def write_bespoke_trial( path: Path, spec: TrialSpec, *, k: int = 2, cost_mode: str = "proxy_jsonl", silent: bool = False ) -> None:
    assert 1 <= k <= 4
    path.mkdir(parents=True, exist_ok=True)
    slots, facings = [f"agent-{i}" for i in range(k)], list(BESPOKE_NAMES[:k])
    _bespoke_board_and_trajectories(path, slots, facings, silent)
    reward = 0.0 if spec.reward is None else spec.reward
    for label, scale in (("m30", 0.5), ("h01", 1.0)):
        mdir = path / "marks" / label
        mdir.mkdir(parents=True, exist_ok=True)
        write_json(mdir / "reward.json", {"reward": round(reward * scale, 6)})
    (path / "verifier").mkdir(exist_ok=True)
    write_json(path / "verifier" / "reward.json", {"reward": reward})
    _bespoke_usage_files(path, slots, facings, cost_mode)
    if cost_mode == "standalone_no_result":
        return
    is_sub = cost_mode == "subscription_unbounded"
    sub_f = {"billed_as": "claude-subscription", "cost_usd": 0.5} if is_sub else {}
    base_a = {"role": "worker", "harness": "claude-code", "model": "sim/bespoke-model", "exit": 0}
    meta: dict[str, object] = {
        "harness": "claude-code",
        "orchestration": "async",
        "agent_names": dict(zip(slots, facings, strict=True)),
        "board_policy": "NoMessagesPolicy" if silent else "default",
        "cost_source": "transcripts" if is_sub else "proxy",
        "agents": {s: {**base_a, **sub_f} for s in slots},
        "marks": [
            {"mark": "m30", "mark_s": 1800, "reward": round(reward * 0.5, 6), "status": "graded"},
            {"mark": "h01", "mark_s": 3600, "reward": reward, "status": "graded", "final": True},
        ],
        **({"billed_as": "claude-subscription", "budget_enforced": False} if is_sub else {}),
    }
    end = f"2026-02-05T16:{10 + spec.index // 60:02d}:{spec.index % 60:02d}Z"
    env_imp = "multi_agent_harness.harbor.environment:TeamEnvironment"
    cfg = {"task": {"path": spec.task}, "agent": {"import_path": "multi_agent_harness.harbor.agent:TeamAgent"}, "environment": {"import_path": env_imp}}
    write_json(path / "result.json", {
        "trial_name": spec.name, "task_name": spec.task, "task_id": {"path": spec.task},
        "source": "sim-bespoke", "task_checksum": f"sum-{spec.task}", "config": cfg,
        "agent_info": {"name": "TeamAgent", "version": "0.1.0"},
        "agent_result": {"cost_usd": 0.0, "metadata": meta},
        "verifier_result": {"rewards": {"reward": reward}}, "exception_info": None,
        "started_at": START, "finished_at": end, "agent_execution": {"started_at": START, "finished_at": end},
    })
def write_bespoke_arm( path: Path, outcomes: Outcome, k: int, *, cost_mode: str = "proxy_jsonl", silent: bool = False ) -> None:
    total = sum(len(rewards) for rewards in outcomes.values())
    write_job(path, total)
    for task, rewards in outcomes.items():
        for i, reward in enumerate(rewards):
            spec = TrialSpec(task, i, reward, 0)
            write_bespoke_trial(path / spec.name, spec, k=k, cost_mode=cost_mode, silent=silent)
def _check_bespoke_modes(b_root: Path, require_fn: Callable[[str, str, bool], None]) -> None:
    modes = ("proxy_json_zero", "subscription_unbounded", "partial_unpriced", "standalone_no_result")
    m_root = b_root / "modes"
    for idx, mode in enumerate(modes):
        write_bespoke_trial(m_root / mode, TrialSpec("t000", idx, 1.0, 0), k=2, cost_mode=mode)
    by_name = {t.path.name: t for t in load_arm(m_root).trials}
    require_fn("bespoke/modes", "all-modes-loaded", set(by_name) == set(modes))
    require_fn("bespoke/modes", "zero-preserved", by_name["proxy_json_zero"].cost_usd == 0.0)
    sub_t = by_name["subscription_unbounded"]
    sub_tel = bespoke_telemetry(sub_t.path)
    sub_ok = sub_t.cost_usd is None and sub_tel is not None and sub_tel.cost_status == "unbounded_subscription"
    require_fn("bespoke/modes", "subscription-not-zero", sub_ok)
    part_t = by_name["partial_unpriced"]
    require_fn("bespoke/modes", "partial-flagged", part_t.cost_usd is None and "cost_usd" in part_t.partial_usage)
    st_t = by_name["standalone_no_result"]
    st_ok = (
        st_t.valid and st_t.seats == ("agent-0", "agent-1") and st_t.rewards.get("mark.m30") == 0.5
        and st_t.rewards.get("board.messages") == 2.0 and st_t.rewards.get("board.read_act_latency_sec") == 2.0
    )
    require_fn("bespoke/modes", "standalone-telemetry", st_ok)
def _check_bespoke_redteam( b_root: Path, require_fn: Callable[[str, str, bool], None], close_fn: Callable[[float, float], bool], ) -> None:
    rt = b_root / "redteam"
    p_vm, p_sl, p_unp, p_tot, p_ex = (rt / n for n in ("vm", "sl", "unp", "tot", "ex"))
    write_bespoke_trial(p_vm, TrialSpec("t010", 0, 1.0, 0), k=2, silent=True)
    vrows: list[dict[str, object]] = [
        {"t": i, "from": "alpha", "channel": "say", "text": f"m{i}"} for i in range(4)
    ]
    _write_jsonl(p_vm / "verifier" / "messages.jsonl", vrows)
    require_fn(
        "bespoke/rt", "vmsgs", load_arm(p_vm, reward_key="board.messages").trials[0].reward == 4.0
    )
    write_bespoke_trial(p_sl, TrialSpec("t011", 0, 1.0, 0), k=2, cost_mode="none", silent=True)
    res_sl = json.loads((p_sl / "result.json").read_text(encoding="utf-8"))
    srec = {"harness": "script", "model": "openrouter/anthropic/claude-haiku-5.5", "exit": 0}
    res_sl["agent_result"]["metadata"]["agents"] = {"agent-0": srec, "agent-1": dict(srec)}
    write_json(p_sl / "result.json", res_sl)
    sl_t = load_arm(p_sl).trials[0]
    sl_ok = sl_t.agent == "agent-0=script,agent-1=script" and sl_t.cost_usd is None
    require_fn("bespoke/rt", "slash-model", sl_ok and "openrouter/anthropic/" in (sl_t.model or ""))
    write_bespoke_trial(p_unp, TrialSpec("t012", 0, 1.0, 0), k=2, cost_mode="none", silent=True)
    deep: dict[str, object] = {}
    for _ in range(300):
        deep = {"n": deep}
    unp_m = {"by_model": {"haiku": 0}, "reason": "none", "deep": deep}
    ag_u = {s: {"usd": 0.05, "unpriced": unp_m} for s in ("agent-0", "agent-1")}
    write_json(
        p_unp / "agent" / "proxy-usage.json",
        {"total": {"usd": 0.1, "unpriced": unp_m}, "agents": ag_u},
    )
    unp_t = load_arm(p_unp).trials[0]
    require_fn(
        "bespoke/rt",
        "unp-zero",
        bool(unp_t.cost_usd and close_fn(unp_t.cost_usd, 0.1) and not unp_t.partial_usage),
    )
    write_bespoke_trial(p_tot, TrialSpec("t013", 0, 1.0, 0), k=2, cost_mode="none", silent=True)
    write_json(
        p_tot / "agent" / "proxy-usage.json", {"budget_enforced": True, "total_cost_usd": 0.125}
    )
    tot_t = load_arm(p_tot).trials[0]
    require_fn(
        "bespoke/rt",
        "tot-usd",
        bool(tot_t.cost_usd and close_fn(tot_t.cost_usd, 0.125) and not tot_t.partial_usage),
    )
    write_bespoke_trial(p_ex, TrialSpec("t014", 0, 1.0, 0), k=2)
    res_ex = json.loads((p_ex / "result.json").read_text(encoding="utf-8"))
    res_ex["exception_info"] = {"exception_type": "VerifierTimeoutError"}
    write_json(p_ex / "result.json", res_ex)
    ex_m, ex_b = (
        load_arm(p_ex, reward_key="mark.m30").trials[0],
        load_arm(p_ex, reward_key="board.messages").trials[0],
    )
    require_fn("bespoke/rt", "extra-exc", not ex_m.valid and not ex_b.valid)
def _check_bespoke_trunc(root: Path, require_fn: Callable[[str, str, bool], None]) -> None:
    t_res, t_st = root / "b-trunc" / "res", root / "b-trunc" / "no-res"
    write_bespoke_trial(t_res, TrialSpec("t090", 0, 1.0, 0), k=2, cost_mode="proxy_json")
    for fn in ("proxy-usage.json", "subscription-usage.json"):
        (t_res / "agent" / fn).write_text("{truncated", encoding="utf-8")
    write_bespoke_trial(
        t_st, TrialSpec("t091", 0, 1.0, 0), k=2, cost_mode="standalone_no_result"
    )
    (t_st / "agent" / "proxy-usage.json").write_text("{truncated", encoding="utf-8")
    arm_t = load_arm(root / "b-trunc")
    require_fn(
        "bespoke/trunc",
        "graceful",
        len(arm_t.trials) == 2 and not arm_t.problems and all(t.valid for t in arm_t.trials),
    )
def _check_bespoke_overflow_and_seq( root: Path, require_fn: Callable[[str, str, bool], None] ) -> None:
    huge = 10**400
    pr_vec, pr_st = bsp._proxy_row_usage(
        [{"tokens": {"input": huge}, "usd": 1e308}, {"usd": 1e308}], False
    )
    mem_vec, mem_st = bsp._member_usage(
        [], ({}, {}), {}, {"total_prompt_tokens": huge}, (False, False, False, None, False)
    )
    tot_vec, tot_part = bsp._rollup_totals(
        [[1e308, None, None, 1e308], [1e308, None, None, 1e308]],
        [True, True],
        ["recorded", "recorded"],
        {},
        False,
        False,
    )
    helpers_ok = (
        bsp._uint(huge) is None
        and bsp._fvec(huge, None, None, None) == [None, None, None, None]
        and pr_vec == [None, None, None, None]
        and pr_st == "partial"
        and mem_vec == [None, None, None, None]
        and mem_st == "missing"
        and tot_vec == [None, None, None, None]
        and tot_part == ("tokens_in", "cost_usd")
        and bsp._parse_seq_list(["1", "\u00b2", "1" * 5000, " 42 ", 7, True]) == {1, 42, 7}
    )
    require_fn("bespoke/hardening", "overflow-and-seq-helpers", helpers_ok)
    ov_root = root / "b-hard-ov"
    tdir = ov_root / "t0"
    write_bespoke_trial(tdir, TrialSpec("t000", 0, 1.0, 0), k=2, cost_mode="none")
    _write_jsonl(
        tdir / "agent" / "proxy-usage.jsonl",
        [
            {"agent": "amber-cedar-hawk", "tokens": {"input": huge}, "usd": 1e308, "status": 200},
            {"agent": "brisk-pine-otter", "tokens": {"input": 10}, "usd": 1e308, "status": 200},
        ],
    )
    _write_jsonl(
        tdir / "agent" / "board-events.jsonl",
        [
            {"ts": 1001.0, "event": "register", "agent": "amber-cedar-hawk"},
            {"ts": 1002.0, "event": "send", "seq": 2, "agent": "brisk-pine-otter"},
            {"ts": 1015.0, "event": "inbox", "agent": "amber-cedar-hawk", "seqs": ["\u00b2", "1" * 5000, "2"]},
        ],
    )
    arm_ov = load_arm(ov_root)
    ov_ok = len(arm_ov.trials) == 1 and not arm_ov.problems and arm_ov.trials[0].cost_usd is None
    require_fn("bespoke/hardening", "overflow-and-seq-load-arm", ov_ok)
def _check_bespoke_symlinks(root: Path, require_fn: Callable[[str, str, bool], None]) -> None:
    sec_root, out = root / "b-hard-sec", root / "b-hard-outside"
    out.mkdir(parents=True)
    write_json(out / "proxy-usage.json", {"budget_enforced": True, "total_cost_usd": 9.99})
    write_json(
        out / "trajectory.json",
        {"schema_version": "ATIF-v1.6", "final_metrics": {"total_prompt_tokens": 999}},
    )
    t_dir, t_slot = sec_root / "t-dir", sec_root / "t-slot"
    write_bespoke_trial(t_dir, TrialSpec("t000", 0, 1.0, 0), k=1, cost_mode="none")
    shutil.rmtree(t_dir / "agent")
    (t_dir / "agent").symlink_to(out)
    write_bespoke_trial(t_slot, TrialSpec("t001", 1, 1.0, 0), k=1, cost_mode="none")
    shutil.rmtree(t_slot / "agent" / "agent-0")
    (t_slot / "agent" / "agent-0").symlink_to(out)
    arm_s = load_arm(sec_root)
    traj = read_trajectory(t_dir)
    sym_ok = (
        _rfile(t_dir, "agent", "proxy-usage.json") is None
        and _rfile(t_slot, "agent", "agent-0", "trajectory.json") is None
        and len(arm_s.trials) == 2
        and all(t.cost_usd != 9.99 and t.tokens_in != 999 for t in arm_s.trials)
        and traj is not None
        and traj.problem == "unreadable: symlink"
    )
    require_fn("bespoke/hardening", "rfile-rejects-intermediate-symlinks", sym_ok)
def _check_bespoke_recursion_and_symlinks( root: Path, require_fn: Callable[[str, str, bool], None] ) -> None:
    deep = "[" * 20_000 + "]" * 20_000
    d_root = root / "b-hard-deep"
    dt = d_root / "t0"
    write_bespoke_trial(dt, TrialSpec("t000", 0, 1.0, 0), k=1, cost_mode="none")
    (dt / "agent" / "agent-0" / "trajectory.json").write_text(deep, encoding="utf-8")
    (dt / "marks" / "m30" / "reward.json").write_text(deep, encoding="utf-8")
    (dt / "agent" / "proxy-usage.json").write_text(deep, encoding="utf-8")
    (dt / "agent" / "board-events.jsonl").write_text(deep + "\n", encoding="utf-8")
    arm_d = load_arm(d_root)
    bad_root = root / "b-hard-badres"
    (bad_root / "t0").mkdir(parents=True)
    (bad_root / "t0" / "result.json").write_text(deep, encoding="utf-8")
    arm_b = load_arm(bad_root)
    prev_digits = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        parsed = _safe_parse_trial(
            dt, {"trial_name": 10**1000, "task_name": "t0"}, None, None, dt / "result.json"
        )
    finally:
        sys.set_int_max_str_digits(prev_digits)
    deep_ok = (
        len(arm_d.trials) == 1
        and not arm_d.problems
        and len(arm_b.problems) == 1
        and isinstance(parsed, Problem)
    )
    require_fn("bespoke/hardening", "recursion-and-str-digits", deep_ok)
    _check_bespoke_symlinks(root, require_fn)
def _canonical(value: Any) -> bytes:
    def default(item: Any) -> str:
        if isinstance(item, Path):
            return str(item)
        if isinstance(item, datetime):
            return item.isoformat()
        raise TypeError(type(item).__name__)

    return json.dumps(
        asdict(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=default,
    ).encode("utf-8")
def _attempt(call: Callable[[], Any]) -> tuple[Any, str]:
    try:
        return call(), ""
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"
def _symlink_case(root: Path, out: Path, kind: str, index: int, mode: str) -> tuple[Path, Path]:
    trial = root / f"t{index}"
    write_bespoke_trial(trial, TrialSpec(f"t{300 + index}", 0, 1.0, 0), k=1, cost_mode="none")
    relative = {
        "board": Path("agent/board-events.jsonl"),
        "trajectory": Path("agent/agent-0/trajectory.json"),
        "details": Path("verifier/details.json"),
    }[kind]
    target = trial / relative
    if mode == "direct":
        target.unlink(missing_ok=True)
        target.symlink_to(out / target.name)
    elif kind == "board":
        shutil.rmtree(trial / "agent")
        (trial / "agent").symlink_to(out)
    elif kind == "trajectory":
        shutil.rmtree(trial / "agent" / "agent-0")
        (trial / "agent" / "agent-0").symlink_to(out)
    else:
        shutil.rmtree(trial / "verifier")
        (trial / "verifier").symlink_to(out)
    return trial, target
def _check_bespoke_target_symlinks(root: Path, require_fn: Callable[[str, str, bool], None]) -> None:
    out = root / "b-hard-target-outside"
    out.mkdir()
    _write_jsonl(
        out / "board-events.jsonl",
        [{"ts": 1000.0 + i, "event": "send", "seq": i + 1, "agent": BESPOKE_NAMES[0]} for i in range(7)],
    )
    write_json(out / "trajectory.json", {
        "schema_version": "ATIF-v1.6", "agent": {"model_name": "outside/sentinel"},
        "final_metrics": {"total_prompt_tokens": 999, "total_cost_usd": 9.99},
    })
    write_json(out / "details.json", {"agents": ["outside-sentinel"]})
    for mode in ("direct", "escape"):
        arm_root = root / f"b-hard-target-{mode}"
        expected: dict[str, tuple[str, float | None, int | None]] = {}
        closed: dict[str, bool] = {}
        telemetry: dict[str, Any] = {}
        for index, kind in enumerate(("board", "trajectory", "details")):
            trial, target = _symlink_case(arm_root, out, kind, index, mode)
            messages = None if kind == "board" else 1.0
            tokens = None if kind == "trajectory" or (mode == "escape" and kind == "board") else 320
            expected[trial.name] = (kind, messages, tokens)
            trajectory = read_trajectory(trial, system_seat="agent-0")
            closed[trial.name] = _rfile(trial, *target.relative_to(trial).parts) is None and (
                kind != "trajectory" or trajectory is not None and trajectory.problem == "unreadable: symlink"
            )
            telemetry[trial.name] = bespoke_telemetry(trial)
        arm = load_arm(arm_root)
        by_name = {t.path.name: t for t in arm.trials}
        for name, (kind, messages, tokens) in expected.items():
            trial, tel = by_name.get(name), telemetry[name]
            ok = (
                len(arm.trials) == 3 and not arm.problems and closed[name] and trial is not None
                and tel is not None and trial.valid and trial.seats == ("agent-0",)
                and tel.fields["seats"] == ("agent-0",) and trial.tokens_in == tokens
                and tel.fields["tokens_in"] == tokens and trial.cost_usd is None
                and tel.fields["cost_usd"] is None and tel.board_messages == messages
                and trial.rewards.get("board.messages") == messages
                and "outside-sentinel" not in tel.fields["agent"]
                and "outside/sentinel" not in (trial.model or "") and "outside/sentinel" not in (tel.fields["model"] or "")
            )
            require_fn(f"bespoke/symlink-{mode}", f"{kind}-fail-closed-no-sentinel", ok)
def _write_bad_types(path: Path) -> None:
    write_bespoke_trial(path, TrialSpec("t400", 0, 1.0, 0), k=2, cost_mode="none")
    trajectory = json.loads((path / "agent/agent-0/trajectory.json").read_text(encoding="utf-8"))
    trajectory["steps"][0]["timestamp"] = True
    trajectory["steps"][0]["metrics"] = {"prompt_tokens": True, "cached_tokens": "40", "completion_tokens": math.nan}
    trajectory["steps"][1]["timestamp"] = math.nan
    trajectory["steps"][1]["metrics"] = {"prompt_tokens": "200", "cached_tokens": False, "completion_tokens": math.inf}
    trajectory["final_metrics"] = {
        "total_prompt_tokens": True, "total_cached_tokens": "140",
        "total_completion_tokens": math.nan, "total_cost_usd": math.inf,
    }
    write_json(path / "agent/agent-0/trajectory.json", trajectory)
    result = json.loads((path / "result.json").read_text(encoding="utf-8"))
    result["started_at"], result["finished_at"] = True, {"bad": 1}
    result["agent_execution"] = {"started_at": [], "finished_at": math.inf}
    write_json(path / "result.json", result)
    _write_jsonl(path / "agent/board-events.jsonl", [
        {"ts": True, "event": "send", "seq": 1, "agent": BESPOKE_NAMES[0]},
        {"ts": math.nan, "event": "send", "seq": 2, "agent": BESPOKE_NAMES[1]},
        {"ts": "not-a-time", "event": "inbox", "seqs": [2], "agent": BESPOKE_NAMES[0]},
        {"ts": math.inf, "event": "inbox", "seqs": [1], "agent": BESPOKE_NAMES[1]},
    ])
    board = path / "agent/board-events.jsonl"
    board.write_text(board.read_text(encoding="utf-8") + '{"event":"send","seq":', encoding="utf-8")
    (path / "verifier/details.json").write_text('{"agents":["outside-sentinel"]', encoding="utf-8")
def _check_bespoke_corrupt(root: Path, require_fn: Callable[[str, str, bool], None]) -> None:
    c_root, bad, truncated = root / "b-hard-corrupt", root / "b-hard-corrupt/t0", root / "b-hard-corrupt/t1"
    _write_bad_types(bad)
    write_bespoke_trial(truncated, TrialSpec("t401", 0, 1.0, 0), k=1, cost_mode="none")
    (truncated / "agent/agent-0/trajectory.json").write_text('{"steps":[', encoding="utf-8")
    (truncated / "agent/board-events.jsonl").write_text('{"event":"send"\n', encoding="utf-8")
    (truncated / "verifier/details.json").write_text('[truncated', encoding="utf-8")
    arm, load_error = _attempt(lambda: load_arm(c_root))
    tel, tel_error = _attempt(lambda: bespoke_telemetry(bad))
    truncated_tel, truncated_tel_error = _attempt(lambda: bespoke_telemetry(truncated))
    trajectory = read_trajectory(bad, system_seat="agent-0")
    truncated_trajectory = read_trajectory(truncated, system_seat="agent-0")
    bad_values = (True, False, None, "12", math.nan, math.inf, -math.inf)
    helpers_ok = all(bsp._num(v) is None and bsp._uint(v) is None and bsp._epoch(v) is None for v in bad_values)
    vec, status = bsp._proxy_row_usage([
        {"tokens": {"input": True, "output": 1.5, "cache_read": "2"}, "usd": math.nan, "status": 200},
    ], False)
    require_fn("bespoke/corrupt", "no-exception-load-or-telemetry", not load_error and not tel_error and not truncated_tel_error)
    require_fn("bespoke/corrupt", "invalid-scalars-and-token-types-ignored", helpers_ok and vec == [None] * 4 and status == "partial")
    present = all(v is not None for v in (arm, tel, trajectory, truncated_tel, truncated_trajectory))
    require_fn("bespoke/corrupt", "all-load-paths-return-values", present)
    if arm is None or tel is None or trajectory is None or truncated_tel is None or truncated_trajectory is None:
        return
    by_name = {t.path.name: t for t in arm.trials}
    trial, truncated_trial = by_name.get(bad.name), by_name.get(truncated.name)
    finite = all(math.isfinite(v) for t in arm.trials for v in (t.reward, t.cost_usd, *t.rewards.values()) if isinstance(v, float))
    encoded, encode_error = _attempt(lambda: _canonical(tel))
    ok = (
        len(arm.trials) == 2 and not arm.problems and all(t.valid for t in arm.trials) and trial is not None
        and trial.tokens_in is None and trial.tokens_cache is None and trial.tokens_out is None
        and trial.cost_usd is None and trial.started_at is None and trial.finished_at is None
        and trial.agent_started_at is None and trial.agent_finished_at is None and not trial.phase_seconds
        and tel.board_messages == 2 and tel.read_act_latency_sec is None
        and trial.rewards.get("board.messages") == 2.0 and "board.read_act_latency_sec" not in trial.rewards
        and trajectory.problem is None and trajectory.calls == () and trajectory.total_prompt_tokens is None
        and trajectory.total_cached_tokens is None and trajectory.total_completion_tokens is None
        and trajectory.last_agent_at is None and trajectory.last_step_at is None and finite and encoded and not encode_error
    )
    require_fn("bespoke/corrupt", "truncated-nonfinite-and-wrong-types-fail-closed", bool(ok))
    truncated_ok = (
        truncated_trial is not None and truncated_trial.tokens_in is None and truncated_trial.tokens_cache is None
        and truncated_trial.tokens_out is None and truncated_trial.cost_usd is None
        and truncated_tel.fields["tokens_in"] is None and truncated_tel.fields["tokens_cache"] is None
        and truncated_tel.fields["tokens_out"] is None and truncated_tel.fields["cost_usd"] is None
        and truncated_tel.board_messages == 0 and truncated_tel.read_act_latency_sec is None
        and truncated_trial.rewards.get("board.messages") == 0.0
        and "board.read_act_latency_sec" not in truncated_trial.rewards
        and (truncated_trajectory.problem or "").startswith("unreadable:")
    )
    require_fn("bespoke/corrupt", "truncated-trial-no-usage-or-phantom-board-metrics", truncated_ok)
def _check_bespoke_board_sequences(root: Path, require_fn: Callable[[str, str, bool], None]) -> None:
    a, b = BESPOKE_NAMES[:2]
    cases: list[tuple[str, list[dict[str, object]], float, float | None]] = [
        ("duplicate", [
            {"ts": 1010.0, "event": "send", "seq": 1, "agent": a},
            {"ts": 1011.0, "event": "send", "seq": 1, "agent": a},
            {"ts": 1015.0, "event": "inbox", "seqs": [1], "agent": a},
        ], 2.0, None),
        ("out-of-order", [
            {"ts": 1012.0, "event": "send", "seq": 2, "agent": b},
            {"ts": 1010.0, "event": "send", "seq": 1, "agent": a},
            {"ts": 1015.0, "event": "inbox", "seqs": [2], "agent": a},
            {"ts": 1016.0, "event": "inbox", "seqs": [1], "agent": b},
        ], 2.0, 2.0),
        ("future", [
            {"ts": 1010.0, "event": "send", "seq": 1, "agent": a},
            {"ts": 1015.0, "event": "inbox", "seqs": [2], "agent": b},
        ], 1.0, None),
        ("reversed", [
            {"ts": 1009.0, "event": "inbox", "seqs": [2], "agent": a},
            {"ts": 1010.0, "event": "send", "seq": 1, "agent": a},
            {"ts": 1012.0, "event": "send", "seq": 2, "agent": b},
        ], 2.0, None),
    ]
    s_root = root / "b-hard-sequences"
    for index, (name, rows, _, _) in enumerate(cases):
        trial = s_root / name
        write_bespoke_trial(trial, TrialSpec(f"t5{index:02d}", 0, 1.0, 0), k=2, cost_mode="none")
        _write_jsonl(trial / "agent/board-events.jsonl", rows)
    arm = load_arm(s_root)
    actual = {t.path.name: (t.rewards.get("board.messages"), t.rewards.get("board.read_act_latency_sec")) for t in arm.trials}
    expected = {name: (messages, latency) for name, _, messages, latency in cases}
    require_fn("bespoke/board-sequences", "exact-counts-and-no-phantom-read-latency", not arm.problems and actual == expected)
def _check_bespoke_reverse_enumeration(root: Path, require_fn: Callable[[str, str, bool], None]) -> None:
    d_root = root / "b-hard-reverse"
    write_bespoke_arm(d_root, {"t600": [1.0, 0.0], "t601": [0.5]}, 3)
    trial = d_root / "t600__000"
    normal = (_canonical(load_arm(d_root)), _canonical(bespoke_telemetry(trial)))
    original = load_module._BESPOKE_IO
    original_walk = load_module.os.walk
    reversed_io = replace(original, subdirs=lambda path: list(reversed(original.subdirs(path))))
    def reverse_walk(path: Path):
        for index, (directory, subdirs, files) in enumerate(original_walk(path)):
            assert index < 64
            subdirs[:], files[:] = reversed(subdirs), reversed(files)
            yield directory, subdirs, files
    with patch.object(load_module, "_BESPOKE_IO", reversed_io), patch.object(load_module.os, "walk", reverse_walk):
        reverse = (_canonical(load_arm(d_root)), _canonical(bespoke_telemetry(trial)))
    require_fn("bespoke/reverse-enumeration", "load-arm-and-telemetry-canonical-bytes-identical", normal == reverse)
def check_bespoke_suite( case: Scenario, root: Path, *, report_fn: Callable[..., dict[str, Any] | None], require_fn: Callable[[str, str, bool], None], effect_fn: Callable[[str, dict[str, Any]], None], close_fn: Callable[[float, float], bool], ) -> None:
    b_root = root / "bespoke"
    b_root.mkdir()
    arms_out = [case.arms[0], case.arms[1 % len(case.arms)], case.arms[2 % len(case.arms)]]
    b_paths = [b_root / "b-solo", b_root / "b-indep", b_root / "b-team"]
    write_bespoke_arm(b_paths[0], arms_out[0], k=1, silent=True)
    write_bespoke_arm(b_paths[1], arms_out[1], k=3, silent=True)
    write_bespoke_arm(b_paths[2], arms_out[2], k=3, silent=False)
    if aud := report_fn("bespoke/audit", "audit", b_paths):
        require_fn("bespoke/audit", "clean-bespoke-no-errors", aud["counts"]["error"] == 0)
    if sc := report_fn("bespoke/score", "score", b_paths):
        require_fn("bespoke/score", "three-arms-scored", len(sc["arms"]) == 3)
    if cmp := report_fn("bespoke/compare", "compare", b_paths[1:]):
        effect_fn("bespoke/compare", cmp)
    if dec := report_fn("bespoke/decompose", "decompose", b_paths):
        seats = [a["seats"] for a in dec["arms"]]
        require_fn("bespoke/decompose", "seat-counts", seats == [[1, 1], [3, 3], [3, 3]])
        c_ok = (
            close_fn(dec["arms"][0]["cost_per_trial"], 0.04)
            and close_fn(dec["arms"][2]["cost_per_trial"], 0.12)
            and close_fn(dec["arms"][2]["cost_ratio"], 3.0)
        )
        require_fn("bespoke/decompose", "cost-and-ratio", c_ok)
        eff = dec["effects"]
        d_sum = eff["headcount"]["difference"] + eff["coordination"]["difference"]
        require_fn("bespoke/decompose", "identity", close_fn(d_sum, eff["total"]["difference"]))
    if mdec := report_fn(
        "bespoke/mark-decompose", "decompose", b_paths, options=("--metric", "mark.m30")
    ):
        meff = mdec["effects"]
        m_sum = meff["headcount"]["difference"] + meff["coordination"]["difference"]
        require_fn(
            "bespoke/mark-decompose", "mark-identity", close_fn(m_sum, meff["total"]["difference"])
        )
    _check_bespoke_modes(b_root, require_fn)
    _check_bespoke_redteam(b_root, require_fn, close_fn)
    _check_bespoke_trunc(root, require_fn)
    _check_bespoke_overflow_and_seq(root, require_fn)
    _check_bespoke_recursion_and_symlinks(root, require_fn)
    _check_bespoke_target_symlinks(root, require_fn)
    _check_bespoke_corrupt(root, require_fn)
    _check_bespoke_board_sequences(root, require_fn)
    _check_bespoke_reverse_enumeration(root, require_fn)

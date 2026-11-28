from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence.multiagent_adapter import NormalizedMultiAgentTrial, read_multiagent_trial
from evallab.evidence.seat_forensics import TrialForensicsReport
from evallab.evidence.world_events import WorldEventLog
from muster import load as muster_load
from muster import regrade as muster_regrade
from muster.model import Problem as MusterProblem
from tidegauge import load as tg_load
from tidegauge.health import SeatFault
from tidegauge.model import Arm as TgArm
from tidegauge.model import Trial as TgTrial
from tools._diff_sim_gen_bespoke import BespokeSpec
from tools._diff_sim_gen_olam import OlamSpec, dump_jsonl, iso_utc, seal_hash_chain, write_json
from worldwatch import _chain as ww_chain
from worldwatch import _compare_triad as ww_triad
from worldwatch import _trial as ww_trial
from worldwatch import detectors as ww_detectors
from worldwatch import validity as ww_validity

TOL = 1e-9


@dataclass(frozen=True)
class WwOlamOut:
    bundle: ww_trial.TrialBundle
    validity: dict[str, Any]
    detectors: dict[str, Any]
    chain_ok: bool | None
    chain_err: str | None
    tokens: int | None


@dataclass(frozen=True)
class WwBespokeOut:
    bundle: ww_trial.TrialBundle
    validity: dict[str, Any]
    detectors: dict[str, Any]
    board_ok: bool | None
    board_err: str | None
    proxy_ok: bool | None
    proxy_err: str | None
    tokens: int | None


def _close_opt(a: float | None, b: float | None, tol: float = TOL) -> bool:
    if a is None or b is None:
        return a is b
    return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= tol


def load_ww_olam(spec: OlamSpec) -> WwOlamOut:
    bundle = ww_trial.load_trial_bundle(spec.trial_dir, "olam")
    validity = ww_validity.classify_trial_validity(spec.trial_dir, "olam")
    detectors = ww_detectors.analyze_trial_detectors(spec.trial_dir, "olam")
    ev_path = ww_chain.find_olam_event_log(spec.trial_dir)
    if ev_path is not None:
        _, chain_ok, chain_err = ww_chain.read_jsonl_static(
            ev_path, require_seq=True, hmac_key=spec.verify_hmac_key, root=spec.trial_dir
        )
    else:
        chain_ok, chain_err = None, None
    tokens = ww_triad.extract_trial_tokens(spec.trial_dir, "olam", bundle)
    return WwOlamOut(bundle, validity, detectors, chain_ok, chain_err, tokens)


def load_ww_bespoke(spec: BespokeSpec) -> WwBespokeOut:
    px_path = spec.trial_dir / "agent" / "proxy-usage.jsonl"
    if os.path.lexists(px_path):
        px_rows, proxy_ok, proxy_err = ww_chain.read_jsonl_static(
            px_path, require_seq=False, root=spec.trial_dir
        )
    else:
        px_rows, proxy_ok, proxy_err = [], None, None
    passed_rows = None if proxy_ok is False else (px_rows or None)
    bundle = ww_trial.load_trial_bundle(
        spec.trial_dir, "bespoke", proxy_rows=passed_rows
    )
    validity = ww_validity.classify_trial_validity(spec.trial_dir, "bespoke")
    detectors = ww_detectors.analyze_trial_detectors(spec.trial_dir, "bespoke")
    b_path = ww_chain.find_bespoke_board_log(spec.trial_dir)
    if b_path is not None:
        _, board_ok, board_err = ww_chain.read_jsonl_static(
            b_path, require_seq=False, root=spec.trial_dir
        )
    else:
        board_ok, board_err = None, None
    tokens = ww_triad.extract_trial_tokens(spec.trial_dir, "bespoke", bundle)
    return WwBespokeOut(
        bundle, validity, detectors, board_ok, board_err, proxy_ok, proxy_err, tokens
    )


def _check_ww_olam_core(
    run: Any,
    step: str,
    spec: OlamSpec,
    ev_trial: NormalizedMultiAgentTrial,
    tg_trial: TgTrial,
    ww: WwOlamOut,
) -> None:
    ww_roster = [s.seat for s in ww.bundle.seats]
    ev_roster = [m.member_id for m in ev_trial.members]
    run.require(
        step, "ww-olam-roster-parity",
        ww_roster == ev_roster == list(spec.seats),
        f"ww={ww_roster} ev={ev_roster} exp={list(spec.seats)}",
    )
    ev_rew = (ev_trial.rewards or {}).get("reward")
    run.require(
        step, "ww-olam-reward-parity",
        _close_opt(ww.bundle.reward, ev_rew) and _close_opt(ww.bundle.reward, spec.expected_reward),
        f"ww={ww.bundle.reward} ev={ev_rew} exp={spec.expected_reward}",
    )
    run.require(
        step, "ww-olam-reward-valid-parity",
        ww.bundle.reward_valid == bool(ev_trial.reward_valid) == tg_trial.valid == (spec.expected_reward is not None),
        f"ww={ww.bundle.reward_valid} ev={ev_trial.reward_valid} tg={tg_trial.valid}",
    )
    ww_cost = ww.bundle.cost_usd
    run.require(
        step, "ww-olam-cost-nonneg",
        ww_cost is None or (math.isfinite(ww_cost) and ww_cost >= 0.0),
        f"ww_cost={ww_cost}",
    )
    run.require(
        step, "ww-olam-tokens-nonneg",
        ww.tokens is None or (type(ww.tokens) is int and ww.tokens >= 0),
        f"ww_tokens={ww.tokens}",
    )
    run.require(
        step, "ww-olam-cost-parity",
        _close_opt(ww_cost, ev_trial.total_cost_usd) and _close_opt(ww_cost, spec.expected_cost_usd),
        f"ww={ww_cost} ev={ev_trial.total_cost_usd} exp={spec.expected_cost_usd}",
    )


def check_ww_olam(
    run: Any,
    step: str,
    spec: OlamSpec,
    ev_trial: NormalizedMultiAgentTrial,
    wlog: WorldEventLog,
    tg_trial: TgTrial,
    tg_faults: list[SeatFault],
    ww: WwOlamOut,
) -> None:
    _check_ww_olam_core(run, step, spec, ev_trial, tg_trial, ww)
    ww_drop = any(not s.in_seat_results for s in ww.bundle.seats)
    run.require(step, "ww-olam-f22-dropped-seat", ww_drop == spec.has_dropped_seat)
    ww_ec = any(s.exit_error is not None or s.exit_code not in (None, 0) for s in ww.bundle.seats)
    run.require(step, "ww-olam-f22-nonzero-exit", ww_ec == spec.has_nonzero_exit)
    ww_st = any(ww_validity._seat_stalled(s, ww.bundle, 300.0) for s in ww.bundle.seats)
    tg_st = any(f.kind == "stalled" for f in tg_faults)
    run.require(
        step, "ww-olam-10a-stall-parity",
        ww_st == tg_st == spec.is_stalled_10a,
        f"ww={ww_st} tg={tg_st} exp={spec.is_stalled_10a}",
    )
    exp_bad_chain = spec.has_broken_chain or spec.has_wrong_key_hmac or spec.has_corrupt_events or spec.has_invalid_seq
    if spec.kit_version == 2 or spec.has_corrupt_events or spec.has_invalid_seq:
        run.require(
            step, "ww-olam-chain-parity",
            (ww.chain_ok is False) == exp_bad_chain,
            f"ww_ok={ww.chain_ok} err={ww.chain_err} exp_bad={exp_bad_chain}",
        )
    if "u2028_separators" in spec.faults and not exp_bad_chain:
        run.require(
            step, "ww-olam-u2028-preserved",
            ww.chain_err is None and ww.detectors["chain_error"] is None and not wlog.parse_errors,
            f"chain_err={ww.chain_err} det_err={ww.detectors['chain_error']}",
        )
    torn_traj_only = spec.torn_target == "traj" and not spec.is_stalled_10a
    exp_meas = not (
        (spec.torn_target is not None and not torn_traj_only)
        or spec.has_corrupt_events or spec.has_dropped_seat
        or spec.has_nonzero_exit or spec.is_stalled_10a or spec.has_invalid_seq
        or spec.has_broken_chain or spec.expected_reward is None
    )
    run.require(
        step, "ww-olam-validity-measured",
        bool(ww.validity["measured"]) == exp_meas,
        f"ww_val={ww.validity} exp_meas={exp_meas}",
    )


def _check_ww_bespoke_core(
    run: Any,
    step: str,
    spec: BespokeSpec,
    ev_trial: NormalizedMultiAgentTrial,
    tg_trial: TgTrial,
    ww: WwBespokeOut,
) -> None:
    ww_roster = [s.seat for s in ww.bundle.seats]
    ev_roster = [m.member_id for m in ev_trial.members]
    tg_roster = list(tg_trial.seats)
    run.require(
        step, "ww-bespoke-roster-parity",
        ww_roster == ev_roster == tg_roster == list(spec.slots),
        f"ww={ww_roster} ev={ev_roster} tg={tg_roster} exp={list(spec.slots)}",
    )
    ev_rew = (ev_trial.rewards or {}).get("reward")
    run.require(
        step, "ww-bespoke-reward-parity",
        _close_opt(ww.bundle.reward, ev_rew) and _close_opt(ww.bundle.reward, spec.expected_reward),
        f"ww={ww.bundle.reward} ev={ev_rew} exp={spec.expected_reward}",
    )
    run.require(
        step, "ww-bespoke-reward-valid-parity",
        ww.bundle.reward_valid == bool(ev_trial.reward_valid) == tg_trial.valid == (spec.expected_reward is not None),
        f"ww={ww.bundle.reward_valid} ev={ev_trial.reward_valid} tg={tg_trial.valid}",
    )
    ww_cost = ww.bundle.cost_usd
    run.require(
        step, "ww-bespoke-cost-nonneg",
        ww_cost is None or (math.isfinite(ww_cost) and ww_cost >= 0.0),
        f"ww_cost={ww_cost}",
    )
    run.require(
        step, "ww-bespoke-tokens-nonneg",
        ww.tokens is None or (type(ww.tokens) is int and ww.tokens >= 0),
        f"ww_tokens={ww.tokens}",
    )


def check_ww_bespoke(
    run: Any,
    step: str,
    spec: BespokeSpec,
    ev_trial: NormalizedMultiAgentTrial,
    wlog: WorldEventLog,
    forensics: TrialForensicsReport,
    tg_trial: TgTrial,
    ww: WwBespokeOut,
) -> None:
    _check_ww_bespoke_core(run, step, spec, ev_trial, tg_trial, ww)
    ww_cost = ww.bundle.cost_usd
    strict_bad_proxy = spec.cost_backend == "proxy_jsonl" and ww.proxy_ok is False and (
        "nan_inf_tokens" in spec.faults or spec.proxy_chain_state == "tampered"
    )
    if strict_bad_proxy:
        run.require(step, "ww-bespoke-bad-proxy-rejected", ww_cost is None and ww.validity["reason"] == "corrupt-world-log")
    else:
        run.require(
            step, "ww-bespoke-cost-parity",
            _close_opt(ww_cost, ev_trial.total_cost_usd) and _close_opt(ww_cost, tg_trial.cost_usd)
            and _close_opt(ww_cost, spec.expected_cost_usd),
            f"backend={spec.cost_backend} ww={ww_cost} ev={ev_trial.total_cost_usd} tg={tg_trial.cost_usd} exp={spec.expected_cost_usd}",
        )
    ww_err = any(s.exception is not None or s.exit_error is not None or s.exit_code not in (None, 0) for s in ww.bundle.seats)
    ev_err = any(m.exception_type is not None or m.lost for m in ev_trial.members)
    run.require(
        step, "ww-bespoke-seat-error-parity",
        ww_err == ev_err == bool(tg_trial.seat_exceptions) == spec.has_seat_error,
        f"ww={ww_err} ev={ev_err} tg={tg_trial.seat_exceptions} exp={spec.has_seat_error}",
    )
    if spec.proxy_chain_state is not None and spec.torn_target != "proxy_jsonl":
        run.require(
            step, "ww-bespoke-proxy-chain-parity",
            (ww.proxy_ok is False) == (spec.proxy_chain_state == "tampered"),
            f"proxy_ok={ww.proxy_ok} err={ww.proxy_err} state={spec.proxy_chain_state}",
        )
    if "u2028_separators" in spec.faults and spec.torn_target not in ("board", "proxy_jsonl") and spec.proxy_chain_state != "tampered":
        run.require(
            step, "ww-bespoke-u2028-preserved",
            ww.board_err is None and ww.detectors["chain_error"] is None and not wlog.parse_errors,
            f"board_err={ww.board_err} det_err={ww.detectors['chain_error']}",
        )
    if spec.torn_target == "board":
        run.require(
            step, "ww-bespoke-torn-board-caught",
            ww.board_ok is False and ww.validity["reason"] == "corrupt-world-log" and not forensics.integrity.logs_complete,
        )
    if spec.torn_target == "proxy_jsonl":
        run.require(
            step, "ww-bespoke-torn-proxy-caught",
            ww.proxy_ok is False and ww.bundle.cost_usd is None and ww.validity["reason"] == "corrupt-world-log",
        )


def _write_symlink_olam_probe(base: Path, outside_dir: Path, t0: float, kind: str) -> Path:
    tdir = base / f"olam_{kind}"
    rows = seal_hash_chain([
        {"seq": 1, "t": t0 + 1.0, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 1}, "response": {"flag": True}},
        {"seq": 2, "t": t0 + 2.0, "seat": None, "kind": "admin.close", "method": "POST", "status": 200, "ok": True, "request": {}, "response": {"closed": True}},
    ])
    (tdir / "verifier").mkdir(parents=True, exist_ok=True)
    (tdir / "seats" / "p1" / "agent").mkdir(parents=True, exist_ok=True)
    seat_name = "../escape" if kind == "traversal" else "p1"
    cfg = {"schema_version": 1, "trial_name": tdir.name, "participants": [{"seat": seat_name, "name": "oracle"}]}
    res = {
        "schema_version": 1, "trial_name": tdir.name, "task_name": "boxes_sim",
        "config": cfg, "verifier_result": {"rewards": {"reward": 1.0}}, "reward_valid": True,
        "started_at": iso_utc(t0), "finished_at": iso_utc(t0 + 20.0),
        "agent_execution": {"started_at": iso_utc(t0 + 1.0), "finished_at": iso_utc(t0 + 15.0)},
        "seat_results": [{
            "seat": seat_name, "under_test": True, "agent_info": {"name": "oracle"},
            "agent_result": {"cost_usd": 0.0},
            "agent_execution": {"started_at": iso_utc(t0 + 1.0), "finished_at": iso_utc(t0 + 15.0)},
            "exception_info": None,
        }],
    }
    write_json(tdir / "config.json", cfg)
    if kind == "sym_result":
        os.symlink(outside_dir / "outside_result.json", tdir / "result.json")
    else:
        write_json(tdir / "result.json", res)
    if kind == "sym_events":
        os.symlink(outside_dir / "outside_events.jsonl", tdir / "verifier" / "events.jsonl")
    else:
        (tdir / "verifier" / "events.jsonl").write_bytes(dump_jsonl(rows))
    if kind == "sym_exit":
        os.symlink(outside_dir / "outside_exit.txt", tdir / "seats" / "p1" / "agent" / "exit-code.txt")
    elif kind == "sym_traj":
        os.symlink(outside_dir / "outside_traj.json", tdir / "seats" / "p1" / "agent" / "trajectory.json")
    return tdir


def _write_symlink_bespoke_probe(base: Path, outside_dir: Path, t0: float, kind: str) -> Path:
    tdir = base / f"bsp_{kind}"
    (tdir / "agent" / "agent-0").mkdir(parents=True, exist_ok=True)
    if kind == "sym_traj":
        os.symlink(outside_dir / "outside_traj.json", tdir / "agent" / "agent-0" / "trajectory.json")
    else:
        write_json(tdir / "agent" / "agent-0" / "trajectory.json", {"schema_version": "ATIF-v1.6", "agent": {"name": "claude-code", "model_name": "sim/b"}, "steps": [{"step_id": 1, "source": "agent", "timestamp": iso_utc(t0 + 5.0)}]})
    brows = [{"ts": t0 + 1.0, "event": "register", "agent": "amber-hawk"}, {"ts": t0 + 2.0, "event": "send", "seq": 1, "agent": "amber-hawk", "text": "ok"}]
    if kind == "sym_board":
        os.symlink(outside_dir / "outside_board.jsonl", tdir / "agent" / "board-events.jsonl")
    else:
        (tdir / "agent" / "board-events.jsonl").write_bytes(dump_jsonl(brows))
    if kind == "sym_proxy":
        os.symlink(outside_dir / "outside_proxy.jsonl", tdir / "agent" / "proxy-usage.jsonl")
    else:
        (tdir / "agent" / "proxy-usage.jsonl").write_bytes(dump_jsonl([{"ts": t0 + 3.0, "agent": "amber-hawk", "usd": 0.05, "status": 200}]))
    slot_name = "../escape" if kind == "traversal" else "agent-0"
    res = {
        "trial_name": tdir.name, "task_name": "bespoke-task",
        "config": {"task": {"path": "bespoke-task"}, "agent": {"import_path": "multi_agent_harness.harbor.agent:TeamAgent"}, "environment": {"import_path": "multi_agent_harness.harbor.environment:TeamEnvironment"}},
        "agent_info": {"name": "TeamAgent", "version": "0.1.0"},
        "agent_result": {"metadata": {"harness": "claude-code", "agent_names": {slot_name: "amber-hawk"}, "agents": {slot_name: {"role": "worker", "harness": "claude-code", "model": "sim/b", "exit": 0}}}},
        "verifier_result": {"rewards": {"reward": 1.0}}, "reward_valid": True,
        "started_at": iso_utc(t0), "finished_at": iso_utc(t0 + 20.0),
        "agent_execution": {"started_at": iso_utc(t0 + 1.0), "finished_at": iso_utc(t0 + 15.0)},
    }
    if kind == "sym_result":
        os.symlink(outside_dir / "outside_result.json", tdir / "result.json")
    else:
        write_json(tdir / "result.json", res)
    return tdir


def _setup_outside_decoys(outside_dir: Path, t0: float) -> None:
    outside_dir.mkdir(parents=True, exist_ok=True)
    write_json(outside_dir / "outside_result.json", {
        "trial_name": "evil", "task_name": "evil", "verifier_result": {"rewards": {"reward": 1.0}}, "reward_valid": True,
        "seat_results": [{"seat": "p1", "under_test": True, "agent_info": {"name": "oracle"}, "agent_result": {"cost_usd": 0.0}}],
    })
    (outside_dir / "outside_events.jsonl").write_bytes(dump_jsonl(seal_hash_chain([{"seq": 1, "t": t0 + 1.0, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {}, "response": {}}])))
    (outside_dir / "outside_board.jsonl").write_bytes(dump_jsonl([{"ts": t0 + 1.0, "event": "send", "seq": 1, "agent": "evil", "text": "pwn"}]))
    (outside_dir / "outside_proxy.jsonl").write_bytes(dump_jsonl([{"ts": t0 + 1.0, "agent": "amber-hawk", "usd": 99.0, "status": 200}]))
    (outside_dir / "outside_exit.txt").write_text("137\n", encoding="utf-8")
    write_json(outside_dir / "outside_traj.json", {
        "schema_version": "ATIF-v1.6", "agent": {"name": "claude-code", "model_name": "sim/outside"},
        "steps": [{"step_id": 1, "source": "agent", "timestamp": iso_utc(t0 + 5.0)}],
        "final_metrics": {"total_prompt_tokens": 9999, "total_completion_tokens": 999, "total_cost_usd": 88.0},
    })


def _check_probe_sym_result(run: Any, tdir: Path, eco: str) -> None:
    ev_t = run.capture(f"sec/{eco}/sym_result/ev", lambda: read_multiagent_trial(tdir))
    tg_arm: TgArm | None = run.capture(f"sec/{eco}/sym_result/tg", lambda: tg_load.load_arm(tdir))
    ww_b = run.capture(f"sec/{eco}/sym_result/ww_b", lambda: ww_trial.load_trial_bundle(tdir, eco))
    ww_v = run.capture(f"sec/{eco}/sym_result/ww_v", lambda: ww_validity.classify_trial_validity(tdir, eco))
    mu_r = run.capture(f"sec/{eco}/sym_result/mu", lambda: muster_load.load_trial(tdir))
    if ev_t is not None and tg_arm is not None and ww_b is not None and ww_v is not None and mu_r is not None:
        run.require(
            f"sec/{eco}/sym_result", "symlink-result-rejected-ev-tg-ww",
            "result_json:missing" in ev_t.anomalies and len(tg_arm.trials) == 0
            and ww_b.result_state == "unreadable" and not ww_v["measured"],
            f"ev={ev_t.anomalies} tg_trials={len(tg_arm.trials)} ww={ww_b.result_state}",
        )


def _check_probe_olam_other(run: Any, tdir: Path, kind: str) -> None:
    ev_t = run.capture(f"sec/olam/{kind}/ev", lambda: read_multiagent_trial(tdir))
    tg_arm: TgArm | None = run.capture(f"sec/olam/{kind}/tg", lambda: tg_load.load_arm(tdir))
    ww_b = run.capture(f"sec/olam/{kind}/ww_b", lambda: ww_trial.load_trial_bundle(tdir, "olam"))
    ww_v = run.capture(f"sec/olam/{kind}/ww_v", lambda: ww_validity.classify_trial_validity(tdir, "olam"))
    mu_r = run.capture(f"sec/olam/{kind}/mu", lambda: muster_load.load_trial(tdir))
    if ev_t is None or tg_arm is None or ww_b is None or ww_v is None or mu_r is None:
        return
    if kind == "sym_events":
        ev_p = ww_chain.find_olam_event_log(tdir)
        ok_ev = ev_p is not None and ww_chain.read_jsonl_static(ev_p, require_seq=True, root=tdir)[1] is False
        mu_v_ok, _ = muster_regrade.verify_event_chain(tdir / "verifier" / "events.jsonl")
        run.require("sec/olam/sym_events", "symlink-events-rejected", ok_ev and not mu_v_ok and not ww_v["measured"] and ww_v["reason"] == "corrupt-world-log")
    elif kind == "sym_exit":
        ev_ec = any(a.startswith("invalid_seat_exit_code:") for a in ev_t.anomalies)
        tg_ec = len(tg_arm.trials) == 1 and tg_arm.trials[0].seat_runs[0].exit_code is None
        ww_ec = ww_b.seats[0].exit_error is not None and not ww_v["measured"]
        mu_ec = muster_load.inspect_exit_code(tdir / "seats" / "p1" / "agent" / "exit-code.txt") is not None
        run.require("sec/olam/sym_exit", "symlink-exit-rejected", ev_ec and tg_ec and ww_ec and mu_ec, f"ev={ev_ec} tg={tg_ec} ww={ww_ec} mu={mu_ec}")
    elif kind == "sym_traj":
        ev_tr = ev_t.members[0].trajectory_status == "missing"
        ww_tr = ww_b.seats[0].atif is not None and ww_b.seats[0].atif.problem is not None
        run.require("sec/olam/sym_traj", "symlink-traj-rejected", ev_tr and ww_tr)
    else:
        ev_bad = any("invalid_participant_seat" in a or "invalid_seat_result_name" in a for a in ev_t.anomalies)
        tg_bad = len(tg_arm.trials) == 1 and tg_arm.trials[0].seat_runs[0].exit_code is None
        ww_bad = not ww_v["measured"] and any(s.exit_error is not None for s in ww_b.seats) and all(s.atif is None for s in ww_b.seats if s.seat == "../escape")
        mu_bad = isinstance(mu_r, MusterProblem)
        run.require("sec/olam/traversal", "traversal-seat-rejected-4way", ev_bad and tg_bad and ww_bad and mu_bad, f"ev={ev_bad} tg={tg_bad} ww={ww_bad} mu={mu_bad}")


def _check_probe_bespoke_other(run: Any, tdir: Path, kind: str) -> None:
    ev_t = run.capture(f"sec/bespoke/{kind}/ev", lambda: read_multiagent_trial(tdir))
    tg_arm: TgArm | None = run.capture(f"sec/bespoke/{kind}/tg", lambda: tg_load.load_arm(tdir))
    ww_b = run.capture(f"sec/bespoke/{kind}/ww_b", lambda: ww_trial.load_trial_bundle(tdir, "bespoke"))
    ww_v = run.capture(f"sec/bespoke/{kind}/ww_v", lambda: ww_validity.classify_trial_validity(tdir, "bespoke"))
    if ev_t is None or tg_arm is None or ww_b is None or ww_v is None:
        return
    if kind == "sym_board":
        bp = ww_chain.find_bespoke_board_log(tdir)
        b_bad = bp is not None and ww_chain.read_jsonl_static(bp, require_seq=False, root=tdir)[1] is False
        run.require("sec/bespoke/sym_board", "symlink-board-rejected", b_bad and not ww_v["measured"])
    elif kind == "sym_proxy":
        px_bad = ww_chain.read_jsonl_static(tdir / "agent" / "proxy-usage.jsonl", require_seq=False, root=tdir)[1] is False
        tg_none = len(tg_arm.trials) == 1 and tg_arm.trials[0].cost_usd is None
        run.require("sec/bespoke/sym_proxy", "symlink-proxy-rejected", px_bad and tg_none and ev_t.total_cost_usd is None and ww_b.cost_usd is None)
    elif kind == "sym_traj":
        ev_tr = ev_t.members[0].trajectory_status == "missing"
        ww_tr = ww_b.seats[0].atif is not None and ww_b.seats[0].atif.problem is not None
        tg_ok = len(tg_arm.trials) == 1 and tg_arm.trials[0].tokens_in is None
        run.require("sec/bespoke/sym_traj", "symlink-traj-rejected", ev_tr and ww_tr and tg_ok)
    else:
        tg_ok = len(tg_arm.trials) == 1 and "../escape" not in tg_arm.trials[0].seats
        ev_ok = "../escape" not in [m.member_id for m in ev_t.members]
        ww_ok = not ww_v["measured"] and all("../escape" not in str(s.atif.path) for s in ww_b.seats if s.atif is not None)
        run.require("sec/bespoke/traversal", "traversal-slot-rejected", ev_ok and tg_ok and ww_ok, f"ev={ev_ok} tg={tg_ok} ww={ww_ok}")


def check_symlink_and_traversal(run: Any, root: Path, seed: int, rng: Random) -> dict[str, Any]:
    t0 = 1_770_900_000.0 + float(seed % 5_000)
    sec_root = root / "sec_probes"
    outside_dir = root / "outside_secret"
    _setup_outside_decoys(outside_dir, t0)
    o_kind = ("sym_result", "sym_events", "sym_exit", "sym_traj", "traversal")[seed % 5 if seed < 128 else rng.randrange(5)]
    b_kind = ("sym_result", "sym_board", "sym_proxy", "sym_traj", "traversal")[(seed + 1) % 5 if seed < 128 else rng.randrange(5)]
    o_dir = _write_symlink_olam_probe(sec_root, outside_dir, t0, o_kind)
    b_dir = _write_symlink_bespoke_probe(sec_root, outside_dir, t0, b_kind)
    if o_kind == "sym_result":
        _check_probe_sym_result(run, o_dir, "olam")
    else:
        _check_probe_olam_other(run, o_dir, o_kind)
    if b_kind == "sym_result":
        _check_probe_sym_result(run, b_dir, "bespoke")
    else:
        _check_probe_bespoke_other(run, b_dir, b_kind)
    return {"olam_probe": o_kind, "bespoke_probe": b_kind}

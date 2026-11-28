from __future__ import annotations

import contextlib
import json
import math
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evallab.evidence.multiagent_adapter import NormalizedMultiAgentTrial, read_multiagent_trial
from evallab.evidence.seat_cda import (
    TrialCdaReport,
    analyze_normalized_trial_cda,
    format_cda_json,
)
from evallab.evidence.seat_forensics import (
    TrialForensicsReport,
    analyze_normalized_trial,
    format_forensics_json,
)
from evallab.evidence.world_events import WorldEventLog, load_world_events
from muster import load as muster_load
from muster import regrade as muster_regrade
from muster.model import Problem as MusterProblem
from muster.model import SeatTrial
from tidegauge import audit as tg_audit
from tidegauge import health as tg_health
from tidegauge import load as tg_load
from tidegauge.health import SeatFault
from tidegauge.model import Arm as TgArm
from tidegauge.model import Trial as TgTrial
from tools._diff_sim_check_ww import (
    TOL,
    WwBespokeOut,
    WwOlamOut,
    _close_opt,
    check_ww_bespoke,
    check_ww_olam,
    load_ww_bespoke,
    load_ww_olam,
)
from tools._diff_sim_gen_bespoke import BespokeSpec
from tools._diff_sim_gen_olam import OlamSpec

_ = TOL


@dataclass(frozen=True)
class Violation:
    seed: int
    step: str
    invariant: str
    detail: str = ""

    def format_line(self) -> str:
        tail = f": {self.detail}" if self.detail else ""
        return f"seed={self.seed} step={self.step} invariant={self.invariant}{tail}"


@dataclass
class SeedRun:
    seed: int
    trials: int = 0
    checks: int = 0
    violations: list[Violation] = field(default_factory=list)

    def require(self, step: str, invariant: str, holds: bool, detail: str = "") -> None:
        self.checks += 1
        if not holds:
            self.violations.append(Violation(self.seed, step, invariant, detail[:240]))

    def capture[T](self, step: str, fn: Callable[[], T]) -> T | None:
        self.checks += 1
        try:
            return fn()
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            self.violations.append(Violation(self.seed, step, "no-uncaught-exception", msg[:240]))
            return None


def _reject_nonfinite(tok: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {tok}")


def _load_evallab_all(
    trial_dir: Path,
) -> tuple[NormalizedMultiAgentTrial, WorldEventLog, TrialForensicsReport, TrialCdaReport]:
    ev_trial = read_multiagent_trial(trial_dir)
    roster = [m.member_id for m in ev_trial.members]
    wlog = load_world_events(
        trial_dir,
        roster=roster,
        member_aliases=ev_trial.member_aliases,
        agent_execution_finished_at=ev_trial.agent_execution_finished_at,
    )
    forensics = analyze_normalized_trial(ev_trial, wlog)
    cda = analyze_normalized_trial_cda(ev_trial, wlog, trial_dir=trial_dir)
    json.loads(format_forensics_json(forensics), parse_constant=_reject_nonfinite)
    json.loads(format_cda_json(cda), parse_constant=_reject_nonfinite)
    return ev_trial, wlog, forensics, cda


def _load_muster_all(
    trial_dir: Path, hmac_key: str | None
) -> tuple[bool, str | None, int, bool | None, bool, str | None, int]:
    logs = muster_load.event_logs(trial_dir)
    graded = logs.get("graded")
    if graded is None:
        return False, "missing graded events.jsonl", 0, False, False, "missing", 0
    rows, err = muster_load.read_events(graded)
    mu_ok, mu_len = (err is None and rows is not None), (len(rows) if rows is not None else 0)
    ev_path = trial_dir / "verifier" / "events.jsonl"
    v_ok, _ = muster_regrade.verify_event_chain(ev_path, hmac_key)
    text, r_err = muster_regrade.read_chain_text(ev_path)
    if r_err is not None or text is None:
        return mu_ok, err, mu_len, False, v_ok, r_err, 0
    c_status, prob, cnt = muster_regrade.check_event_chain(text, hmac_key)
    return mu_ok, err, mu_len, c_status, v_ok, prob, cnt


def _restore_exit_perms(trial_dir: Path, seats: tuple[str, ...]) -> None:
    for seat in seats:
        ec = trial_dir / "seats" / seat / "agent" / "exit-code.txt"
        if os.path.lexists(ec) and not os.path.islink(ec):
            with contextlib.suppress(OSError):
                os.chmod(ec, 0o644)


def _check_olam_roster_and_reward(
    run: SeedRun,
    step: str,
    spec: OlamSpec,
    ev_trial: NormalizedMultiAgentTrial,
    tg_trial: TgTrial,
    mu_items: list[SeatTrial | MusterProblem],
) -> None:
    ev_roster = [m.member_id for m in ev_trial.members]
    exp_roster = list(spec.seats)
    tg_exp = [] if spec.dropped_all else (exp_roster[:-1] if spec.has_dropped_seat else exp_roster)
    run.require(
        step, "roster-parity-evallab-tidegauge",
        ev_roster == exp_roster and list(tg_trial.seats) == tg_exp,
        f"ev={ev_roster} tg={list(tg_trial.seats)} exp={exp_roster}",
    )
    ev_rew = (ev_trial.rewards or {}).get("reward")
    if spec.expected_reward is not None:
        run.require(
            step, "reward-parity-evallab-tidegauge",
            _close_opt(ev_rew, tg_trial.reward) and _close_opt(ev_rew, spec.expected_reward),
            f"ev={ev_rew} tg={tg_trial.reward} exp={spec.expected_reward}",
        )
    else:
        run.require(step, "invalid-reward-evallab-none", ev_rew is None, f"ev={ev_rew}")
    run.require(
        step, "reward-valid-parity",
        bool(ev_trial.reward_valid) == tg_trial.valid == (spec.expected_reward is not None),
        f"ev={ev_trial.reward_valid} tg={tg_trial.valid}",
    )
    if not spec.dropped_all:
        mu_trials = [x for x in mu_items if isinstance(x, SeatTrial)]
        run.require(step, "muster-walk-loaded-seat-trial", len(mu_trials) == 1, str(mu_items))
        if mu_trials:
            mt = mu_trials[0]
            run.require(step, "roster-parity-muster-walk", [s.seat for s in mt.seats] == tg_exp)
            run.require(step, "reward-parity-muster", _close_opt(ev_rew, mt.rewards.get("reward")))
            run.require(step, "reward-valid-muster", mt.reward_valid == tg_trial.valid)
            run.require(
                step, "muster-seat-usage-nonneg",
                all(
                    (sr.cost_usd is None or (math.isfinite(sr.cost_usd) and sr.cost_usd >= 0.0))
                    and all(tv is None or (type(tv) is int and tv >= 0) for tv in (sr.tokens_in, sr.tokens_cache, sr.tokens_out))
                    for sr in mt.seats
                ),
            )
    else:
        run.require(step, "empty-seat-results-muster-problem", len(mu_items) == 1 and isinstance(mu_items[0], MusterProblem))


def _check_olam_cost_and_usage(
    run: SeedRun,
    step: str,
    spec: OlamSpec,
    ev_trial: NormalizedMultiAgentTrial,
    tg_trial: TgTrial,
) -> None:
    run.require(
        step, "evallab-cost-nonneg",
        ev_trial.total_cost_usd is None or (math.isfinite(ev_trial.total_cost_usd) and ev_trial.total_cost_usd >= 0.0),
    )
    run.require(
        step, "tidegauge-cost-nonneg",
        tg_trial.cost_usd is None or (math.isfinite(tg_trial.cost_usd) and tg_trial.cost_usd >= 0.0),
    )
    run.require(
        step, "tokens-nonneg-evallab-tidegauge",
        all(v is None or (type(v) is int and v >= 0) for v in (ev_trial.total_input_tokens, ev_trial.total_output_tokens, tg_trial.tokens_in, tg_trial.tokens_out)),
    )
    run.require(
        step, "evallab-cost-exact",
        ev_trial.cost_complete == (spec.expected_cost_usd is not None)
        and _close_opt(ev_trial.total_cost_usd, spec.expected_cost_usd),
        f"ev_complete={ev_trial.cost_complete} ev_cost={ev_trial.total_cost_usd} exp={spec.expected_cost_usd}",
    )
    if "traj_cost_fallback" not in spec.faults and not spec.has_dropped_seat and spec.cost_kind != "zero_no_model":
        run.require(
            step, "cost-completeness-parity",
            ev_trial.cost_complete == (tg_trial.cost_usd is not None),
            f"ev_c={ev_trial.cost_complete} ev={ev_trial.total_cost_usd} tg={tg_trial.cost_usd}",
        )
        run.require(
            step, "total-usd-parity",
            _close_opt(ev_trial.total_cost_usd, tg_trial.cost_usd),
            f"ev={ev_trial.total_cost_usd} tg={tg_trial.cost_usd}",
        )
        run.require(
            step, "tokens-parity",
            ev_trial.total_input_tokens == tg_trial.tokens_in and ev_trial.total_output_tokens == tg_trial.tokens_out,
            f"ev_in={ev_trial.total_input_tokens} tg_in={tg_trial.tokens_in}",
        )
    if spec.cost_kind in ("zero_explicit", "zero_no_model"):
        run.require(
            step, "zero-cost-preserved-not-missing",
            ev_trial.cost_complete and ev_trial.total_cost_usd == 0.0,
        )
    elif spec.cost_kind == "missing":
        run.require(
            step, "missing-cost-not-zero",
            not ev_trial.cost_complete and ev_trial.total_cost_usd is None and tg_trial.cost_usd is None,
        )
    elif spec.cost_kind == "partial":
        tg_ok = spec.has_dropped_seat or (
            tg_trial.cost_usd is None and ("traj_cost_fallback" in spec.faults or "cost_usd" in tg_trial.partial_usage)
        )
        run.require(
            step, "partial-billing-detected",
            not ev_trial.cost_complete and ev_trial.total_cost_usd is None and tg_ok,
            f"tg_partial={tg_trial.partial_usage} tg_cost={tg_trial.cost_usd}",
        )


def _check_olam_liveness(
    run: SeedRun,
    step: str,
    spec: OlamSpec,
    ev_trial: NormalizedMultiAgentTrial,
    tg_trial: TgTrial,
    tg_faults: list[SeatFault],
    mu_ec: bool,
) -> None:
    ev_anom = ev_trial.anomalies
    ev_drop = any(a.startswith("missing_seat_result:") for a in ev_anom)
    run.require(step, "f22-dropped-seat-evallab", ev_drop == spec.has_dropped_seat)
    ev_ec = any(a.startswith(("nonzero_seat_exit:", "invalid_seat_exit_code:")) for a in ev_anom)
    run.require(
        step, "f22-nonzero-exit-evallab-muster",
        ev_ec == mu_ec == spec.has_nonzero_exit,
        f"ev={ev_ec} mu={mu_ec} exp={spec.has_nonzero_exit}",
    )
    ev_st = any(a.startswith("stalled_seat_timeout:") for a in ev_anom)
    tg_st = any(f.kind == "stalled" for f in tg_faults)
    run.require(
        step, "amendment-10a-stall-parity",
        ev_st == tg_st == spec.is_stalled_10a,
        f"ev={ev_st} tg={tg_st} exp={spec.is_stalled_10a}",
    )
    if spec.is_active_10a and not spec.has_dropped_seat and not spec.has_nonzero_exit:
        run.require(
            step, "amendment-10a-active-timeout-measured",
            not ev_st and not tg_st and "AgentTimeoutError" in set(tg_trial.seat_exceptions.values()),
        )


def _check_olam_chain_and_logs(
    run: SeedRun,
    step: str,
    spec: OlamSpec,
    wlog: WorldEventLog,
    forensics: TrialForensicsReport,
    cda: TrialCdaReport,
    mu_ev: tuple[bool, str | None, int, bool | None, bool, str | None, int],
) -> None:
    mu_ok, mu_err, _, c_status, v_ok, _, _ = mu_ev
    if "u2028_separators" in spec.faults and not (spec.has_invalid_seq or spec.has_broken_chain or spec.has_corrupt_events):
        c_ok = (c_status is False and not v_ok) if spec.has_wrong_key_hmac else ((c_status is True and v_ok) if spec.kit_version == 2 else (c_status is None and v_ok))
        run.require(step, "u2028-preserved-cleanly", not wlog.parse_errors and mu_ok and c_ok, f"mu_err={mu_err} c={c_status}")
    if spec.kit_version == 2 or spec.has_corrupt_events:
        exp_c_bad = spec.has_broken_chain or spec.has_wrong_key_hmac or spec.has_corrupt_events
        run.require(
            step, "event-chain-muster-parity",
            (c_status is False) == (not v_ok) == exp_c_bad,
            f"c_status={c_status} v_ok={v_ok} exp_bad={exp_c_bad}",
        )
    if spec.kit_version == 2 and not spec.has_wrong_key_hmac:
        gi = cda.guard_impact
        run.require(
            step, "event-chain-cda-parity",
            gi.hash_chain_checked_trials == 1
            and (gi.hash_chain_tampered_trials == 1) == (spec.has_broken_chain or spec.has_corrupt_events),
        )
    if spec.has_invalid_seq or spec.has_corrupt_events:
        run.require(
            step, "invalid-seq-flagged-both",
            bool(wlog.parse_errors) and not forensics.integrity.logs_complete and not mu_ok,
        )
    if not (spec.has_invalid_seq or spec.has_corrupt_events):
        ev_post = forensics.collisions.post_end_of_play_events > 0
        run.require(step, "post-close-late-action-parity", ev_post == spec.has_post_close_action)
        gi = cda.guard_impact
        run.require(
            step, "olam-guard-impact-exact",
            (gi.claim_locks_granted, gi.claim_rejections_saved_dups, gi.unread_blocks_count) == spec.guard_counts,
        )
    exp_bad_logs = (
        spec.torn_target is not None or spec.has_corrupt_events or spec.has_dropped_seat or spec.has_nonzero_exit
        or spec.is_stalled_10a or spec.has_invalid_seq or spec.has_broken_chain
    )
    run.require(
        step, "evallab-logs-complete-exact",
        forensics.integrity.logs_complete == (not exp_bad_logs),
        f"logs_ok={forensics.integrity.logs_complete} issues={forensics.integrity.issues}",
    )


def evaluate_olam(run: SeedRun, spec: OlamSpec) -> dict[str, Any]:
    run.trials += 1
    step = "olam"
    try:
        ev_out = run.capture(f"{step}/evallab", lambda: _load_evallab_all(spec.trial_dir))
        tg_arm = run.capture(f"{step}/tidegauge", lambda: (arm := tg_load.load_arm(spec.trial_dir), tg_audit.audit_arm(arm))[0])
        mu_items = run.capture(f"{step}/muster-walk", lambda: list(muster_load.walk(spec.trial_dir)))
        mu_ev = run.capture(f"{step}/muster-events", lambda: _load_muster_all(spec.trial_dir, spec.verify_hmac_key))
        mu_ec = run.capture(
            f"{step}/muster-exit",
            lambda: any(
                muster_load.inspect_exit_code(spec.trial_dir / "seats" / s / "agent" / "exit-code.txt") is not None
                for s in spec.seats
            ),
        )
        ww_out: WwOlamOut | None = run.capture(f"{step}/worldwatch", lambda: load_ww_olam(spec))
    finally:
        _restore_exit_perms(spec.trial_dir, spec.seats)
    if ev_out is None or tg_arm is None or mu_items is None or mu_ev is None or mu_ec is None or ww_out is None:
        return {"status": "exception"}
    ev_trial, wlog, forensics, cda = ev_out
    if spec.torn_target == "result":
        run.require(
            step, "torn-result-flagged-all-engines",
            "result_json:invalid_json" in ev_trial.anomalies and not forensics.integrity.logs_complete
            and len(tg_arm.trials) == 0 and len(tg_arm.problems) == 1
            and len(mu_items) == 1 and isinstance(mu_items[0], MusterProblem)
            and ww_out.bundle.result_state == "unreadable" and not ww_out.validity["measured"],
        )
        return {"torn_result": True, "ev_anomalies": ev_trial.anomalies, "ww_reason": ww_out.validity["reason"]}
    run.require(step, "tidegauge-loaded-one-trial", len(tg_arm.trials) == 1 and not tg_arm.problems)
    if len(tg_arm.trials) != 1:
        return {"status": "missing_tg_trial"}
    tg_trial = tg_arm.trials[0]
    tg_faults = tg_health.trial_faults(tg_trial)
    _check_olam_roster_and_reward(run, step, spec, ev_trial, tg_trial, mu_items)
    _check_olam_cost_and_usage(run, step, spec, ev_trial, tg_trial)
    _check_olam_liveness(run, step, spec, ev_trial, tg_trial, tg_faults, mu_ec)
    _check_olam_chain_and_logs(run, step, spec, wlog, forensics, cda, mu_ev)
    check_ww_olam(run, step, spec, ev_trial, wlog, tg_trial, tg_faults, ww_out)
    return {
        "ecosystem": ev_trial.ecosystem, "roster": [m.member_id for m in ev_trial.members],
        "ww_seats": [s.seat for s in ww_out.bundle.seats],
        "tg_seats": list(tg_trial.seats), "reward": (ev_trial.rewards or {}).get("reward"),
        "cost": ev_trial.total_cost_usd, "ww_cost": ww_out.bundle.cost_usd,
        "cost_complete": ev_trial.cost_complete, "logs_complete": forensics.integrity.logs_complete,
        "ww_measured": ww_out.validity["measured"], "ww_reason": ww_out.validity["reason"],
        "ww_chain_ok": ww_out.chain_ok, "post_eop": forensics.collisions.post_end_of_play_events,
        "cda_guard": cda.guard_impact.model_dump(mode="json"),
    }


def _check_bespoke_reward_and_cost(
    run: SeedRun, step: str, spec: BespokeSpec, ev_trial: NormalizedMultiAgentTrial, tg_trial: TgTrial
) -> None:
    ev_roster, tg_roster, exp_slots = [m.member_id for m in ev_trial.members], list(tg_trial.seats), list(spec.slots)
    run.require(
        step, "bespoke-roster-parity",
        ev_trial.ecosystem == "bespoke_team" and ev_roster == tg_roster == exp_slots,
        f"ev={ev_roster} tg={tg_roster} exp={exp_slots}",
    )
    ev_rew = (ev_trial.rewards or {}).get("reward")
    run.require(
        step, "bespoke-reward-parity",
        _close_opt(ev_rew, tg_trial.reward) and _close_opt(ev_rew, spec.expected_reward),
        f"ev={ev_rew} tg={tg_trial.reward} exp={spec.expected_reward}",
    )
    run.require(
        step, "bespoke-reward-valid-parity",
        bool(ev_trial.reward_valid) == tg_trial.valid == (spec.expected_reward is not None),
        f"ev={ev_trial.reward_valid} tg={tg_trial.valid} exp={spec.expected_reward}",
    )
    ev_marks = {m.mark: m.reward for m in ev_trial.grade_marks if m.reward is not None}
    for mk_name, mk_val in spec.expected_marks.items():
        tg_mk = tg_trial.rewards.get(f"mark.{mk_name}")
        run.require(step, "bespoke-grade-mark-parity", _close_opt(ev_marks.get(mk_name), mk_val) and _close_opt(tg_mk, mk_val))
    run.require(
        step, "bespoke-cost-completeness-parity", ev_trial.cost_complete == (tg_trial.cost_usd is not None),
        f"backend={spec.cost_backend} kind={spec.cost_kind} ev_c={ev_trial.cost_complete} ev={ev_trial.total_cost_usd} tg={tg_trial.cost_usd}",
    )
    run.require(
        step, "bespoke-total-usd-parity",
        _close_opt(ev_trial.total_cost_usd, tg_trial.cost_usd) and _close_opt(ev_trial.total_cost_usd, spec.expected_cost_usd),
        f"backend={spec.cost_backend} ev={ev_trial.total_cost_usd} tg={tg_trial.cost_usd} exp={spec.expected_cost_usd}",
    )
    if spec.cost_kind in ("zero_explicit", "zero_no_model"):
        run.require(
            step, "bespoke-zero-cost-preserved",
            ev_trial.cost_complete and ev_trial.total_cost_usd == 0.0 and tg_trial.cost_usd == 0.0 and not tg_trial.partial_usage,
        )
    elif spec.cost_kind == "missing":
        run.require(
            step, "bespoke-missing-or-sub-cost-is-none",
            not ev_trial.cost_complete and ev_trial.total_cost_usd is None and tg_trial.cost_usd is None,
        )
    elif spec.cost_kind == "partial":
        run.require(
            step, "bespoke-partial-billing-detected",
            not ev_trial.cost_complete and ev_trial.total_cost_usd is None and tg_trial.cost_usd is None and "cost_usd" in tg_trial.partial_usage,
            f"backend={spec.cost_backend} tg_partial={tg_trial.partial_usage}",
        )


def _check_bespoke_liveness_and_guards(
    run: SeedRun, step: str, spec: BespokeSpec, ev_trial: NormalizedMultiAgentTrial,
    wlog: WorldEventLog, forensics: TrialForensicsReport, cda: TrialCdaReport, tg_trial: TgTrial,
) -> None:
    ev_err = any(m.exception_type is not None or m.lost for m in ev_trial.members)
    tg_err = bool(tg_trial.seat_exceptions)
    run.require(step, "bespoke-seat-error-parity", ev_err == tg_err == spec.has_seat_error)
    if "u2028_separators" in spec.faults and spec.torn_target not in ("board", "proxy_jsonl"):
        run.require(step, "bespoke-u2028-no-parse-errors", not wlog.parse_errors, str(wlog.parse_errors))
    if spec.torn_target != "board":
        run.require(
            step, "bespoke-post-close-late-action",
            (forensics.collisions.post_end_of_play_events > 0) == spec.has_post_close_action,
        )
        gi = cda.guard_impact
        run.require(
            step, "bespoke-guard-impact-exact",
            (gi.claim_locks_granted, gi.claim_rejections_saved_dups, gi.unread_blocks_count) == spec.guard_counts,
        )
    if spec.proxy_chain_state is not None and spec.torn_target != "proxy_jsonl":
        gi = cda.guard_impact
        run.require(
            step, "bespoke-proxy-chain-cda",
            gi.hash_chain_checked_trials == 1 and (gi.hash_chain_tampered_trials == 1) == (spec.proxy_chain_state == "tampered"),
        )


def evaluate_bespoke(run: SeedRun, spec: BespokeSpec) -> dict[str, Any]:
    run.trials += 1
    step = "bespoke"
    mu_res = run.capture(f"{step}/muster-rejects-bespoke", lambda: muster_load.load_trial(spec.trial_dir))
    ev_out = run.capture(f"{step}/evallab", lambda: _load_evallab_all(spec.trial_dir))
    tg_arm: TgArm | None = run.capture(
        f"{step}/tidegauge", lambda: (arm := tg_load.load_arm(spec.trial_dir), tg_audit.audit_arm(arm))[0]
    )
    ww_out: WwBespokeOut | None = run.capture(f"{step}/worldwatch", lambda: load_ww_bespoke(spec))
    if mu_res is None or ev_out is None or tg_arm is None or ww_out is None:
        return {"status": "exception"}
    run.require(step, "muster-rejects-bespoke-as-problem", isinstance(mu_res, MusterProblem))
    ev_trial, wlog, forensics, cda = ev_out
    if spec.torn_target == "result":
        run.require(
            step, "bespoke-torn-result-flagged",
            "result_json:invalid_json" in ev_trial.anomalies and not forensics.integrity.logs_complete
            and len(tg_arm.trials) == 0 and len(tg_arm.problems) == 1
            and ww_out.bundle.result_state == "unreadable" and not ww_out.validity["measured"],
        )
        return {"torn_result": True, "ev_anomalies": ev_trial.anomalies, "tg_problems": len(tg_arm.problems), "ww_reason": ww_out.validity["reason"]}
    run.require(step, "bespoke-tidegauge-loaded", len(tg_arm.trials) == 1 and not tg_arm.problems)
    if len(tg_arm.trials) != 1:
        return {"status": "missing_tg_trial"}
    tg_trial = tg_arm.trials[0]
    _check_bespoke_reward_and_cost(run, step, spec, ev_trial, tg_trial)
    _check_bespoke_liveness_and_guards(run, step, spec, ev_trial, wlog, forensics, cda, tg_trial)
    check_ww_bespoke(run, step, spec, ev_trial, wlog, forensics, tg_trial, ww_out)
    return {
        "ecosystem": ev_trial.ecosystem,
        "roster": [m.member_id for m in ev_trial.members], "tg_seats": list(tg_trial.seats),
        "ww_seats": [s.seat for s in ww_out.bundle.seats],
        "reward": (ev_trial.rewards or {}).get("reward"), "cost": ev_trial.total_cost_usd,
        "ww_cost": ww_out.bundle.cost_usd, "cost_complete": ev_trial.cost_complete,
        "logs_complete": forensics.integrity.logs_complete, "ww_measured": ww_out.validity["measured"],
        "post_eop": forensics.collisions.post_end_of_play_events,
        "cda_guard": cda.guard_impact.model_dump(mode="json"),
        "tg_exc": dict(sorted(tg_trial.seat_exceptions.items())), "tg_partial": list(tg_trial.partial_usage),
    }

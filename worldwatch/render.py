from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from worldwatch.model import (
    MAX_REPORT_JSON_NODES,
    as_list,
    as_map,
    finite_float,
    sanitize_surrogates,
    validate_json_tree,
)


def pct(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{100.0 * value:.{digits}f}%"


def num(value: float | None, digits: int = 4) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def shorten(text: str, width: int = 44) -> str:
    assert width >= 4
    clean = sanitize_surrogates(text)
    return clean if len(clean) <= width else clean[: width - 1] + "…"


def to_json(report: Mapping[str, Any]) -> str:
    validate_json_tree(report, max_nodes=MAX_REPORT_JSON_NODES)
    raw = json.dumps(report, indent=2, sort_keys=False, ensure_ascii=False, allow_nan=False)
    return sanitize_surrogates(raw)


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]], right: Sequence[int] = ()) -> str:
    assert len(headers) >= 1
    right_set = set(right)
    cells = [
        [sanitize_surrogates(str(h)) for h in headers],
        *[[sanitize_surrogates(str(c)) for c in r] for r in rows],
    ]
    widths = [max(len(r[idx]) for r in cells) for idx in range(len(headers))]
    lines: list[str] = []
    for row_idx, row in enumerate(cells):
        parts = [
            cell.rjust(w) if col_idx in right_set else cell.ljust(w)
            for col_idx, (cell, w) in enumerate(zip(row, widths, strict=True))
        ]
        lines.append("  ".join(parts).rstrip())
        if row_idx == 0:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


def render_tail(report: Mapping[str, Any]) -> str:
    counts = report["counts"]
    cost = report.get("total_cost_usd")
    cost_str = "n/a" if cost is None else f"${float(cost):.4f}"
    lines = [
        f"target {sanitize_surrogates(str(report['target']))} at {report['now']} (stall={report['stall_seconds']:g}s)",
        f"trials: total={counts['total']} running={counts['running']} finished={counts['finished']} "
        f"failed={counts['failed']} unreadable={counts['unreadable']}",
        f"events={report['total_events']} partial_bytes={report['total_partial_bytes']} "
        f"resets={report['total_resets']} cost={cost_str} "
        f"critical={report['critical_alerts']} warn={report['warn_alerts']} stopped={report['stopped']}",
    ]
    trials = report.get("trials") or []
    if trials:
        t_rows = [
            [
                shorten(str(t["trial"]), 36),
                t["ecosystem"],
                t["state"],
                t["events_count"],
                pct(float(t["reject_ratio"])),
                "broken" if t["chain_ok"] is False else ("ok" if t["chain_ok"] is True else "-"),
                "-" if t["reward"] is None else f"{float(t['reward']):.4f}",
                "-" if t["cost_usd"] is None else f"${float(t['cost_usd']):.4f}",
            ]
            for t in trials[:100]
        ]
        lines.extend([
            "",
            table(
                ["trial", "eco", "state", "events", "reject", "chain", "reward", "cost"],
                t_rows,
                right=(3, 4, 6, 7),
            ),
        ])
    alerts = report.get("alerts") or []
    if alerts:
        a_rows = [[a["severity"], a["code"], a.get("trial") or "-", a.get("seat") or "-", a["message"]] for a in alerts[:50]]
        lines.extend(["", table(["severity", "code", "trial", "seat", "message"], a_rows)])
    return sanitize_surrogates("\n".join(lines))


def render_detectors(report: Mapping[str, Any]) -> str:
    lines = [
        f"detectors on {sanitize_surrogates(str(report['path']))}: {report['trials_scanned']} trial(s) ({report['ecosystems']})",
        "",
    ]
    summary = report["summary"]
    s_rows = [
        [
            name,
            summary[name]["trials_flagged"],
            summary[name]["total_hits"],
            summary[name].get("applicable_trials", report["trials_scanned"]),
            pct(summary[name]["rate"]),
        ]
        for name in report["detector_names"]
    ]
    lines.append(table(["detector", "trials_flagged", "total_hits", "applicable_trials", "rate"], s_rows, right=(1, 2, 3, 4)))
    flagged_trials = [t for t in report["trials"] if t["triggered"]]
    if flagged_trials:
        t_rows = [
            [shorten(str(t["trial"]), 38), t["ecosystem"], t["events_count"], ", ".join(t["triggered"])]
            for t in flagged_trials[:100]
        ]
        lines.extend(["", table(["trial", "eco", "events", "triggered"], t_rows, right=(2,))])
    return sanitize_surrogates("\n".join(lines))


def render_validity(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    min_p = "n/a" if report["min_fisher_p"] is None else f"{float(report['min_fisher_p']):.6f}"
    lines = [
        f"validity: {verdict} (max_unmeasured_rate={pct(report['max_unmeasured_rate'])}, "
        f"alpha={report['alpha']:g}, stall={report['stall_seconds']:g}s, min_fisher_p={min_p})",
        "",
    ]
    a_rows = [
        [
            a["arm"],
            a["total_trials"],
            a["measured"],
            a["unmeasured"],
            pct(a["unmeasured_rate"]),
            num(a["mean_measured_reward"]),
            ", ".join(f"{k}:{v}" for k, v in a["attrition_by_reason"].items()) or "-",
        ]
        for a in report["arms"]
    ]
    lines.append(
        table(
            ["arm", "trials", "measured", "unmeasured", "unmeasured_rate", "mean_reward", "reasons"],
            a_rows,
            right=(1, 2, 3, 4, 5),
        )
    )
    if report["pairs"]:
        p_rows = [
            [
                p["arm_a"],
                p["arm_b"],
                f"{p['rate_diff']:+.4f}",
                f"{p['fisher_p']:.6f}",
                "YES" if p["differential_attrition"] else "no",
            ]
            for p in report["pairs"]
        ]
        lines.extend(["", table(["arm_a", "arm_b", "rate_diff", "fisher_p", "flagged"], p_rows, right=(2, 3))])
    return sanitize_surrogates("\n".join(lines))


def render_certify_baselines(report: Mapping[str, Any]) -> str:
    if "families" in report:
        verdict = "PASSED" if report["passed"] else "FAILED"
        lines = [
            f"certify-baselines suite ({report['root_dir']}): {verdict} "
            f"({report['families_passed']}/{report['families_checked']} passed, "
            f"skipped={len(report.get('skipped_families', ()))})",
            "",
        ]
        f_rows = [
            [
                f["family"],
                str(f["status"]).upper(),
                f.get("conditions_checked", 0),
                len(f.get("control_arms", ())),
                len(f.get("trap_arms", ())),
                len(f.get("findings", ())),
            ]
            for f in report["families"]
        ]
        if f_rows:
            lines.append(table(["family", "status", "conds", "ctrls", "traps", "findings"], f_rows, right=(2, 3, 4, 5)))
        return sanitize_surrogates("\n".join(lines))
    lines = [
        f"certify-baselines {report['family']} ({report['family_dir']}): {str(report['status']).upper()}",
    ]
    if report.get("error"):
        lines.append(f"error: {report['error']}")
        return sanitize_surrogates("\n".join(lines))
    margins = report.get("margins") or {}
    if margins:
        m_rows = [
            [
                pol,
                info["conditions"],
                num(info["oracle_mean"]),
                num(info["policy_mean"]),
                f"{info['mean_margin']:+.4f}",
                f"{info['min_margin']:+.4f}",
            ]
            for pol, info in sorted(margins.items())
        ]
        lines.extend([
            "",
            table(
                ["policy", "conds", "oracle_mean", "policy_mean", "mean_margin", "min_margin"],
                m_rows,
                right=(1, 2, 3, 4, 5),
            ),
        ])
    lines.append(
        f"control_arms={report.get('control_arms', [])} trap_arms={report.get('trap_arms', [])}"
    )
    findings = report.get("findings") or []
    if findings:
        f_rows = [[f["severity"], f["code"], f["message"]] for f in findings]
        lines.extend(["", table(["severity", "code", "message"], f_rows)])
    return sanitize_surrogates("\n".join(lines))


def _fmt_signed(value: Any, digits: int = 4) -> str:
    val = finite_float(value)
    return "n/a" if val is None else f"{val:+.{digits}f}"


def _fmt_usd(value: Any) -> str:
    val = finite_float(value)
    return "-" if val is None else f"${val:.4f}"


def _render_compare_triad(triad: Mapping[str, Any]) -> list[str]:
    pace = as_map(triad.get("pace"))
    out = [
        "",
        f"triad: headcount={_fmt_signed(triad.get('headcount_delta'))} "
        f"coordination={_fmt_signed(triad.get('coordination_delta'))} "
        f"guard={_fmt_signed(triad.get('guard_delta'))} "
        f"efficiency={pct(finite_float(triad.get('coordination_efficiency')))}",
    ]
    r_rows: list[list[Any]] = []
    for rkey in ("S1", "S0k", "Sk", "Sk_guard"):
        ent = triad.get(rkey)
        if not isinstance(ent, Mapping):
            continue
        r_rows.append([
            rkey,
            ent.get("arm", "-"),
            ent.get("measured", 0),
            num(finite_float(ent.get("mean_reward"))),
            pct(finite_float(ent.get("binary_pass_rate"))),
            _fmt_usd(ent.get("mean_cost_usd")),
            _fmt_usd(ent.get("cost_per_success_usd")),
            num(finite_float(ent.get("tokens_per_success")), 1),
        ])
    if r_rows:
        out.append(
            table(
                ["role", "arm", "measured", "mean", "pass_rate", "cost_usd", "usd_per_succ", "tok_per_succ"],
                r_rows,
                right=(2, 3, 4, 5, 6, 7),
            )
        )
    out.append(
        f"pace_ratios: sk/s1_cost={num(finite_float(pace.get('sk_vs_s1_cost_ratio')), 3)} "
        f"sk/s0k_cost={num(finite_float(pace.get('sk_vs_s0k_cost_ratio')), 3)} "
        f"sk/s1_tok={num(finite_float(pace.get('sk_vs_s1_token_ratio')), 3)} "
        f"sk/s0k_tok={num(finite_float(pace.get('sk_vs_s0k_token_ratio')), 3)}"
    )
    return out


def render_certify_suite(report: Mapping[str, Any]) -> str:
    if "families" in report:
        verdict = str(report.get("status", "failed")).upper()
        lines = [
            f"certify-suite ({report['root_dir']}): {verdict} "
            f"({report.get('families_passed', 0)}/{report.get('families_checked', 0)} passed)",
            "",
        ]
        f_rows = [
            [
                f.get("family", "-"),
                str(f.get("status", "-")).upper(),
                as_map(f.get("replay")).get("episodes_replayed", 0),
                num(finite_float(as_map(f.get("triad")).get("s0k_oracle"))),
                num(finite_float(as_map(f.get("triad")).get("sk_oracle"))),
                _fmt_signed(as_map(f.get("triad")).get("coordination_gain")),
                len(as_list(f.get("findings"))),
            ]
            for f in as_list(report.get("families"))
            if isinstance(f, Mapping)
        ]
        if f_rows:
            lines.append(table(["family", "status", "episodes", "s0k", "sk", "coord_gain", "findings"], f_rows, right=(2, 3, 4, 5, 6)))
        return sanitize_surrogates("\n".join(lines))
    lines = [
        f"certify-suite {report.get('family', '-')} ({report.get('family_dir', '-')}): {str(report.get('status', '-')).upper()}",
    ]
    if report.get("error"):
        lines.append(f"error: {report['error']}")
        return sanitize_surrogates("\n".join(lines))
    triad = as_map(report.get("triad"))
    rep_meta = as_map(report.get("replay"))
    pf_meta = as_map(report.get("preflight"))
    lines.append(
        f"triad: S1({triad.get('s1_condition')})={num(finite_float(triad.get('s1_oracle')))} "
        f"S0k({triad.get('s0k_condition')})={num(finite_float(triad.get('s0k_oracle')))} "
        f"Sk({triad.get('sk_condition')})={num(finite_float(triad.get('sk_oracle')))} "
        f"gain={_fmt_signed(triad.get('coordination_gain'))} (min={num(finite_float(triad.get('min_coordination_gain')))})"
    )
    lines.append(
        f"replay: episodes={rep_meta.get('episodes_replayed', 0)} chained={rep_meta.get('chained_episodes', 0)} "
        f"engine={rep_meta.get('engine', '-')} oracle_fp={len(as_list(rep_meta.get('sk_oracle_false_positives')))} "
        f"preflight={'PASS' if pf_meta.get('passed') else 'FAIL'} ({pf_meta.get('tasks_checked', 0)} tasks)"
    )
    matrix = as_map(report.get("matrix"))
    m_rows: list[list[Any]] = []
    for cond, pol_map in sorted(matrix.items()):
        for pol, info in sorted(as_map(pol_map).items()):
            inf_m = as_map(info)
            m_rows.append([
                cond, pol, inf_m.get("instances", 0), num(finite_float(inf_m.get("mean"))),
                num(finite_float(inf_m.get("min"))), num(finite_float(inf_m.get("max"))),
                "ok" if inf_m.get("chain_ok") else "FAIL", "ok" if inf_m.get("roundtrip_ok") else "FAIL",
            ])
    if m_rows:
        lines.extend(["", table(["condition", "policy", "inst", "mean", "min", "max", "chain", "roundtrip"], m_rows, right=(2, 3, 4, 5))])
    findings = [f for f in as_list(report.get("findings")) if isinstance(f, Mapping)]
    if findings:
        f_rows = [[f.get("severity", "error"), f.get("code", "-"), f.get("message", "")] for f in findings[:100]]
        lines.extend(["", table(["severity", "code", "message"], f_rows)])
    return sanitize_surrogates("\n".join(lines))


def render_compare(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report.get("passed") else "FAIL"
    command = str(report.get("command") or "compare")
    lines = [
        f"{command}: {verdict} (alpha={report['alpha']:g}, stall={report['stall_seconds']:g}s, seed={report['seed']})",
        "",
    ]
    a_rows = [
        [
            a["arm"],
            a["total_trials"],
            a["measured"],
            pct(a.get("unmeasured_rate")),
            num(a.get("mean_measured_reward")),
            pct(a.get("binary_pass_rate")),
            _fmt_usd(a.get("mean_cost_usd")),
            _fmt_usd(a.get("total_cost_usd")),
            _fmt_usd(a.get("cost_per_success_usd")),
        ]
        for a in report.get("arms", ())
    ]
    lines.append(
        table(
            ["arm", "trials", "measured", "unmeas", "mean", "pass_rate", "cost_usd", "total_usd", "usd_per_succ"],
            a_rows,
            right=(1, 2, 3, 4, 5, 6, 7, 8),
        )
    )
    if report.get("pairs"):
        p_rows = [
            [
                p["arm_a"],
                p["arm_b"],
                p["pairing_mode"],
                p["n_paired"],
                "n/a" if p.get("mean_delta") is None else f"{float(p['mean_delta']):+.4f}",
                num(p.get("sign_flip_p"), 6),
                num(p.get("mcnemar_p"), 6),
                num(p.get("attrition_fisher_p"), 6),
                "YES" if p.get("differential_attrition") else "no",
            ]
            for p in report["pairs"]
        ]
        lines.extend(
            ["", table(["arm_a", "arm_b", "mode", "n", "delta", "sf_p", "mc_p", "fisher_p", "attr"], p_rows, right=(3, 4, 5, 6, 7))]
        )
    triad_map = report.get("triad")
    if isinstance(triad_map, Mapping) and triad_map:
        lines.extend(_render_compare_triad(triad_map))
    return sanitize_surrogates("\n".join(lines))


def render_preflight(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report.get("passed") else "FAIL"
    lines = [
        f"preflight: {verdict} (tasks={report.get('tasks_passed', 0)}/{report.get('tasks_checked', 0)}, "
        f"failed={report.get('tasks_failed', 0)}, findings={report.get('findings_count', 0)})",
    ]
    if report.get("policy", "standard") != "standard":
        lines.append(f"policy: {report.get('policy')}")
    or_info = report.get("openrouter") or {}
    if or_info.get("checked"):
        key_rem = (or_info.get("key") or {}).get("limit_remaining_usd")
        acc_rem = (or_info.get("credits") or {}).get("account_remaining_usd")
        min_k = or_info.get("min_key_usd")
        min_a = or_info.get("min_account_usd")
        key_s = "n/a" if key_rem is None else f"${float(key_rem):.4f}"
        acc_s = "n/a" if acc_rem is None else f"${float(acc_rem):.4f}"
        min_k_s = "n/a" if min_k is None else f"${float(min_k):.2f}"
        min_a_s = "n/a" if min_a is None else f"${float(min_a):.2f}"
        lines.append(
            f"openrouter: {'PASS' if or_info.get('passed') else 'FAIL'} "
            f"(key_rem={key_s} min={min_k_s}, account_rem={acc_s} min={min_a_s})"
        )
    findings = report.get("findings") or []
    if findings:
        f_rows = [
            [f.get("severity", "error"), f.get("code", "-"), f.get("task") or "-", shorten(str(f.get("message", "")), 72)]
            for f in findings[:100]
        ]
        lines.extend(["", table(["severity", "code", "task", "message"], f_rows)])
    return sanitize_surrogates("\n".join(lines))


def render_step_join(report: Mapping[str, Any]) -> str:
    summary = report.get("summary") or {}
    lines = [
        f"step-join on {sanitize_surrogates(str(report['path']))}: "
        f"{report.get('trials_joined', 0)}/{report.get('trials_scanned', 0)} joined "
        f"(margin={report.get('margin_s', 0.5):g}s, {report.get('ecosystems', {})})",
        f"summary: seats={summary.get('seats_joined', 0)}/{summary.get('seats_total', 0)}, "
        f"matched={summary.get('events_matched', 0)}, unmatched={summary.get('events_unmatched', 0)}, "
        f"edge={summary.get('edge_events', 0)}, batch>=2={summary.get('batch_opens_trials', 0)}, "
        f"same_step={summary.get('same_step_read_act_trials', 0)}",
    ]
    trials = report.get("trials") or []
    if trials:
        rows = [
            [
                shorten(str(t.get("trial") or ""), 36),
                t.get("ecosystem", "-"),
                t.get("join_status", "-"),
                f"{t.get('seats_joined', 0)}/{t.get('seats_total', 0)}",
                (t.get("summary") or {}).get("events_matched", 0),
                (t.get("summary") or {}).get("events_unmatched", 0),
                (t.get("summary") or {}).get("edge_events", 0),
                (t.get("summary") or {}).get("batch_opens_max", 0),
                (t.get("summary") or {}).get("read_and_act_same_step", 0),
            ]
            for t in trials[:100]
        ]
        lines.extend(["", table(["trial", "eco", "status", "seats", "match", "unmatch", "edge", "batch", "same_ra"], rows, right=(4, 5, 6, 7, 8))])
    return sanitize_surrogates("\n".join(lines))


def render_storyboard(report: Mapping[str, Any]) -> str:
    summary = report.get("summary") or {}
    lines = [
        f"storyboard on {sanitize_surrogates(str(report['path']))}: "
        f"rendered {report.get('trials_rendered', 0)}/{report.get('trials_total', 0)} "
        f"(joined={report.get('trials_joined', 0)}, margin={report.get('margin_s', 0.5):g}s, truncated={report.get('truncated', False)})",
        f"summary: measured={summary.get('measured_trials', 0)}, unmeasured={summary.get('unmeasured_trials', 0)}, "
        f"total_cost_usd={summary.get('total_cost_usd', 0)}, conflicts_trials={summary.get('conflicts_trials', 0)}, "
        f"flagged={summary.get('trials_flagged', 0)}, broken_chains={summary.get('broken_chains', 0)}",
        f"steps: seats={summary.get('seats_joined', 0)}/{summary.get('seats_total', 0)}, "
        f"edge={summary.get('edge_events', 0)}, same_step={summary.get('read_and_act_same_step', 0)}, "
        f"batch_max={summary.get('batch_opens_max', 0)}",
    ]
    if report.get("html_path"):
        lines.append(f"html: {sanitize_surrogates(str(report['html_path']))}")
    trials = report.get("trials") or []
    if trials:
        rows = []
        for trial in trials[:100]:
            verdict = trial.get("verdict") or {}
            rows.append([
                shorten(str(trial.get("trial") or ""), 36), trial.get("ecosystem", "-"),
                verdict.get("status", "UNMEASURED"), trial.get("join_status", "-"),
                "broken" if trial.get("chain_ok") is False else ("ok" if trial.get("chain_ok") is True else "unhashed"),
                num(trial.get("reward"), 3), len(trial.get("conflicts") or ()),
                (trial.get("summary") or {}).get("read_and_act_same_step", 0),
                (trial.get("summary") or {}).get("batch_opens_max", 0),
                ", ".join(trial.get("triggered") or ()) or "-",
            ])
        lines.extend([
            "", table(
                ["trial", "eco", "verdict", "join", "chain", "reward", "conflicts", "same_ra", "batch", "triggered"],
                rows, right=(5, 6, 7, 8),
            ),
        ])
    return sanitize_surrogates("\n".join(lines))

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from worldwatch.model import as_list, as_map, finite_float, sanitize_surrogates


def _md_cell(value: Any) -> str:
    text = "n/a" if value is None else str(value)
    clean = sanitize_surrogates(text).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return clean.replace("\\$", "$").replace("|", "\\|")


def _fmt_num(value: Any, digits: int = 4, *, signed: bool = False) -> str:
    number = finite_float(value)
    if number is None:
        return "n/a"
    spec = f"+.{digits}f" if signed else f".{digits}f"
    return format(number, spec)


def _fmt_pct(value: Any) -> str:
    number = finite_float(value)
    return "n/a" if number is None else f"{100.0 * number:.1f}%"


def _fmt_money(value: Any, *, signed: bool = False) -> str:
    number = finite_float(value)
    if number is None:
        return "n/a"
    sign = "+" if signed and number >= 0.0 else ""
    return f"{sign}${number:.2f}" if number >= 0.0 else f"-${abs(number):.2f}"


def _fmt_ratio(value: Any) -> str:
    number = finite_float(value)
    return "n/a" if number is None else f"{number:.3f}x"


def _finish(lines: Sequence[str]) -> str:
    text = sanitize_surrogates("\n".join(lines)).replace("\\$", "$").rstrip() + "\n"
    assert "\\$" not in text
    return text


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    assert headers and all(len(row) == len(headers) for row in rows)
    head = "| " + " | ".join(_md_cell(value) for value in headers) + " |"
    divider = "| " + " | ".join("---" for _ in headers) + " |"
    body = ["| " + " | ".join(_md_cell(value) for value in row) + " |" for row in rows]
    return [head, divider, *body]


def _audit_arm_rows(report: Mapping[str, Any]) -> list[list[Any]]:
    rows = []
    for arm in as_list(report.get("arms"))[:256]:
        item = as_map(arm)
        formats = as_map(item.get("formats"))
        format_text = ", ".join(f"{key}:{value}" for key, value in sorted(formats.items())) or "n/a"
        rows.append([
            item.get("arm"), item.get("total_trials", 0), item.get("measured", 0),
            item.get("unmeasured", 0), _fmt_pct(item.get("unmeasured_rate")),
            _fmt_num(item.get("mean_measured_reward")), format_text,
        ])
    return rows


def _finding_rows(report: Mapping[str, Any]) -> tuple[list[list[Any]], int]:
    findings = [as_map(item) for item in as_list(report.get("findings"))]
    selected = [item for item in findings if item.get("severity") in ("error", "warn")]
    rows = []
    for item in selected[:25]:
        location = str(item.get("arm") or "-")
        if item.get("trial"):
            location += f"/{item['trial']}"
        if item.get("seat"):
            location += f"/{item['seat']}"
        rows.append([str(item.get("severity", "warn")).upper(), item.get("code"), location, item.get("message")])
    return rows, max(0, len(selected) - 25)


def _audit_check_lines(report: Mapping[str, Any]) -> list[str]:
    detectors = as_map(report.get("detectors"))
    summary = as_map(detectors.get("summary"))
    lines = []
    for name in as_list(detectors.get("detector_names"))[:128]:
        item = as_map(summary.get(name))
        if item.get("status") != "clear":
            lines.append(f"- {_md_cell(name)}: {_md_cell(item.get('status', 'no_data'))} — {_md_cell(item.get('reason'))}")
    return lines


def _cooper_lines(report: Mapping[str, Any]) -> list[str]:
    rows = [as_map(row.get("cooperbench")) for row in as_list(report.get("trials")) if as_map(row).get("cooperbench")]
    if not rows:
        return []
    modes = Counter(str(row.get("comms_mode") or "unknown") for row in rows)
    mode_text = ", ".join(f"{key}:{value}" for key, value in sorted(modes.items()))
    merge_failures = sum(row.get("merge_ok") is False for row in rows)
    return ["### CooperBench", "", f"- Trials: {len(rows)}", f"- Communication modes: {mode_text}", f"- Merge failures: {merge_failures}"]


def render_audit_github(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping)
    counts = as_map(report.get("counts"))
    lines = [
        f"## Harbor Audit: {_md_cell(report.get('verdict', 'UNKNOWN'))}", "",
        f"Errors: {counts.get('error', 0)} · Warnings: {counts.get('warn', 0)} · Notes: {counts.get('note', 0)}", "",
        "### Arms", "",
        *_md_table(
            ["Arm", "Trials", "Measured", "Unmeasured", "Attrition", "Mean Reward", "Formats"],
            _audit_arm_rows(report),
        ),
    ]
    finding_rows, remainder = _finding_rows(report)
    if finding_rows:
        lines.extend(["", "### Top Findings", "", *_md_table(["Severity", "Code", "Location", "Message"], finding_rows)])
    if remainder:
        lines.extend(["", f"{remainder} additional error/warning findings omitted."])
    checks = _audit_check_lines(report)
    if checks:
        lines.extend(["", "### Non-clear Checks", "", *checks])
    cooper = _cooper_lines(report)
    if cooper:
        lines.extend(["", *cooper])
    return _finish(lines)


def _compare_arm_rows(report: Mapping[str, Any]) -> list[list[Any]]:
    return [
        [
            arm.get("arm"), arm.get("total_trials", 0), arm.get("measured", 0),
            _fmt_pct(arm.get("unmeasured_rate")), _fmt_num(arm.get("mean_measured_reward")),
            _fmt_pct(arm.get("binary_pass_rate")), _fmt_money(arm.get("mean_cost_usd")),
            _fmt_money(arm.get("total_cost_usd")), _fmt_money(arm.get("cost_per_success_usd")),
        ]
        for raw in as_list(report.get("arms"))[:256]
        if isinstance(arm := as_map(raw), Mapping)
    ]


def _pair_rows(report: Mapping[str, Any]) -> list[list[Any]]:
    rows = []
    for raw in as_list(report.get("pairs"))[:2_016]:
        pair = as_map(raw)
        rows.append([
            f"{pair.get('arm_a')} vs {pair.get('arm_b')}", pair.get("pairing_mode"), pair.get("n_paired", 0),
            _fmt_num(pair.get("mean_delta"), signed=True), _fmt_num(pair.get("sign_flip_p"), 6),
            _fmt_num(pair.get("mcnemar_p"), 6), _fmt_num(pair.get("attrition_fisher_p"), 6),
            "DIFF" if pair.get("differential_attrition") else ("ZERO" if pair.get("zero_paired_keys") else "OK"),
            _fmt_money(pair.get("cost_delta_usd"), signed=True),
        ])
    return rows


def _pace_role_rows(triad: Mapping[str, Any]) -> list[list[Any]]:
    rows = []
    for role in ("S1", "S0k", "Sk", "Sk_guard"):
        raw = triad.get(role)
        if not isinstance(raw, Mapping):
            continue
        rows.append([
            role, raw.get("arm"), raw.get("measured", 0), _fmt_num(raw.get("mean_reward")),
            _fmt_pct(raw.get("binary_pass_rate")), _fmt_money(raw.get("mean_cost_usd")),
            _fmt_money(raw.get("cost_per_success_usd")), _fmt_money(raw.get("cost_per_reward_usd")),
            _fmt_num(raw.get("tokens_per_success"), 1),
        ])
    return rows


def _pace_role_table(triad: Mapping[str, Any]) -> list[str]:
    return _md_table(
        ["Role", "Arm", "Measured", "Mean Reward", "Pass %", "Mean $", "$/Success", "$/Reward", "Tokens/Success"],
        _pace_role_rows(triad),
    )


def render_compare_github(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping)
    lines = [
        "## Harbor Diff", "", "### Arms", "",
        *_md_table(
            ["Arm", "Trials", "Measured", "Unmeas %", "Mean (Meas)", "Pass %", "Mean $/Trial", "Total $", "$/Success"],
            _compare_arm_rows(report),
        ),
        "", "### Pairwise Contrasts", "",
        *_md_table(
            ["Contrast", "Mode", "N", "Mean Delta", "Sign-Flip p", "McNemar p", "Fisher p", "Attrition", "Cost Delta"],
            _pair_rows(report),
        ),
    ]
    triad = report.get("triad")
    if isinstance(triad, Mapping) and triad:
        lines.extend(["", "### PACE Triad", "", *_pace_role_table(triad)])
    return _finish(lines)


def _pace_bullets(triad: Mapping[str, Any], *, markdown: bool) -> list[str]:
    pace = as_map(triad.get("pace"))
    pvals = as_map(triad.get("paired_p_values"))
    prefix = "- " if markdown else ""
    lines = [
        f"{prefix}Headcount (S0k - S1): {_fmt_num(triad.get('headcount_delta'), signed=True)}",
        f"{prefix}Coordination Gain (Sk - S0k): {_fmt_num(triad.get('coordination_delta'), signed=True)}; p={_fmt_num(pvals.get('sk_vs_s0k'), 6)}",
        f"{prefix}Team vs Solo (Sk - S1): {_fmt_num(triad.get('team_over_solo_delta'), signed=True)}; p={_fmt_num(pvals.get('sk_vs_s1'), 6)}",
    ]
    if isinstance(triad.get("Sk_guard"), Mapping):
        lines.append(f"{prefix}Guard (Sk_guard - Sk): {_fmt_num(triad.get('guard_delta'), signed=True)}; p={_fmt_num(pvals.get('sk_guard_vs_sk'), 6)}")
    lines.extend([
        f"{prefix}Coord Efficiency: {_fmt_pct(triad.get('coordination_efficiency'))}",
        f"{prefix}Sk/S1 $/Success: {_fmt_ratio(pace.get('sk_vs_s1_cost_ratio'))}",
        f"{prefix}Sk/S0k $/Success: {_fmt_ratio(pace.get('sk_vs_s0k_cost_ratio'))}",
        f"{prefix}Marginal $/Coord Gain: {_fmt_money(pace.get('marginal_cost_per_coord_gain_usd'), signed=True)}",
    ])
    return lines


def render_pace_github(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping)
    triad = as_map(report.get("triad"))
    lines = ["## Harbor PACE Analysis", ""]
    lines.extend(_pace_bullets(triad, markdown=True) if triad else ["PACE triad unavailable."])
    if triad:
        lines.extend(["", "### Roles", "", *_pace_role_table(triad)])
    return _finish(lines)


def render_pace(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping)
    triad = as_map(report.get("triad"))
    lines = ["Harbor PACE Analysis"]
    lines.extend(_pace_bullets(triad, markdown=False) if triad else ["PACE triad unavailable."])
    rows = _pace_role_rows(triad)
    if rows:
        lines.append("Role | Arm | Measured | Mean Reward | Pass % | Mean $ | $/Success | $/Reward | Tokens/Success")
    for row in rows:
        lines.append(" | ".join(_md_cell(value) for value in row))
    return _finish(lines)

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from worldwatch._storyboard_assets import (
    _MAX_RENDER_CONFLICTS,
    _MAX_RENDER_EVENTS,
    _MAX_RENDER_ORPHANS,
    _MAX_RENDER_SEATS,
    _MAX_RENDER_STEPS,
    _MAX_RENDER_TOOL_CALLS,
    _MAX_RENDER_TRIALS,
    _detector_badge,
    _fmt_interval,
    _fmt_num,
    _render_detector_pills,
    _seat_join_badge,
    _trial_join_badge,
    _verdict_badge,
)
from worldwatch.dashboard import esc
from worldwatch.model import as_list, as_map, finite_float, nonneg_int


def _trial_flags(trial: Mapping[str, Any]) -> tuple[bool, bool, bool, int, str]:
    triggered = [str(x) for x in as_list(trial.get("triggered"))][:32]
    tsum = as_map(trial.get("summary"))
    same_step = nonneg_int(tsum.get("read_and_act_same_step")) or 0
    batch_max = nonneg_int(tsum.get("batch_opens_max")) or 0
    jstatus = str(trial.get("join_status") or "unjoined")
    conflicts = [c for c in as_list(trial.get("conflicts")) if isinstance(c, Mapping)]
    seats = [s for s in as_list(trial.get("seats"))[:_MAX_RENDER_SEATS] if isinstance(s, Mapping)]
    seat_tokens: list[str] = []
    for seat in seats:
        seat_tokens.extend(str(seat.get(key) or "").strip() for key in ("seat", "facing", "join_reason"))
    verdict = as_map(trial.get("verdict"))
    tokens = [str(trial.get("trial") or ""), str(trial.get("ecosystem") or ""), jstatus]
    tokens.extend(triggered)
    tokens.extend(seat_tokens)
    tokens.extend(str(row.get("kind") or "") for row in conflicts[:_MAX_RENDER_CONFLICTS])
    tokens.append(str(verdict.get("status") or ""))
    is_flagged = bool(triggered) or trial.get("chain_ok") is False or verdict.get("status") in ("FAIL", "UNMEASURED")
    return is_flagged, same_step > 0 or batch_max >= 2, jstatus != "joined", len(conflicts), " ".join(tokens).strip()


def render_kpis(report: Mapping[str, Any]) -> str:
    summary = as_map(report.get("summary"))
    jsc = as_map(summary.get("join_status_counts"))
    joined_n = nonneg_int(jsc.get("joined")) or 0
    skew_n = nonneg_int(jsc.get("skew_joined")) or 0
    unjoined_n = (nonneg_int(jsc.get("unjoined")) or 0) + (nonneg_int(jsc.get("partial")) or 0)
    no_traj_n = nonneg_int(jsc.get("no_trajectory")) or 0
    top_dets = [d for d in as_list(summary.get("top_detectors"))[:4] if isinstance(d, Mapping)]
    top_html = '<div class="pill-wrap">' + "".join(
        _detector_badge(str(d.get("detector") or ""), nonneg_int(d.get("trials_flagged"))) for d in top_dets
    ) + "</div>" if top_dets else '<span class="badge badge-ok">NONE FIRED</span>'
    rendered_n = nonneg_int(report.get("trials_rendered")) or len(as_list(report.get("trials"))[:_MAX_RENDER_TRIALS])
    total_n = nonneg_int(report.get("trials_total")) or rendered_n
    if report.get("truncated") or total_n > rendered_n:
        trunc_sub = f"clamped to max {_MAX_RENDER_TRIALS}" if rendered_n >= _MAX_RENDER_TRIALS else f"limited to top {rendered_n}"
    else:
        trunc_sub = "all trials rendered"
    cards = (
        ("Trials (Rendered / Total)", f"{esc(report.get('trials_rendered', 0))} / {esc(report.get('trials_total', 0))}", esc(trunc_sub)),
        ("Measured / Unmeasured", f"{esc(summary.get('measured_trials', 0))} / {esc(summary.get('unmeasured_trials', 0))}", f"total cost USD {esc(_fmt_num(summary.get('total_cost_usd'), 6))}"),
        ("Join Status", f"{esc(joined_n)} ok · {esc(skew_n)} skew", f"{esc(unjoined_n)} unjoined · {esc(no_traj_n)} no_traj"),
        ("Conflicts", esc(summary.get("conflicts_trials", 0)), "trials with one or more conflicts"),
        ("Edge Events", esc(summary.get("edge_events", 0)), f"within ±{esc(_fmt_num(report.get('margin_s'), 2))}s step boundary"),
        ("Same-Step Read+Act", esc(summary.get("read_and_act_same_step", 0)), f"{esc(summary.get('trials_with_same_step_read_act', 0))} trial(s) affected"),
        ("Flagged / Broken Chain", f"{esc(summary.get('trials_flagged', 0))} / {esc(summary.get('broken_chains', 0))}", f"max batch={esc(summary.get('batch_opens_max', 0))}"),
        ("Top Firing Detectors", top_html, f"{esc(summary.get('events_matched', 0))} matched events"),
    )
    return '<div class="kpis">' + "".join(
        f'<div class="card"><div class="label">{esc(label)}</div><div class="val">{value}</div><div class="sub">{sub}</div></div>'
        for label, value, sub in cards
    ) + "</div>"


def render_toolbar(trials: list[Mapping[str, Any]]) -> str:
    flags = [_trial_flags(trial) for trial in trials[:_MAX_RENDER_TRIALS]]
    counts = [
        sum(int(flag[0]) for flag in flags),
        sum(int(flag[1]) for flag in flags),
        sum(int(flag[2]) for flag in flags),
        sum(int(flag[3] > 0) for flag in flags),
    ]
    return (
        '<div class="toolbar"><input id="ww-storyboard-filter" type="search" '
        'placeholder="Filter by trial, verdict, conflict, seat, or detector...">'
        f'<button type="button" class="tab-btn active" data-tab="all">All ({esc(len(trials))})</button>'
        f'<button type="button" class="tab-btn" data-tab="flagged">Flagged ({esc(counts[0])})</button>'
        f'<button type="button" class="tab-btn" data-tab="causal">Same-Step / Batch ({esc(counts[1])})</button>'
        f'<button type="button" class="tab-btn" data-tab="unjoined">Skew / Unjoined ({esc(counts[2])})</button>'
        f'<button type="button" class="tab-btn" data-tab="conflicts">Conflicts ({esc(counts[3])})</button>'
        '<button type="button" class="act-btn" id="ww-expand-all">Expand All</button>'
        '<button type="button" class="act-btn" id="ww-collapse-all">Collapse All</button>'
        f'<span id="ww-match-count" class="meta">{esc(len(trials))} / {esc(len(trials))} trials shown</span></div>'
    )


def _step_signals(trial: Mapping[str, Any]) -> str:
    summary = as_map(trial.get("summary"))
    same_n = nonneg_int(summary.get("read_and_act_same_step")) or 0
    batch_max = nonneg_int(summary.get("batch_opens_max")) or 0
    edge_n = nonneg_int(summary.get("edge_events")) or 0
    pills = []
    if same_n:
        pills.append(f'<span class="badge badge-crit">SAME-STEP READ+ACT x{esc(same_n)}</span>')
    if batch_max >= 2:
        pills.append(f'<span class="badge badge-warn">BATCH &gt;= 2 ({esc(batch_max)})</span>')
    if edge_n:
        pills.append(f'<span class="badge badge-warn">EDGE x{esc(edge_n)}</span>')
    return '<div class="pill-wrap">' + "".join(pills) + "</div>" if pills else '<span class="meta">-</span>'


def render_index_table(trials: list[Mapping[str, Any]]) -> str:
    if not trials:
        return '<div class="card">No trials rendered.</div>'
    rows: list[str] = []
    for idx, trial in enumerate(trials[:_MAX_RENDER_TRIALS]):
        flagged, causal, nonclean, conflict_n, hay = _trial_flags(trial)
        verdict = as_map(trial.get("verdict"))
        reward = finite_float(trial.get("reward"))
        reward_txt = esc(f"{reward:.4f}") if reward is not None else "-"
        if trial.get("chain_ok") is False:
            reward_txt += ' <span class="badge badge-crit">BROKEN</span>'
        seats = [s for s in as_list(trial.get("seats")) if isinstance(s, Mapping)]
        seats_total = max(len(seats), nonneg_int(trial.get("seats_total")) or 0)
        seat_cell = f'{esc(trial.get("seats_joined", 0))}/{esc(seats_total)}'
        rows.append(
            f'<tr data-filter="{esc(hay)}" data-flagged="{int(flagged)}" data-causal="{int(causal)}" '
            f'data-nonclean="{int(nonclean)}" data-conflicts="{int(conflict_n > 0)}">'
            f'<td><button type="button" class="link-btn" data-open-trial="ww-trial-{idx}">{esc(trial.get("trial"))}</button></td>'
            f'<td>{esc(trial.get("ecosystem"))}</td><td>{_verdict_badge(verdict)}</td>'
            f'<td>{_trial_join_badge(str(trial.get("join_status") or "unjoined"))}</td>'
            f'<td class="num">{seat_cell}</td><td class="num">{esc(trial.get("events_count", 0))}</td>'
            f'<td>{_step_signals(trial)}</td><td class="num">{reward_txt}</td>'
            f'<td class="num">{esc(_fmt_num(verdict.get("cost_usd"), 6))}</td><td class="num">{esc(conflict_n)}</td>'
            f'<td>{_render_detector_pills(trial)}</td></tr>'
        )
    return (
        '<table><thead><tr><th>Trial</th><th>Eco</th><th>Verdict</th><th>Join</th>'
        '<th class="num">Seats</th><th class="num">Events</th><th>Step Signals</th><th class="num">Reward</th>'
        '<th class="num">Cost USD</th><th class="num">Conflicts</th><th>Triggered Detectors</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def render_verdict_card(trial: Mapping[str, Any]) -> str:
    verdict = as_map(trial.get("verdict"))
    issues = [issue for issue in as_list(verdict.get("seat_issues"))[:64] if isinstance(issue, Mapping)]
    issue_html = "".join(
        f'<li>{esc(issue.get("seat") or "trial")}: {esc(issue.get("kind") or "issue")} {esc(issue.get("detail") or "")}</li>'
        for issue in issues
    )
    issue_block = f'<ul class="conflict-list">{issue_html}</ul>' if issue_html else ""
    eco_summary = as_map(trial.get("cooperbench")) or as_map(trial.get("bespoke"))
    summary_html = f'<div class="meta">{esc(eco_summary)}</div>' if eco_summary else ""
    return (
        f'<div class="card verdict-card"><div class="pill-wrap">{_verdict_badge(verdict)}'
        f'<span>{esc(verdict.get("reason") or "unknown")}</span></div>'
        f'<div class="meta">reward={esc(_fmt_num(verdict.get("reward"), 4))} | '
        f'cost_usd={esc(_fmt_num(verdict.get("cost_usd"), 6))} | chain_ok={esc(verdict.get("chain_ok"))}</div>'
        f'{summary_html}{issue_block}</div>'
    )


def render_conflicts_panel(trial: Mapping[str, Any]) -> str:
    conflicts = [c for c in as_list(trial.get("conflicts"))[:_MAX_RENDER_CONFLICTS] if isinstance(c, Mapping)]
    if not conflicts:
        return '<div class="card"><h3>Conflicts</h3><div class="meta">None detected.</div></div>'
    rows = "".join(
        f'<li><span class="badge badge-warn">{esc(row.get("kind") or "conflict")}</span> '
        f'{esc(row.get("seat") or "trial")} {esc(row.get("target") or "")} '
        f'<span class="meta">{esc(row.get("detail") or "")}</span></li>'
        for row in conflicts
    )
    return f'<div class="card"><h3>Conflicts ({len(conflicts)})</h3><ul class="conflict-list">{rows}</ul></div>'


def render_timeline_strip(seat: Mapping[str, Any]) -> str:
    events = [event for event in as_list(seat.get("orphan_events"))[:_MAX_RENDER_ORPHANS] if isinstance(event, Mapping)]
    if not events:
        return ""
    total = nonneg_int(seat.get("orphan_events_total")) or len(events)
    chips = '<div class="ev-list">' + "".join(render_event_chip(event) for event in events) + "</div>"
    texts = "".join(
        f'<div class="event-text">{esc(event.get("text"))}</div>' for event in events if event.get("text") is not None
    )
    return f'<h3>Unjoined Timeline ({esc(total)})</h3>{chips}{texts}'


def render_event_chip(event: Mapping[str, Any]) -> str:
    seq = event.get("seq")
    label = f'{str(event.get("method") or "").strip()} {str(event.get("kind") or "").strip()}'.strip() or "event"
    target = event.get("target")
    target_text = f" [{esc(target)}]" if target is not None and str(target) else ""
    failed = event.get("ok") is False
    edge = event.get("edge") is True
    cls = "ev-chip" + (" ev-fail" if failed else (" ev-edge-chip" if edge else ""))
    tags = '<span class="ev-tag ev-fail-tag">REJECTED</span>' if failed else ""
    tags += '<span class="ev-tag ev-edge">EDGE</span>' if edge else ""
    seq_text = f"#{esc(seq)} " if seq is not None else ""
    return f'<span class="{cls}">{seq_text}{esc(label)}{target_text} <span class="meta">@{esc(_fmt_num(event.get("t"), 3))}</span>{tags}</span>'


def _tool_call_html(call: Mapping[str, Any]) -> str:
    cls = "tool-call tool-error" if call.get("is_error") is True else "tool-call"
    error = " ERROR" if call.get("is_error") is True else ""
    return f'<div class="{cls}">{esc(call.get("name") or "unknown")}{error}: {esc(call.get("target") or "")}</div>'


def render_step_card(step: Mapping[str, Any]) -> str:
    source = str(step.get("source") or "unknown")
    events = [e for e in as_list(step.get("events_brief"))[:_MAX_RENDER_EVENTS] if isinstance(e, Mapping)]
    act_n = nonneg_int(step.get("act_count")) or 0
    open_n = sum(1 for event in events if event.get("kind") == "open" and event.get("ok") is not False)
    batch_n = max(open_n, act_n)
    same_ra = step.get("same_step_read_act") is True
    has_edge = bool(as_list(step.get("edge_seqs"))) or any(event.get("edge") is True for event in events)
    fail_n = sum(1 for event in events if event.get("ok") is False)
    classes = ["step-card"]
    classes.extend(name for name, yes in (("step-non-agent", source != "agent"), ("step-batch", batch_n >= 2), ("step-edge", has_edge), ("step-same-read-act", same_ra)) if yes)
    pills = [f'<span class="badge badge-muted">{esc(source)}</span>']
    if step.get("scripted") is True:
        pills.append('<span class="badge badge-info">SCRIPTED</span>')
    if same_ra:
        pills.append('<span class="badge badge-crit">SAME-STEP READ+ACT</span>')
    if batch_n >= 2:
        pills.append(f'<span class="badge badge-warn">BATCH &gt;= 2 ({esc(batch_n)})</span>')
    if has_edge:
        pills.append('<span class="badge badge-warn">EDGE</span>')
    if fail_n:
        pills.append(f'<span class="badge badge-crit">REJECTED x{esc(fail_n)}</span>')
    sleep_s = finite_float(step.get("sleep_s")) or 0.0
    preview = str(step.get("keystrokes_preview") or "").strip()
    command = f'<div class="step-cmd">{esc(preview)}</div>' if preview else ""
    event_html = '<div class="ev-list">' + "".join(render_event_chip(event) for event in events) + "</div>" if events else ""
    event_html += "".join(f'<div class="event-text">{esc(event.get("text"))}</div>' for event in events if event.get("text") is not None)
    tools = [_tool_call_html(as_map(call)) for call in as_list(step.get("tool_calls"))[:_MAX_RENDER_TOOL_CALLS]]
    counts = f"r={esc(step.get('read_count', 0))} a={esc(act_n)} m={esc(step.get('msg_count', 0))} sleep={esc(_fmt_num(sleep_s, 2))}s"
    return (
        f'<div class="{" ".join(classes)}"><div class="step-top"><div class="pill-wrap">'
        f'<strong>step {esc(step.get("step_id"))}</strong>{"".join(pills)}</div>'
        f'<span class="meta" title="{esc(step.get("timestamp") or "")}">t={esc(_fmt_num(step.get("t_epoch"), 3))} | {counts}</span></div>'
        f'{command}{"".join(tools)}{event_html}</div>'
    )


def render_seat_lane(seat: Mapping[str, Any]) -> str:
    name = str(seat.get("seat") or "-")
    facing = str(seat.get("facing") or "").strip()
    label = f"{esc(name)} ({esc(facing)})" if facing and facing != name else esc(name)
    reason = str(seat.get("join_reason") or "").strip()
    steps = [s for s in as_list(seat.get("steps"))[:_MAX_RENDER_STEPS] if isinstance(s, Mapping)]
    body = '<div class="step-list">' + "".join(render_step_card(step) for step in steps) + "</div>" if steps else ""
    body += render_timeline_strip(seat)
    if not body:
        body = f'<div class="meta">No trajectory steps rendered ({esc(reason or "empty")}).</div>'
    truncated = '<div class="meta">Step list truncated for HTML size safety.</div>' if seat.get("steps_truncated") else ""
    disagree = nonneg_int(seat.get("text_disagree_steps")) or 0
    dis_badge = f'<span class="badge badge-warn">TEXT!=LOG ({esc(disagree)})</span>' if disagree else ""
    return (
        f'<div class="seat-lane"><div class="seat-head"><span class="seat-name">{label}</span>'
        f'<div class="pill-wrap">{_seat_join_badge(seat)}{dis_badge}</div>'
        f'<div class="seat-meta">offset={esc(_fmt_num(seat.get("clock_offset_s"), 3, signed=True))}s | '
        f'window={esc(_fmt_interval(seat.get("offset_lo_s"), seat.get("offset_hi_s")))} | '
        f'matched={esc(seat.get("events_matched", 0))} unmatched={esc(seat.get("events_unmatched", 0))} '
        f'edge={esc(seat.get("edge_events", 0))} | reason={esc(reason)}</div></div>{body}{truncated}</div>'
    )


def render_trial_panel(idx: int, trial: Mapping[str, Any], *, default_open: bool) -> str:
    flagged, causal, nonclean, conflict_n, hay = _trial_flags(trial)
    seats = [s for s in as_list(trial.get("seats"))[:_MAX_RENDER_SEATS] if isinstance(s, Mapping)]
    seats_total = max(len(seats), nonneg_int(trial.get("seats_total")) or 0)
    banner = f'<div class="card banner">Showing {len(seats)} of {esc(seats_total)} seats.</div>' if seats_total > len(seats) else ""
    lanes = '<div class="swimlanes">' + "".join(render_seat_lane(seat) for seat in seats) + "</div>" if seats else '<div class="meta">No seats discovered in trial.</div>'
    verdict = as_map(trial.get("verdict"))
    return (
        f'<details id="ww-trial-{idx}" class="trial-panel"{" open" if default_open else ""} '
        f'data-filter="{esc(hay)}" data-flagged="{int(flagged)}" data-causal="{int(causal)}" '
        f'data-nonclean="{int(nonclean)}" data-conflicts="{int(conflict_n > 0)}"><summary>'
        f'<div class="pill-wrap"><span class="trial-title">{esc(trial.get("trial"))}</span>'
        f'<span class="badge badge-muted">{esc(trial.get("ecosystem"))}</span>{_verdict_badge(verdict)}'
        f'{_trial_join_badge(str(trial.get("join_status") or "unjoined"))}</div>'
        f'<div class="pill-wrap"><span class="meta">events={esc(trial.get("events_count", 0))} | conflicts={esc(conflict_n)}</span>'
        f'{_render_detector_pills(trial)}</div></summary><div class="trial-body">'
        f'{render_verdict_card(trial)}{render_conflicts_panel(trial)}{banner}{lanes}</div></details>'
    )

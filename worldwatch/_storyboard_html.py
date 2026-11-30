from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from worldwatch._io import atomic_write_text
from worldwatch._storyboard_assets import (
    _CSP,
    _CSS,
    _JS,
    _MAX_HTML_TOTAL_STEPS,
    _MAX_RENDER_CONFLICTS,
    _MAX_RENDER_EVENTS,
    _MAX_RENDER_ORPHANS,
    _MAX_RENDER_SEATS,
    _MAX_RENDER_STEPS,
    _MAX_RENDER_TOOL_CALLS,
    _MAX_RENDER_TRIALS,
    _fmt_num,
)
from worldwatch._storyboard_sections import (
    render_index_table,
    render_kpis,
    render_toolbar,
    render_trial_panel,
)
from worldwatch.dashboard import esc, safe_json_for_html
from worldwatch.model import as_list, as_map, nonneg_int


def _compact_event(event: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: event.get(key)
        for key in ("seq", "kind", "method", "ok", "t", "edge", "target", "text", "role")
    }


def _compact_step_dict(step: Mapping[str, Any]) -> dict[str, Any]:
    brief = [
        _compact_event(event)
        for event in as_list(step.get("events_brief"))[:_MAX_RENDER_EVENTS]
        if isinstance(event, Mapping)
    ]
    return {
        "step_id": step.get("step_id"), "source": step.get("source"), "t_epoch": step.get("t_epoch"),
        "timestamp": step.get("timestamp"), "read_count": step.get("read_count", 0),
        "act_count": step.get("act_count", 0), "msg_count": step.get("msg_count", 0),
        "sleep_s": step.get("sleep_s", 0.0), "scripted": bool(step.get("scripted")),
        "same_step_read_act": bool(step.get("same_step_read_act")), "edge_seqs": list(as_list(step.get("edge_seqs"))[:32]),
        "keystrokes_preview": step.get("keystrokes_preview", ""), "events_brief": brief,
        "tool_calls": [dict(as_map(call)) for call in as_list(step.get("tool_calls"))[:_MAX_RENDER_TOOL_CALLS]],
    }


def _compact_seat(seat: Mapping[str, Any], step_cap: int) -> dict[str, Any]:
    return {
        "seat": seat.get("seat"), "facing": seat.get("facing"), "joined": bool(seat.get("joined")),
        "join_reason": seat.get("join_reason"), "trajectory_path": seat.get("trajectory_path"),
        "clock_offset_s": seat.get("clock_offset_s", 0.0), "offset_lo_s": seat.get("offset_lo_s"),
        "offset_hi_s": seat.get("offset_hi_s"), "zero_offset_ok": seat.get("zero_offset_ok"),
        "events_matched": seat.get("events_matched", 0), "events_unmatched": seat.get("events_unmatched", 0),
        "edge_events": seat.get("edge_events", 0), "text_disagree_steps": seat.get("text_disagree_steps", 0),
        "steps_truncated": bool(seat.get("steps_truncated")) or len(as_list(seat.get("steps"))) > step_cap,
        "steps": [_compact_step_dict(step) for step in as_list(seat.get("steps"))[:step_cap] if isinstance(step, Mapping)],
        "orphan_events_total": seat.get("orphan_events_total", 0),
        "orphan_events": [
            _compact_event(event) for event in as_list(seat.get("orphan_events"))[:_MAX_RENDER_ORPHANS]
            if isinstance(event, Mapping)
        ],
    }


def _compact_html_payload(report: Mapping[str, Any]) -> dict[str, Any]:
    trials = [t for t in as_list(report.get("trials"))[:_MAX_RENDER_TRIALS] if isinstance(t, Mapping)]
    total_seats = sum(min(_MAX_RENDER_SEATS, len(as_list(trial.get("seats")))) for trial in trials)
    step_cap = max(1, min(_MAX_RENDER_STEPS, _MAX_HTML_TOTAL_STEPS // max(1, total_seats)))
    compact_trials: list[dict[str, Any]] = []
    for trial in trials:
        raw_seats = [s for s in as_list(trial.get("seats")) if isinstance(s, Mapping)]
        seats = [_compact_seat(seat, step_cap) for seat in raw_seats[:_MAX_RENDER_SEATS]]
        seats_total = max(len(raw_seats), nonneg_int(trial.get("seats_total")) or 0)
        compact_trials.append({
            "trial": trial.get("trial"), "ecosystem": trial.get("ecosystem"),
            "events_count": trial.get("events_count", 0), "reward": trial.get("reward"),
            "chain_ok": trial.get("chain_ok"), "joined": bool(trial.get("joined")),
            "join_status": trial.get("join_status"), "seats_joined": trial.get("seats_joined", 0),
            "seats_total": seats_total, "seats_truncated": bool(trial.get("seats_truncated")) or seats_total > len(seats),
            "triggered": list(as_list(trial.get("triggered"))[:64]), "detectors": dict(as_map(trial.get("detectors"))),
            "severity_score": trial.get("severity_score", 0), "summary": dict(as_map(trial.get("summary"))),
            "verdict": dict(as_map(trial.get("verdict"))),
            "conflicts": [dict(as_map(row)) for row in as_list(trial.get("conflicts"))[:_MAX_RENDER_CONFLICTS]],
            "cooperbench": dict(as_map(trial.get("cooperbench"))), "bespoke": dict(as_map(trial.get("bespoke"))),
            "seats": seats,
        })
    return {
        "command": report.get("command", "storyboard"), "path": report.get("path", ""),
        "margin_s": report.get("margin_s", 0.5), "trials_total": report.get("trials_total", len(compact_trials)),
        "trials_rendered": len(compact_trials),
        "truncated": bool(report.get("truncated")) or len(as_list(report.get("trials"))) > len(compact_trials),
        "trials_joined": report.get("trials_joined", 0), "summary": dict(as_map(report.get("summary"))),
        "trials": compact_trials,
    }


def render_storyboard_html(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping)
    safe_blob = safe_json_for_html(_compact_html_payload(report))
    all_trials = [trial for trial in as_list(report.get("trials")) if isinstance(trial, Mapping)]
    trials = all_trials[:_MAX_RENDER_TRIALS]
    total = max(len(all_trials), nonneg_int(report.get("trials_total")) or 0)
    truncated = bool(report.get("truncated")) or total > len(trials)
    banner = (
        f'<div class="card banner">Showing {esc(len(trials))} of {esc(total)} trials '
        '(flagged, unjoined, and high-severity prioritized).</div>' if truncated else ""
    )
    panels = [render_trial_panel(index, trial, default_open=index < 2) for index, trial in enumerate(trials)]
    target = esc(report.get("path", ""))
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<title>Worldwatch Storyboard — {target}</title>\n<style>{_CSS}</style>\n</head>\n<body>\n'
        f'<header><div><h1>Worldwatch Causal Storyboard</h1><div class="meta">Target: {target}</div></div>'
        f'<div class="meta">Boundary Margin: ±{esc(_fmt_num(report.get("margin_s"), 3))}s | '
        f'Joined: {esc(report.get("trials_joined", 0))}/{esc(report.get("trials_total", 0))}</div></header>\n'
        f'{banner}{render_kpis(report)}\n{render_toolbar(trials)}\n<h2>Trial Index ({len(trials)})</h2>\n'
        f'{render_index_table(trials)}\n<h2>Seat Step Swimlanes ({len(trials)})</h2>\n{"".join(panels)}\n'
        f'<script id="worldwatch-storyboard-data" type="application/json">{safe_blob}</script>\n'
        f'<script>{_JS}</script>\n</body>\n</html>\n'
    )


def write_storyboard_html(path: Path, report: Mapping[str, Any]) -> None:
    atomic_write_text(Path(path), render_storyboard_html(report))

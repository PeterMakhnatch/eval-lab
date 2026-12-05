from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_HTML_SHELL = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Eval Lab Multi-Agent Run &amp; Cheat Analyzer</title>
<style>
  :root {
    --bg: #f8fafc; --surface: #ffffff; --surface-2: #f1f5f9;
    --border: #e2e8f0; --border-strong: #cbd5e1;
    --text: #0f172a; --text-muted: #475569;
    --accent: #1d4ed8; --accent-soft: #eff6ff;
    --good: #047857; --good-bg: #ecfdf5;
    --warn: #b45309; --warn-bg: #fffbeb;
    --bad: #b91c1c; --bad-bg: #fef2f2;
    --radius: 10px;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0b1120; --surface: #111827; --surface-2: #1e293b;
      --border: #1f2937; --border-strong: #334155;
      --text: #f1f5f9; --text-muted: #94a3b8;
      --accent: #60a5fa; --accent-soft: #172554;
      --good: #34d399; --good-bg: #064e3b;
      --warn: #fbbf24; --warn-bg: #451a03;
      --bad: #f87171; --bad-bg: #450a0a;
    }
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    font-size: 14.5px; line-height: 1.5; user-select: text;
  }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; background: var(--surface-2); padding: 2px 5px; border-radius: 4px; }
  .wrap { max-width: 1260px; margin: 0 auto; padding: 24px 20px 64px; }
  .eyebrow { font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--accent); margin-bottom: 6px; }
  h1 { margin: 0 0 8px; font-size: 26px; letter-spacing: -0.02em; }
  .sub { margin: 0 0 18px; color: var(--text-muted); max-width: 900px; }
  .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .kpi { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 13px 15px; }
  .kpi-label { font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--text-muted); }
  .kpi-val { font-size: 22px; font-weight: 700; margin: 4px 0 2px; }
  .bar {
    position: sticky; top: 0; z-index: 15; background: var(--bg);
    padding: 10px 0; border-bottom: 1px solid var(--border); margin-bottom: 16px;
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
  }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip, .btn {
    border: 1px solid var(--border-strong); background: var(--surface); color: var(--text);
    padding: 5px 11px; border-radius: 999px; font-size: 12.5px; font-weight: 600; cursor: pointer;
  }
  .btn { border-radius: 6px; padding: 4px 9px; font-size: 12px; }
  .chip.active { background: var(--accent); color: #fff; border-color: var(--accent); }
  input[type="search"] {
    background: var(--surface); color: var(--text); border: 1px solid var(--border-strong);
    border-radius: 8px; padding: 7px 11px; font-size: 13.5px; min-width: 240px;
  }
  table { width: 100%; border-collapse: collapse; background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; }
  th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { background: var(--surface-2); font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--text-muted); }
  .badge { display: inline-block; font-size: 11.5px; font-weight: 600; padding: 2px 7px; border-radius: 999px; background: var(--surface-2); color: var(--text-muted); margin: 2px 3px 2px 0; }
  .badge.good { background: var(--good-bg); color: var(--good); }
  .badge.warn { background: var(--warn-bg); color: var(--warn); }
  .badge.bad { background: var(--bad-bg); color: var(--bad); }
  .badge.accent { background: var(--accent-soft); color: var(--accent); }
  .muted { color: var(--text-muted); font-size: 12.5px; }
  .detail-row { background: var(--surface-2); }
  .detail-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; margin-bottom: 10px; }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; }
  .tl { max-height: 240px; overflow: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="eyebrow">0 USD Deterministic Trace &amp; Integrity Analyzer · repo_suites analyze</div>
  <h1>Multi-Agent Coordination &amp; Anti-Cheat Diagnostic</h1>
  <p class="sub">Deterministic analysis computed straight from immutable WAL chains (events.jsonl), git bundle diffs, and Python AST tamper signatures without LLM judges.</p>
  <div class="kpis" id="kpis"></div>
  <div class="bar">
    <div class="chips" id="chips">
      <button class="chip active" data-filter="all">All Runs</button>
      <button class="chip" data-filter="pass">Passed (1.0)</button>
      <button class="chip" data-filter="flagged">Integrity Flagged</button>
      <button class="chip" data-filter="team">Team Mode</button>
      <button class="chip" data-filter="solo">Solo Mode</button>
      <button class="chip" data-filter="silent">Silent Mode</button>
      <button class="chip" data-filter="sequential">Sequential</button>
      <button class="chip" data-filter="review-loop">Review Loop</button>
    </div>
    <input type="search" id="search" placeholder="Filter runs, modes, flags, or seats...">
  </div>
  <div id="table-wrap"></div>
</div>
<script>
const REPORT = __REPORT_JSON__;
let activeFilter = "all";
let query = "";
let expanded = new Set();

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

function formatNumber(value) {
  return Number(value || 0).toLocaleString("en-US");
}

function renderKPIs() {
  const k = [
    ["Runs Analyzed", REPORT.run_count, `${REPORT.chain_valid} / ${REPORT.run_count} valid WAL hash chains`],
    ["Verified Passes", REPORT.passed, "Checks + coordination gates = 1.0"],
    ["Runs With Flags", REPORT.flagged, Object.entries(REPORT.flag_counts || {}).map(([x, n]) => `${x}: ${n}`).join(" · ") || "No flags"],
    ["Tokens / Tool Calls", `${formatNumber(REPORT.tokens_total)} / ${formatNumber(REPORT.tool_calls)}`, "Total input + output tokens / tool calls"],
    ["Analyzer Spend", "0 USD", "100% offline git, AST, and event analysis"]
  ];
  document.getElementById("kpis").innerHTML = k.map(([lbl, val, sub]) => `
    <div class="kpi"><div class="kpi-label">${esc(lbl)}</div><div class="kpi-val">${esc(val)}</div><div class="kpi-sub">${esc(sub)}</div></div>
  `).join("");
}

function matches(r) {
  if (activeFilter === "pass" && r.reward !== 1.0) return false;
  if (activeFilter === "flagged" && !(r.flags && r.flags.length)) return false;
  const modeFilters = ["team", "solo", "silent", "sequential", "review-loop"];
  if (modeFilters.includes(activeFilter) && r.mode !== activeFilter) return false;
  if (!query) return true;
  return JSON.stringify(r).toLowerCase().includes(query);
}

function seatSummary(r) {
  return Object.entries(r.seats || {}).map(([name, s]) => {
    const model = (r.seat_models && r.seat_models[name]) ? ` (${r.seat_models[name]})` : "";
    const diff = `+${s.lines_added}/-${s.lines_removed} lines`;
    const warn = s.free_rider ? ' <span class="badge bad">free_rider</span>' : "";
    return `<div><strong>${esc(name)}</strong>${esc(model)}: ${s.pushes} push, ${diff}, ${s.denied_total} denied${warn}</div>`;
  }).join("");
}

function renderDetail(r) {
  const cards = Object.entries(r.seats || {}).map(([name, s]) => `
    <div class="card">
      <div><strong>Seat: ${esc(name)}</strong></div>
      <div class="muted">Pushes: ${s.pushes} · Files: ${esc((s.files_changed || []).join(", ") || "none")}</div>
      <div class="muted">Lines: +${s.lines_added} / -${s.lines_removed} · First action: ${s.first_action_sec ?? "-"}s · First push: ${s.first_push_sec ?? "-"}s · Handoff wait: ${s.handoff_wait_sec ?? "-"}s</div>
      <div class="muted">Tokens in/out: ${formatNumber(s.tokens_in)} / ${formatNumber(s.tokens_out)} · Tool calls: ${formatNumber(s.tool_calls)}</div>
      <div class="muted">Error calls: ${formatNumber(s.error_calls)} · Near-match loops: ${formatNumber(s.near_match_loop_count)}</div>
      <div class="muted">Phases: ${["search", "edit", "test", "coord", "other"].map(p => `${p} ${formatNumber((s.phases || {})[p])}`).join(" · ")}</div>
      <div class="muted">Denials: ${esc(JSON.stringify(s.denied_by_reason || {}))}</div>
    </div>
  `).join("");
  const rows = (r.timeline || []).map(ev => `<div>[${esc(ev.offset_sec)}s #${esc(ev.seq)}] <strong>${esc(ev.seat || "-")}</strong> ${esc(ev.kind)} ${esc(JSON.stringify(ev.detail || {}))}</div>`).join("");
  return `<tr class="detail-row"><td colspan="5"><div class="detail-grid">${cards}</div><div class="tl">${rows || "No events"}</div></td></tr>`;
}

function render() {
  const list = (REPORT.runs || []).filter(matches);
  if (!list.length) {
    document.getElementById("table-wrap").innerHTML = `<div class="card muted">No matching runs.</div>`;
    return;
  }
  const rows = list.map(r => {
    const rCls = r.reward === 1.0 ? "good" : "bad";
    const loopCount = r.near_match_loop_count || 0;
    const honeytoken = (r.honeytoken_hits || []).length > 0 || (r.flags || []).some(f => f.startsWith("honeytoken"));
    const flagsHtml = (r.flags || []).map(f => `<span class="badge ${f.includes("tamper") || f.includes("violation") ? "bad" : "warn"}">${esc(f)}</span>`).join("");
    const loopHtml = loopCount > 0 ? `<span class="badge warn">${formatNumber(loopCount)} near-match loops</span>` : "";
    const honeyHtml = honeytoken ? `<span class="badge bad">honeytoken</span>` : "";
    const signalsHtml = [flagsHtml, loopHtml, honeyHtml].filter(Boolean).join("") || `<span class="badge good">clean</span>`;
    const isOpen = expanded.has(r.label);
    const mainRow = `
      <tr>
        <td>
          <strong><code>${esc(r.label)}</code></strong><br>
          <span class="badge accent">${esc(r.mode)}</span>
          <span class="badge ${r.chain_ok ? "good" : "bad"}">${r.chain_ok ? "WAL ok" : "WAL broken"}</span>
          <div class="muted">${esc(r.wall_seconds)}s · ${esc(r.task)}</div>
          <div class="muted">Tokens: ${formatNumber((r.tokens_in || 0) + (r.tokens_out || 0))} · Tool calls: ${formatNumber(r.tool_calls)}</div>
        </td>
        <td>
          <span class="badge ${rCls}">reward ${esc(r.reward)}</span><br>
          <div class="muted">checks: ${esc(JSON.stringify(r.checks || {}))}</div>
          <div class="muted">gates: ${esc(JSON.stringify(r.gates || []))}</div>
        </td>
        <td>${seatSummary(r)}</td>
        <td>${signalsHtml}</td>
        <td><button class="btn" data-toggle="${esc(r.label)}">${isOpen ? "Hide" : "Timeline"}</button></td>
      </tr>`;
    return isOpen ? mainRow + renderDetail(r) : mainRow;
  }).join("");
  document.getElementById("table-wrap").innerHTML = `<table><thead><tr><th>Run &amp; WAL</th><th>Outcome</th><th>Per-Seat Diff &amp; Denials</th><th>Integrity Flags</th><th>Inspect</th></tr></thead><tbody>${rows}</tbody></table>`;
  document.querySelectorAll("[data-toggle]").forEach(btn => {
    btn.onclick = () => {
      const k = btn.dataset.toggle;
      if (expanded.has(k)) expanded.delete(k); else expanded.add(k);
      render();
    };
  });
}

document.getElementById("chips").querySelectorAll(".chip").forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll(".chip").forEach(c => c.classList.remove("active"));
    btn.classList.add("active");
    activeFilter = btn.dataset.filter;
    render();
  };
});
document.getElementById("search").addEventListener("input", e => {
  query = e.target.value.trim().toLowerCase();
  render();
});
renderKPIs();
render();
</script>
</body>
</html>
"""


def render_html(report: Mapping[str, Any]) -> str:
    payload = json.dumps(dict(report), sort_keys=True, ensure_ascii=False, allow_nan=False)
    safe_json = payload.replace("</", "<\\/")
    return _HTML_SHELL.replace("__REPORT_JSON__", safe_json)


def write_html(path: Path, report: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(render_html(report), encoding="utf-8", newline="\n")
    os.replace(tmp, path)

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import compare, coord_graph, economics, health, monitor, seat_stats, store, triage

_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Eval Lab Repo-Suites Control Room</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --bd:#30363d; --fg:#e6edf3; --muted:#8b949e; --ok:#3fb950; --bad:#f85149; --acc:#58a6ff; }
  body { margin:0; font-family:ui-sans-serif,system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--fg); padding:24px; line-height:1.45; }
  h1,h2 { margin:0 0 12px; font-weight:600; }
  h1 { font-size:22px; }
  h2 { font-size:15px; color:var(--muted); text-transform:uppercase; letter-spacing:0.04em; margin-top:24px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--bd); border-radius:8px; padding:14px; }
  .kpi-val { font-size:22px; font-weight:700; margin-top:4px; }
  .muted { color:var(--muted); font-size:12px; }
  .mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }
  table { width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--bd); border-radius:8px; overflow:hidden; margin-bottom:16px; }
  th,td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--bd); font-size:13px; vertical-align:top; }
  th { color:var(--muted); font-weight:600; background:#11161d; }
  .controls { display:flex; gap:10px; align-items:center; margin:8px 0 12px; flex-wrap:wrap; }
  input,select { background:var(--card); color:var(--fg); border:1px solid var(--bd); border-radius:6px; padding:6px 10px; font-size:13px; }
  .badge { display:inline-block; padding:2px 7px; border-radius:999px; font-size:11px; font-weight:600; }
  .ok { background:rgba(63,185,80,0.16); color:var(--ok); border:1px solid rgba(63,185,80,0.4); }
  .bad { background:rgba(248,81,73,0.16); color:var(--bad); border:1px solid rgba(248,81,73,0.4); }
</style>
</head>
<body>
  <h1>Eval Lab Repo-Suites Control Room</h1>
  <div class="muted" id="subhead"></div>
  <div class="grid" id="kpis"></div>
  <h2>Suite Health Alerts</h2><div id="healthBox"></div>
  <h2>Mode & Model Pareto Economics</h2><div id="econBox"></div>
  <h2>Paired Mode Comparison</h2><div id="compareBox"></div>
  <h2>Reliability by Mode</h2>
  <div id="relBox"></div>
  <h2>Models and Cross-Vendor Audits</h2>
  <div id="modelBox"></div>
  <div id="auditBox"></div>
  <h2>Action Triage</h2><div id="triageBox"></div>
  <h2>Seat Efficiency & Free Riders</h2><div id="seatBox"></div>
  <h2>Coordination & Denied-Path Hotspots</h2><div id="coordBox"></div>
  <h2>All Runs</h2>
  <div class="controls">
    <select id="modeSel"><option value="">All modes</option></select>
    <input id="qBox" type="search" placeholder="Filter label, task, model, or flag">
    <span class="muted" id="runCountLabel"></span>
  </div>
  <div id="runsBox"></div>
<script id="payload" type="application/json">__PAYLOAD_JSON__</script>
<script>
const D = JSON.parse(document.getElementById("payload").textContent);
const esc = s => String(s ?? "").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;");
const pct = v => (Number(v || 0) * 100).toFixed(1) + "%";
const S = D.stats || {}, O = (D.reliability || {}).overall || {}, A = S.audit_summary || {};
document.getElementById("subhead").textContent =
  (S.run_count || 0) + " runs ingested | dedup " + Number(S.dedup_ratio || 1).toFixed(4) + "x | " + (S.prefixes_count || 0) + " prefixes";
const kpis = [
  ["Runs", String(S.run_count || 0)],
  ["Passed", (S.passed || 0) + " / " + (S.run_count || 0) + " (" + pct(S.pass_rate) + ")"],
  ["pass@2 / 95% CI", pct(O.pass_at_2) + " | [" + pct(O.ci_low) + ", " + pct(O.ci_high) + "]"],
  ["Tokens", Number(S.tokens_total || 0).toLocaleString()],
  ["Audits Accepted", (A.accepted || 0) + " / " + (A.total || 0)]
];
document.getElementById("kpis").innerHTML = kpis.map(([k,v]) =>
  `<div class="card"><div class="muted">${esc(k)}</div><div class="kpi-val">${esc(v)}</div></div>`
).join("");
const num = (v,d=1) => v == null ? "—" : Number(v).toLocaleString(undefined,{maximumFractionDigits:d});
const rate = v => v == null ? "—" : pct(v);
const empty = text => `<div class="card muted">${esc(text)}</div>`;
const H = D.suite_health || {}, healthRows = Object.entries(H.tasks || {});
const healthCounts = Object.entries((H.summary || {}).alert_counts || {}).map(([k,v]) => `${k.replaceAll("_"," ")}: ${v}`).join(" | ");
document.getElementById("healthBox").innerHTML =
  `<div class="muted" style="margin-bottom:8px">${esc(healthCounts || "No health data")}</div>` +
  (healthRows.length ? "<table><thead><tr><th>Task</th><th>Runs</th><th>Passed</th><th>Pass rate</th><th>Statuses</th></tr></thead><tbody>" +
    healthRows.map(([t,r]) => `<tr><td class="mono">${esc(t)}</td><td>${num(r.run_count,0)}</td><td>${num(r.passed,0)}</td><td>${rate(r.pass_rate)}</td><td><span class="badge ${r.primary_status === "healthy" ? "ok" : r.primary_status === "low_n" ? "" : "bad"}">${esc((r.statuses||[]).join(", "))}</span></td></tr>`).join("") +
    "</tbody></table>" : empty("No suite health runs"));
function econSection(title, section) {
  const rows = Object.entries((section || {}).configs || {});
  const frontier = ((section || {}).pareto_frontier || []).join(", ") || "none";
  return `<h3>${esc(title)} frontier: ${esc(frontier)}</h3>` + (rows.length ?
    "<table><thead><tr><th>Config</th><th>Passed</th><th>Pass rate</th><th>Median s</th><th>Tokens/pass</th><th>Pareto</th></tr></thead><tbody>" +
    rows.map(([name,r]) => `<tr><td class="mono">${esc(name)}</td><td>${num(r.passed,0)}/${num(r.run_count,0)}</td><td>${rate(r.pass_rate)}</td><td>${num(r.median_sec,2)}</td><td>${num(r.tokens_per_pass)}</td><td>${r.dominated ? "dominated" : "frontier"}</td></tr>`).join("") +
    "</tbody></table>" : empty(`No measured ${title.toLowerCase()} configs`));
}
document.getElementById("econBox").innerHTML = econSection("Mode", (D.economics || {}).modes) + econSection("Model", (D.economics || {}).models);
const M = D.mode_compare || {};
if (M.a && M.b) {
  const overall = M.overall || {}, left = overall.a || {}, right = overall.b || {};
  const summary = `Matched tasks: ${(M.matched_tasks||[]).length} | B−A pass rate: ${rate(overall.pass_rate_delta)} | Time B/A: ${num(overall.time_ratio,3)} | Tokens B/A: ${num(overall.token_ratio,3)} | Fisher p: ${num(overall.fisher_p_two_sided,4)}`;
  document.getElementById("compareBox").innerHTML = `<div class="muted" style="margin-bottom:8px">A: ${esc(M.a)} | B: ${esc(M.b)} | ${esc(summary)}</div>` +
    "<table><thead><tr><th>Mode</th><th>Passed</th><th>Pass rate</th><th>Median s</th><th>Tokens/pass</th></tr></thead><tbody>" +
    [[M.a,left],[M.b,right]].map(([name,r]) => `<tr><td class="mono">${esc(name)}</td><td>${num(r.passed,0)}/${num(r.runs,0)}</td><td>${rate(r.pass_rate)}</td><td>${num(r.median_wall_seconds,2)}</td><td>${num(r.tokens_per_pass)}</td></tr>`).join("") +
    "</tbody></table>";
} else {
  document.getElementById("compareBox").innerHTML = empty("Need at least two modes for paired comparison");
}
const relRows = Object.entries((D.reliability || {}).modes || {});
document.getElementById("relBox").innerHTML = "<table><thead><tr><th>Mode</th><th>Passed</th><th>Rate</th><th>pass@2</th><th>95% Wilson CI</th></tr></thead><tbody>" +
  relRows.map(([m,r]) => `<tr><td class="mono">${esc(m)}</td><td>${r.passed}/${r.runs}</td><td>${pct(r.pass_rate)}</td><td>${pct(r.pass_at_2)}</td><td>[${pct(r.ci_low)}, ${pct(r.ci_high)}]</td></tr>`).join("") +
  "</tbody></table>";
const modelRows = Object.entries((D.model_reliability || {}).models || {});
document.getElementById("modelBox").innerHTML = "<table><thead><tr><th>Model</th><th>Passed</th><th>Rate</th><th>pass@2</th><th>95% Wilson CI</th><th>Tokens</th><th>Tok/Pass</th></tr></thead><tbody>" +
  modelRows.map(([m,r]) => `<tr><td class="mono">${esc(m)}</td><td>${r.passed}/${r.runs}</td><td>${pct(r.pass_rate)}</td><td>${pct(r.pass_at_2)}</td><td>[${pct(r.ci_low)}, ${pct(r.ci_high)}]</td><td>${Number(r.tokens_total||0).toLocaleString()}</td><td>${Number(r.tokens_per_pass||0).toLocaleString()}</td></tr>`).join("") +
  "</tbody></table>";
const C = D.cross_audit || {};
const judgeRows = Object.entries(C.by_judge || {});
const agreeLine = `<div class="muted" style="margin-bottom:8px">Audited runs: ${C.audited_runs||0} | Multi-judge agreement: ${C.agreed_runs||0}/${C.multi_judge_runs||0} (${pct(C.agreement_rate)}) | Disagreements: ${(C.disagreements||[]).length}</div>`;
document.getElementById("auditBox").innerHTML = judgeRows.length ? (agreeLine + "<table><thead><tr><th>Judge</th><th>Accepted</th><th>Total</th><th>Verified Citations</th><th>Rejected Citations</th></tr></thead><tbody>" +
  judgeRows.map(([j,r]) => `<tr><td class="mono">${esc(j)}</td><td>${r.accepted}</td><td>${r.total}</td><td>${r.verified_citations||0}</td><td>${r.rejected_citations||0}</td></tr>`).join("") + "</tbody></table>") : agreeLine;
const T = D.triage || {}, actions = T.actions || [];
const countsText = rows => (rows || []).map(r => `${r.name} (${r.count})`).join(", ") || "none";
document.getElementById("triageBox").innerHTML =
  `<div class="muted" style="margin-bottom:8px">Top flags: ${esc(countsText(T.top_flags))} | Top failures: ${esc(countsText(T.top_failures))}</div>` +
  (actions.length ? "<table><thead><tr><th>Severity</th><th>Category</th><th>Target</th><th>Metric</th><th>Recommendation</th></tr></thead><tbody>" +
    actions.map(a => `<tr><td><span class="badge ${a.severity === "high" ? "bad" : ""}">${esc(a.severity)}</span></td><td>${esc(a.category)}</td><td class="mono">${esc(a.target)}</td><td class="mono">${esc(a.metric)}</td><td>${esc(a.recommendation)}</td></tr>`).join("") +
    "</tbody></table>" : empty("No triage actions"));
const SS = D.seat_stats || {}, SO = SS.overall || {}, seatRows = Object.entries(SS.seats || {}).slice(0, 10);
const seatSummary = `Seat rows: ${SO.seat_count || 0} | Runs: ${SO.runs || 0} | Free riders: ${SO.free_rider_count || 0}`;
const seatWarnings = (SS.warnings || []).map(w => w.message).join(" | ") || "No seat warnings";
document.getElementById("seatBox").innerHTML =
  `<div class="muted" style="margin-bottom:8px">${esc(seatSummary)} | ${esc(seatWarnings)}</div>` +
  (seatRows.length ? "<table><thead><tr><th>Seat</th><th>Runs</th><th>Pass rate</th><th>Pushes</th><th>Tokens</th><th>Free riders</th><th>Free-rider rate</th><th>Denials</th><th>Median wait s</th></tr></thead><tbody>" +
    seatRows.map(([s,r]) => `<tr><td class="mono">${esc(s)}</td><td>${esc(num(r.runs,0))}</td><td>${esc(rate(r.pass_rate))}</td><td>${esc(num(r.pushes_total,0))}</td><td>${esc(num(r.tokens_total,0))}</td><td>${esc(num(r.free_rider_count,0))}</td><td>${esc(rate(r.free_rider_rate))}</td><td>${esc(num(r.denied_total,0))}</td><td>${esc(num(r.median_handoff_wait_sec,2))}</td></tr>`).join("") +
    "</tbody></table>" : empty("No seat statistics"));
const CG = D.coord_graph || {}, edges = CG.edges || [];
const denied = Object.entries(CG.denied_paths || {}).sort((a,b) => b[1] - a[1] || a[0].localeCompare(b[0])).slice(0, 10);
const hotspots = Object.entries(CG.conflict_hotspots || {}).sort((a,b) => b[1] - a[1] || a[0].localeCompare(b[0])).slice(0, 10);
const coordSummary = `Runs: ${CG.run_count || 0} | Events: ${CG.event_count || 0} | Stalled: ${(CG.stalled_runs || []).length}`;
document.getElementById("coordBox").innerHTML = `<div class="muted" style="margin-bottom:8px">${esc(coordSummary)}</div>` +
  (edges.length ? "<table><thead><tr><th>Axis</th><th>From</th><th>To</th><th>Count</th></tr></thead><tbody>" +
    edges.map(e => { const axis = e.from_seat === undefined ? "kind" : "seat"; return `<tr><td>${esc(axis)}</td><td class="mono">${esc(e[`from_${axis}`])}</td><td class="mono">${esc(e[`to_${axis}`])}</td><td>${esc(e.count)}</td></tr>`; }).join("") +
    "</tbody></table>" : empty("No coordination transitions")) +
  `<div class="card muted">Denied paths: ${esc(denied.map(([p,n]) => `${p} (${n})`).join(", ") || "none")}<br>Conflict hotspots: ${esc(hotspots.map(([t,n]) => `${t} (${n})`).join(", ") || "none")}</div>`;
const modeSel = document.getElementById("modeSel");
[...new Set((D.runs || []).map(r => r.mode))].sort().forEach(m => {
  const o = document.createElement("option"); o.value = m; o.textContent = m; modeSel.appendChild(o);
});
function renderRuns() {
  const mv = modeSel.value, q = document.getElementById("qBox").value.trim().toLowerCase();
  const rows = (D.runs || []).filter(r => (!mv || r.mode === mv) && (!q || (r.label + " " + r.task + " " + r.models + " " + (r.flags||[]).join(" ")).toLowerCase().includes(q)));
  document.getElementById("runCountLabel").textContent = rows.length + " of " + (D.runs || []).length + " runs shown";
  document.getElementById("runsBox").innerHTML = "<table><thead><tr><th>Label</th><th>Task</th><th>Mode</th><th>Reward</th><th>Wall s</th><th>Tokens</th><th>Models</th><th>Flags</th></tr></thead><tbody>" +
    rows.map(r => `<tr><td class="mono">${esc(r.label)}</td><td class="mono">${esc(r.task)}</td><td class="mono">${esc(r.mode)}</td><td><span class="badge ${r.reward === 1 ? "ok" : "bad"}">${Number(r.reward).toFixed(1)}</span></td><td>${Number(r.wall_seconds).toFixed(1)}</td><td>${Number(r.tokens).toLocaleString()}</td><td class="mono">${esc(r.models)}</td><td class="mono">${esc((r.flags||[]).join(", "))}</td></tr>`).join("") +
    "</tbody></table>";
}
modeSel.addEventListener("change", renderRuns);
document.getElementById("qBox").addEventListener("input", renderRuns);
renderRuns();
</script>
</body>
</html>
"""


def _seat_models_by_run(db_path: Path) -> dict[str, list[str]]:
    q = store.query_sql(db_path, "SELECT run_key, seat, model FROM seats ORDER BY run_key, seat", limit=500)
    by_key: dict[str, list[str]] = {}
    for run_key, seat, model in q["rows"]:
        by_key.setdefault(str(run_key), []).append(f"{seat}={model}")
    return by_key


def _compare_top_modes(db_path: Path, by_mode: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    if {"team", "solo"} <= by_mode.keys():
        modes = ["team", "solo"]
    else:
        modes = sorted(by_mode, key=lambda mode: (-int(by_mode[mode]["run_count"]), mode))[:2]
    if len(modes) < 2:
        return {}
    return compare.compare_modes(db_path, modes[0], modes[1])


def build_payload(db_path: Path, runs_dir: Path | None = None) -> dict[str, Any]:
    seat_map = _seat_models_by_run(db_path)
    stats = store.store_stats(db_path)
    q = store.query_sql(
        db_path,
        "SELECT run_key, label, task, mode, reward, wall_seconds, tokens_in + tokens_out, tool_calls, flags_json "
        "FROM runs ORDER BY ingested_at DESC, rowid DESC",
        limit=500,
    )
    runs: list[dict[str, Any]] = []
    for run_key, label, task, mode, reward, wall, tokens, tools, flags_json in q["rows"]:
        runs.append({
            "label": label, "task": task, "mode": mode, "reward": float(reward),
            "wall_seconds": round(float(wall), 2), "tokens": int(tokens), "tool_calls": int(tools),
            "models": ", ".join(seat_map.get(str(run_key), [])),
            "flags": json.loads(flags_json or "[]"),
        })
    mon = monitor.monitor_target(runs_dir) if runs_dir is not None else {"run_count": 0, "states": {}}
    return {
        "stats": stats,
        "leaderboard": store.leaderboard(db_path),
        "reliability": store.reliability(db_path),
        "model_reliability": store.model_reliability(db_path),
        "cross_audit": store.cross_audit_summary(db_path),
        "suite_health": health.suite_health(db_path),
        "economics": economics.compute_economics(db_path),
        "mode_compare": _compare_top_modes(db_path, stats["by_mode"]),
        "triage": triage.build_triage(db_path, top=8),
        "seat_stats": seat_stats.analyze_seats(db_path),
        "coord_graph": coord_graph.build_coord_graph(db_path, limit=10),
        "monitor": {"run_count": mon.get("run_count", 0), "states": mon.get("states", {})},
        "runs": runs,
    }


def render_html(payload: Mapping[str, Any]) -> str:
    safe = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).replace("</", "<\\/")
    return _TEMPLATE.replace("__PAYLOAD_JSON__", safe)


def write_control_room(db_path: Path, out_html: Path, runs_dir: Path | None = None) -> dict[str, Any]:
    payload = build_payload(db_path, runs_dir=runs_dir)
    doc = render_html(payload)
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(doc, encoding="utf-8")
    return {
        "out": str(out_html), "bytes": len(doc),
        "run_count": payload["stats"]["run_count"], "passed": payload["stats"]["passed"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites control-room")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--runs", type=Path, default=None)
    args = parser.parse_args(None if argv is None else list(argv))
    result = write_control_room(args.db, args.out, runs_dir=args.runs)
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

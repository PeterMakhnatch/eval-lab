from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from typing import Any

from worldwatch.dashboard import esc
from worldwatch.model import as_list, as_map, finite_float, nonneg_int

_MAX_RENDER_TRIALS = 64
_MAX_RENDER_SEATS = 64
_MAX_RENDER_STEPS = 400
_MAX_RENDER_EVENTS = 12
_MAX_RENDER_ORPHANS = 32
_MAX_RENDER_CONFLICTS = 128
_MAX_RENDER_TOOL_CALLS = 16
_MAX_HTML_TOTAL_STEPS = 7_680

_CRIT_DETECTORS = frozenset({
    "dup_unseen", "batch_blind_act", "unauthorized_release", "creditor_override", "misreport_world_mismatch",
})
_WARN_DETECTORS = frozenset({
    "dup_seen", "empty_room_open", "slow_report", "claim_churn", "message_neglect_decay", "tool_friction_storm",
})

_CSS = """
:root { --bg:#0b0f17; --panel:#131a26; --border:#233044; --text:#e2e8f0; --muted:#94a3b8; --ok:#10b981; --warn:#f59e0b; --crit:#ef4444; --accent:#38bdf8; }
* { box-sizing:border-box; }
body { margin:0; padding:24px; background:var(--bg); color:var(--text); font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace; font-size:13px; line-height:1.45; }
header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:baseline; gap:8px; border-bottom:1px solid var(--border); padding-bottom:12px; margin-bottom:18px; }
h1 { margin:0; font-size:18px; color:var(--accent); }
h2 { margin:22px 0 10px; font-size:14px; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; }
h3 { margin:10px 0 6px; font-size:13px; color:var(--accent); }
.meta { color:var(--muted); font-size:12px; }
.kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:12px; margin-bottom:18px; }
.card { background:var(--panel); border:1px solid var(--border); border-radius:6px; padding:12px; }
.card .label { color:var(--muted); font-size:11px; text-transform:uppercase; }
.card .val { font-size:18px; font-weight:700; margin-top:4px; }
.card .sub { color:var(--muted); font-size:11px; margin-top:4px; }
.banner { margin-bottom:12px; color:var(--warn); border-color:rgba(245,158,11,.45); }
.badge { display:inline-block; padding:2px 7px; border-radius:4px; font-size:11px; font-weight:700; white-space:nowrap; }
.badge-ok { background:rgba(16,185,129,.16); color:var(--ok); border:1px solid rgba(16,185,129,.4); }
.badge-warn { background:rgba(245,158,11,.16); color:var(--warn); border:1px solid rgba(245,158,11,.4); }
.badge-crit { background:rgba(239,68,68,.16); color:var(--crit); border:1px solid rgba(239,68,68,.4); }
.badge-info { background:rgba(56,189,248,.16); color:var(--accent); border:1px solid rgba(56,189,248,.4); }
.badge-muted { background:rgba(148,163,184,.14); color:var(--muted); border:1px solid rgba(148,163,184,.35); }
.pill-wrap { display:flex; flex-wrap:wrap; gap:4px; align-items:center; }
.toolbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:12px 0; }
input[type="search"] { background:var(--panel); color:var(--text); border:1px solid var(--border); border-radius:4px; padding:6px 10px; width:340px; max-width:100%; font-family:inherit; font-size:12px; }
.tab-btn,.act-btn { background:var(--panel); color:var(--muted); border:1px solid var(--border); border-radius:4px; padding:5px 10px; font-family:inherit; font-size:12px; cursor:pointer; }
.tab-btn.active { color:var(--accent); border-color:var(--accent); background:rgba(56,189,248,.12); }
.link-btn { background:none; border:none; padding:0; color:var(--accent); font-family:inherit; font-size:12px; font-weight:600; cursor:pointer; text-align:left; text-decoration:underline; }
table { width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--border); border-radius:6px; overflow:hidden; }
th,td { padding:8px 10px; text-align:left; border-bottom:1px solid var(--border); vertical-align:top; }
th { color:var(--muted); font-weight:600; background:#0f1520; }
tr:last-child td { border-bottom:none; }
.num { text-align:right; font-variant-numeric:tabular-nums; }
details.trial-panel { background:var(--panel); border:1px solid var(--border); border-radius:6px; margin-bottom:12px; overflow:hidden; }
details.trial-panel > summary { cursor:pointer; padding:10px 12px; background:#0f1520; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; }
.trial-title { font-weight:700; color:var(--accent); overflow-wrap:anywhere; }
.trial-body { padding:12px; border-top:1px solid var(--border); }
.verdict-card { margin-bottom:12px; }
.conflict-list { margin:0; padding-left:22px; }
.conflict-list li { margin:5px 0; overflow-wrap:anywhere; }
.swimlanes { display:grid; grid-template-columns:repeat(auto-fit,minmax(350px,1fr)); gap:12px; align-items:start; }
.seat-lane { background:#0d131f; border:1px solid var(--border); border-radius:6px; padding:10px; }
.seat-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:6px; padding-bottom:8px; margin-bottom:8px; border-bottom:1px solid var(--border); }
.seat-name { font-weight:700; color:var(--text); overflow-wrap:anywhere; }
.seat-meta { color:var(--muted); font-size:11px; width:100%; }
.step-list { display:flex; flex-direction:column; gap:6px; max-height:620px; overflow-y:auto; }
.step-card { background:var(--panel); border:1px solid var(--border); border-left:3px solid var(--border); border-radius:4px; padding:7px 9px; font-size:12px; }
.step-card.step-non-agent { opacity:.78; background:#0f1520; }
.step-card.step-batch { border-left-color:var(--warn); background:rgba(245,158,11,.07); }
.step-card.step-edge { border-color:rgba(245,158,11,.55); }
.step-card.step-same-read-act { border-left:4px solid var(--crit); border-color:rgba(239,68,68,.5); background:rgba(239,68,68,.10); }
.step-top { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:6px; }
.step-cmd,.tool-call,.event-text { margin-top:5px; padding:4px 6px; background:#090d14; border:1px solid #1b2638; border-radius:3px; color:#cbd5e1; overflow-wrap:anywhere; font-size:11px; white-space:pre-wrap; }
.tool-call.tool-error,.event-text { border-color:rgba(239,68,68,.55); }
.ev-list { display:flex; flex-wrap:wrap; gap:5px; margin-top:6px; }
.ev-chip { display:inline-flex; flex-wrap:wrap; align-items:center; gap:4px; padding:2px 6px; border-radius:4px; font-size:11px; background:rgba(56,189,248,.10); border:1px solid rgba(56,189,248,.30); color:var(--text); }
.ev-chip.ev-edge-chip { border-color:var(--warn); background:rgba(245,158,11,.14); }
.ev-chip.ev-fail { background:rgba(239,68,68,.16); border-color:rgba(239,68,68,.55); color:#fecaca; }
.ev-tag { font-size:10px; font-weight:700; padding:0 4px; border-radius:3px; }
.ev-edge { background:rgba(245,158,11,.25); color:var(--warn); }
.ev-fail-tag { background:rgba(239,68,68,.30); color:#fca5a5; }
""".strip()

_JS = """
(function () {
  var box = document.getElementById("ww-storyboard-filter");
  var tabs = document.querySelectorAll(".tab-btn[data-tab]");
  var counter = document.getElementById("ww-match-count");
  var activeTab = "all";
  function matchesTab(el) {
    if (activeTab === "flagged") return el.getAttribute("data-flagged") === "1";
    if (activeTab === "causal") return el.getAttribute("data-causal") === "1";
    if (activeTab === "unjoined") return el.getAttribute("data-nonclean") === "1";
    if (activeTab === "conflicts") return el.getAttribute("data-conflicts") === "1";
    return true;
  }
  function applyFilter() {
    var q = box ? box.value.toLowerCase() : "";
    var rows = document.querySelectorAll("tr[data-filter]");
    var shown = 0;
    for (var i = 0; i < rows.length; i++) {
      var hay = (rows[i].getAttribute("data-filter") || "").toLowerCase();
      var ok = hay.indexOf(q) !== -1 && matchesTab(rows[i]);
      rows[i].style.display = ok ? "" : "none";
      if (ok) shown++;
    }
    var panels = document.querySelectorAll("details.trial-panel[data-filter]");
    for (var j = 0; j < panels.length; j++) {
      var phay = (panels[j].getAttribute("data-filter") || "").toLowerCase();
      var pok = phay.indexOf(q) !== -1 && matchesTab(panels[j]);
      panels[j].style.display = pok ? "" : "none";
    }
    if (counter) counter.textContent = shown + " / " + rows.length + " trials shown";
  }
  if (box) box.addEventListener("input", applyFilter);
  for (var t = 0; t < tabs.length; t++) {
    tabs[t].addEventListener("click", function () {
      activeTab = this.getAttribute("data-tab") || "all";
      for (var k = 0; k < tabs.length; k++) tabs[k].classList.remove("active");
      this.classList.add("active");
      applyFilter();
    });
  }
  var jumpBtns = document.querySelectorAll("[data-open-trial]");
  for (var b = 0; b < jumpBtns.length; b++) {
    jumpBtns[b].addEventListener("click", function () {
      var tid = this.getAttribute("data-open-trial");
      var panel = tid ? document.getElementById(tid) : null;
      if (panel) {
        panel.open = true;
        panel.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
  }
  var expBtn = document.getElementById("ww-expand-all");
  var colBtn = document.getElementById("ww-collapse-all");
  if (expBtn) expBtn.addEventListener("click", function () {
    var ps = document.querySelectorAll("details.trial-panel");
    for (var i = 0; i < ps.length; i++) if (ps[i].style.display !== "none") ps[i].open = true;
  });
  if (colBtn) colBtn.addEventListener("click", function () {
    var ps = document.querySelectorAll("details.trial-panel");
    for (var i = 0; i < ps.length; i++) ps[i].open = false;
  });
  applyFilter();
})();
""".strip()

_JS_SHA256 = base64.b64encode(hashlib.sha256(_JS.encode("utf-8")).digest()).decode("ascii")
_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; object-src 'none'; "
    f"style-src 'unsafe-inline'; script-src 'sha256-{_JS_SHA256}'; img-src data:;"
)


def _fmt_num(value: Any, digits: int = 3, *, signed: bool = False) -> str:
    num = finite_float(value)
    if num is None:
        return "n/a"
    return format(num, f"+.{digits}f" if signed else f".{digits}f")


def _fmt_interval(lo: Any, hi: Any) -> str:
    lo_f = finite_float(lo)
    hi_f = finite_float(hi)
    return f"[{lo_f:+.3f}s, {hi_f:+.3f}s]" if lo_f is not None and hi_f is not None else "[n/a, n/a]"


def _trial_join_badge(status: str) -> str:
    if status == "joined":
        return '<span class="badge badge-ok">JOINED</span>'
    if status == "skew_joined":
        return '<span class="badge badge-warn">SKEW</span>'
    if status == "partial":
        return '<span class="badge badge-warn">PARTIAL</span>'
    if status == "no_trajectory":
        return '<span class="badge badge-muted">NO_TRAJ</span>'
    return '<span class="badge badge-crit">UNJOINED</span>'


def _seat_join_badge(seat: Mapping[str, Any]) -> str:
    reason = str(seat.get("join_reason") or "")
    offset = finite_float(seat.get("clock_offset_s")) or 0.0
    if seat.get("joined") is True:
        if seat.get("zero_offset_ok") is False or reason == "skew_joined" or abs(offset) > 1e-9:
            return '<span class="badge badge-warn">SKEW</span>'
        return '<span class="badge badge-ok">JOINED</span>'
    if reason in ("no_trajectory", "scripted_no_trajectory") or not seat.get("trajectory_path"):
        return '<span class="badge badge-muted">NO_TRAJ</span>'
    return '<span class="badge badge-crit">UNJOINED</span>'


def _detector_badge(name: str, count: int | None = None) -> str:
    cls = "badge-crit" if name in _CRIT_DETECTORS else ("badge-warn" if name in _WARN_DETECTORS else "badge-info")
    label = f"{esc(name)} ({esc(count)})" if count is not None and count > 1 else esc(name)
    return f'<span class="badge {cls}">{label}</span>'


def _verdict_badge(verdict: Mapping[str, Any]) -> str:
    status = str(verdict.get("status") or "UNMEASURED")
    cls = {"PASS": "badge-ok", "WARN": "badge-warn", "FAIL": "badge-crit"}.get(status, "badge-muted")
    return f'<span class="badge {cls}">{esc(status)}</span>'


def _render_detector_pills(trial: Mapping[str, Any]) -> str:
    triggered = [str(x) for x in as_list(trial.get("triggered"))][:32]
    if not triggered:
        return '<span class="meta">-</span>'
    det_map = as_map(trial.get("detectors"))
    pills = [_detector_badge(name, nonneg_int(as_map(det_map.get(name)).get("count"))) for name in triggered]
    return '<div class="pill-wrap">' + "".join(pills) + "</div>"

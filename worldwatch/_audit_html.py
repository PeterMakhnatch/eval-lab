from __future__ import annotations

import base64
import hashlib
import html
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from worldwatch._io import atomic_write_text
from worldwatch.model import MAX_REPORT_JSON_NODES, canonical_json, sanitize_surrogates

_CSS = """
:root { color-scheme: dark; --bg:#0b0f17; --panel:#131a26; --line:#29374b; --text:#e5edf7; --muted:#9aabc0; --ok:#34d399; --warn:#fbbf24; --error:#fb7185; --accent:#60a5fa; }
* { box-sizing:border-box; }
body { margin:0; padding:24px; background:var(--bg); color:var(--text); font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; }
header { display:flex; justify-content:space-between; gap:16px; align-items:end; border-bottom:1px solid var(--line); padding-bottom:16px; }
h1 { margin:0; font-size:22px; } h2 { font-size:15px; color:var(--accent); } p { margin:6px 0; }
.badge { display:inline-block; padding:3px 9px; border:1px solid currentColor; border-radius:5px; font-weight:700; }
.PASS { color:var(--ok); } .WARN { color:var(--warn); } .FAIL, .error { color:var(--error); } .warn { color:var(--warn); } .note { color:var(--muted); }
.toolbar { display:flex; flex-wrap:wrap; gap:8px; margin:16px 0; }
button, input, select { background:var(--panel); color:var(--text); border:1px solid var(--line); border-radius:5px; padding:8px 10px; font:inherit; }
button { cursor:pointer; } button[aria-selected="true"] { border-color:var(--accent); color:var(--accent); }
input { min-width:300px; flex:1; }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px; }
.card, details, table { background:var(--panel); border:1px solid var(--line); border-radius:6px; padding:10px; margin:8px 0; }
.card b { display:block; font-size:20px; } .muted { color:var(--muted); }
table { border-collapse:collapse; width:100%; padding:0; overflow:auto; display:block; }
th, td { text-align:left; vertical-align:top; border-bottom:1px solid var(--line); padding:7px 9px; white-space:nowrap; }
th { color:var(--muted); } summary { cursor:pointer; color:var(--accent); }
pre { white-space:pre-wrap; overflow-wrap:anywhere; color:var(--muted); max-height:420px; overflow:auto; }
.empty { color:var(--muted); padding:16px; }
""".strip()

_JS = """
(function () {
  "use strict";
  var report = JSON.parse(document.getElementById("harbor-audit-data").textContent);
  var active = "overview";
  var query = "";
  var severity = "all";
  var panels = {
    overview: document.getElementById("panel-overview"),
    runs: document.getElementById("panel-runs"),
    trials: document.getElementById("panel-trials"),
    checks: document.getElementById("panel-checks")
  };
  function el(tag, text, className) {
    var item = document.createElement(tag);
    if (text !== undefined && text !== null) item.textContent = String(text);
    if (className) item.className = className;
    return item;
  }
  function clear(item) {
    while (item.firstChild) item.removeChild(item.firstChild);
  }
  function json(value) {
    return JSON.stringify(value, null, 2);
  }
  function details(parent, label, value) {
    var item = el("details");
    item.appendChild(el("summary", label));
    item.appendChild(el("pre", json(value)));
    parent.appendChild(item);
    return item;
  }
  function cards(parent, entries) {
    var wrap = el("div", null, "cards");
    entries.forEach(function (entry) {
      var card = el("div", null, "card");
      card.appendChild(el("span", entry[0], "muted"));
      card.appendChild(el("b", entry[1]));
      wrap.appendChild(card);
    });
    parent.appendChild(wrap);
  }
  function table(parent, headers, rows) {
    var tbl = el("table");
    var head = el("thead");
    var hr = el("tr");
    headers.forEach(function (text) { hr.appendChild(el("th", text)); });
    head.appendChild(hr);
    tbl.appendChild(head);
    var body = el("tbody");
    rows.forEach(function (values) {
      var tr = el("tr");
      values.forEach(function (value) { tr.appendChild(el("td", value === null ? "n/a" : value)); });
      body.appendChild(tr);
    });
    tbl.appendChild(body);
    parent.appendChild(tbl);
  }
  function matches(value) {
    return !query || json(value).toLowerCase().indexOf(query) !== -1;
  }
  function findingVisible(item) {
    return (severity === "all" || item.severity === severity) && matches(item);
  }
  function renderFinding(parent, item) {
    var place = item.arm + (item.trial ? "/" + item.trial : "") + (item.seat ? "/" + item.seat : "");
    var box = details(parent, item.severity.toUpperCase() + " " + item.code + " — " + place, null);
    clear(box);
    box.appendChild(el("summary", item.severity.toUpperCase() + " " + item.code + " — " + place, item.severity));
    box.appendChild(el("p", item.message));
    box.appendChild(el("p", "Fix: " + item.fix));
    box.appendChild(el("pre", "Evidence\\n" + json(item.evidence) + "\\nDetail\\n" + json(item.detail)));
  }
  function renderOverview(parent) {
    var c = report.coverage;
    var measured = report.arms.reduce(function (n, arm) { return n + arm.measured; }, 0);
    var unmeasured = report.arms.reduce(function (n, arm) { return n + arm.unmeasured; }, 0);
    cards(parent, [
      ["Verdict", report.verdict], ["Measured", measured], ["Unmeasured", unmeasured],
      ["Events recognized", c.events_recognized + "/" + c.events_total],
      ["Seats joined", c.seats_joined + "/" + c.seats_total],
      ["Cost known", c.trajectory_cost_known], ["Low coverage", c.low_coverage_warning]
    ]);
    parent.appendChild(el("h2", "Score-Trust and Actionable Findings"));
    var found = report.findings.filter(findingVisible);
    found.forEach(function (item) { renderFinding(parent, item); });
    if (!found.length) parent.appendChild(el("p", "No findings match the filters.", "empty"));
  }
  function renderRuns(parent) {
    parent.appendChild(el("h2", "Runs"));
    table(parent, ["Arm", "Trials", "Measured", "Unmeasured", "Rate", "Mean", "Formats"], report.arms.map(function (arm) {
      return [arm.arm, arm.total_trials, arm.measured, arm.unmeasured, arm.unmeasured_rate, arm.mean_measured_reward, json(arm.formats)];
    }));
    report.arms.filter(matches).forEach(function (arm) { details(parent, "Arm " + arm.arm, arm); });
    parent.appendChild(el("h2", "Attrition"));
    table(parent, ["Arm A", "Arm B", "Rate difference", "Fisher p", "Differential"], report.validity.pairs.map(function (pair) {
      return [pair.arm_a, pair.arm_b, pair.rate_diff, pair.fisher_p, pair.differential_attrition];
    }));
  }
  function renderTrials(parent) {
    var trials = report.trials.filter(matches);
    trials.forEach(function (trial) {
      var label = trial.arm + "/" + trial.trial + " — " + trial.format + " — " + (trial.measured ? "measured" : trial.reason);
      var box = details(parent, label, null);
      clear(box);
      box.appendChild(el("summary", label));
      box.appendChild(el("p", "Reward: " + trial.reward + " · Events: " + trial.events_recognized + "/" + trial.events_total));
      details(box, "Trial and validity", trial.validity);
      (trial.seats || []).forEach(function (seat) { details(box, "Seat " + seat.seat, seat); });
      if (trial.step_join) details(box, "Step join", trial.step_join);
      if (trial.cooperbench) details(box, "CooperBench", trial.cooperbench);
      if (trial.triggered.length) details(box, "Triggered detectors", trial.detectors);
    });
    if (!trials.length) parent.appendChild(el("p", "No trials match the search.", "empty"));
  }
  function renderChecks(parent) {
    parent.appendChild(el("h2", "Checks"));
    var names = report.detectors.detector_names;
    var rows = names.map(function (name) {
      var item = report.detectors.summary[name];
      return [name, item.pack, item.status, item.applicable_trials, item.trials_flagged, item.total_hits, item.rate, item.reason];
    });
    table(parent, ["Check", "Pack", "Status", "Applicable", "Flagged", "Hits", "Rate", "Reason"], rows);
    parent.appendChild(el("h2", "CooperBench and non-clear findings"));
    report.findings.filter(function (item) {
      return findingVisible(item) && (item.category === "cooperbench" || item.severity !== "note");
    }).forEach(function (item) { renderFinding(parent, item); });
  }
  function render() {
    Object.keys(panels).forEach(function (key) {
      panels[key].hidden = key !== active;
      clear(panels[key]);
    });
    var buttons = document.querySelectorAll("[data-tab]");
    for (var i = 0; i < buttons.length; i++) buttons[i].setAttribute("aria-selected", buttons[i].getAttribute("data-tab") === active);
    if (active === "overview") renderOverview(panels[active]);
    if (active === "runs") renderRuns(panels[active]);
    if (active === "trials") renderTrials(panels[active]);
    if (active === "checks") renderChecks(panels[active]);
  }
  var buttons = document.querySelectorAll("[data-tab]");
  for (var i = 0; i < buttons.length; i++) {
    buttons[i].addEventListener("click", function (event) {
      active = event.currentTarget.getAttribute("data-tab");
      render();
    });
  }
  document.getElementById("audit-search").addEventListener("input", function (event) {
    query = event.currentTarget.value.toLowerCase();
    render();
  });
  document.getElementById("audit-severity").addEventListener("change", function (event) {
    severity = event.currentTarget.value;
    render();
  });
  document.getElementById("audit-verdict").textContent = report.verdict;
  document.getElementById("audit-verdict").className = "badge " + report.verdict;
  render();
})();
""".strip()

_JS_SHA256 = base64.b64encode(hashlib.sha256(_JS.encode("utf-8")).digest()).decode("ascii")
_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; object-src 'none'; "
    "frame-ancestors 'none'; style-src 'unsafe-inline'; "
    f"script-src 'sha256-{_JS_SHA256}'; img-src data:;"
)


def safe_json_for_html(payload: Mapping[str, Any]) -> str:
    assert isinstance(payload, Mapping)
    encoded = canonical_json(payload, ensure_ascii=False, max_nodes=MAX_REPORT_JSON_NODES)
    clean = sanitize_surrogates(encoded)
    return (
        clean.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_audit_html(report: Mapping[str, Any]) -> str:
    assert report.get("schema_version") == "harbor-audit/v1"
    blob = safe_json_for_html(report)
    verdict = html.escape(str(report.get("verdict", "FAIL")), quote=True)
    tabs = (
        '<button type="button" data-tab="overview" aria-selected="true">Overview &amp; Score-Trust</button>'
        '<button type="button" data-tab="runs" aria-selected="false">Runs &amp; Attrition</button>'
        '<button type="button" data-tab="trials" aria-selected="false">Trials Matrix</button>'
        '<button type="button" data-tab="checks" aria-selected="false">Checks &amp; CooperBench</button>'
    )
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Harbor Audit — {verdict}</title><style>{_CSS}</style></head><body>"
        '<header><div><h1>Harbor Audit</h1><p class="muted">Offline integrity, comparability, health, and behavior report</p></div>'
        f'<span id="audit-verdict" class="badge {verdict}">{verdict}</span></header>'
        f'<nav class="toolbar" aria-label="Audit views">{tabs}</nav>'
        '<div class="toolbar"><input id="audit-search" type="search" placeholder="Search findings, runs, and trials" aria-label="Search">'
        '<select id="audit-severity" aria-label="Severity filter"><option value="all">All severities</option>'
        '<option value="error">Errors</option><option value="warn">Warnings</option><option value="note">Notes</option></select></div>'
        '<main><section id="panel-overview"></section><section id="panel-runs" hidden></section>'
        '<section id="panel-trials" hidden></section><section id="panel-checks" hidden></section></main>'
        f'<script id="harbor-audit-data" type="application/json">{blob}</script>'
        f"<script>{_JS}</script></body></html>\n"
    )


def write_audit_html(path: Path, report: Mapping[str, Any]) -> None:
    assert isinstance(path, Path)
    target = path.parent.resolve() / path.name
    atomic_write_text(target, render_audit_html(report))

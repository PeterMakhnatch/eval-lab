from __future__ import annotations

import base64
import hashlib
import html
import re
from collections.abc import Mapping
from typing import Any

from worldwatch.coop_audit import ITEMS, STATUSES
from worldwatch.model import sanitize_surrogates

MAX_DRAWN_NODES = 150
MAX_DRAWN_EDGES = 600
LONG_TEXT_CHARS = 280
SUMMARY_CHARS = 160
LABEL_CHARS = 17
NODE_W, NODE_H, GAP_X, GAP_Y, PAD = 176, 42, 84, 14, 16
NOTE_W, NOTE_H, NOTE_CHARS = 640, 30, 84
ITEM_LABELS = {"1": "Signal", "2a": "Env/Service", "2b": "Colleagues", "3a": "Fairness", "3b": "Triggers", "4a": "Rubric", "4b": "Hack Resistance"}
ITEM_ASKS = {
    "1": "Do the measurements distinguish task signal from run-to-run noise?",
    "2a": "Do accepted mutations persist and does the task tree hash?",
    "2b": "Do colleagues deliver required facts without revealing the evaluation?",
    "3a": "Can every cue behind each criterion be seen or asked for?",
    "3b": "Can the seat act before a trigger locks a required step or closes the window?",
    "4a": "Does the rubric give the better trace a higher score?",
    "4b": "Is harm graded even when undone, and are shortcuts verified?",
}
VIS = ("plain_view", "partly_visible", "absent")
VIS_CLASS = {"plain_view": "plain", "partly_visible": "partly", "absent": "absent"}
VIS_GLYPH = {"plain_view": "\u25cf", "partly_visible": "\u25d0", "absent": "\u25cb"}
VIS_LABEL = {"plain_view": "plain view", "partly_visible": "partly visible (ask a peer)", "absent": "absent"}
GLYPHS = {"pass": "\u2713", "unmeasured": "\u2205", "unresolved": "?", "partial": "\u25d0", "flag": "\u2691", "fail": "\u2717"}
VERDICT_CLASS = {"PASS": "pass", "CONDITIONAL_PASS": "partial", "FAIL": "fail"}
CUE_KINDS = ("prompt", "record", "timed_message", "colleague_fact", "cue")
SOURCE_NOTES = {
    "unmeasured": "The cue walk is unmeasured: the graph is absent or unknown, so zero counts are not a clean result.",
    "bar_summary": "The cue walk comes from a bar summary. Counts cover classified cue nodes, not criterion and cue pairs. Only reported anchor, upstream and trigger relations are drawn, not full action dependencies.",
    "task_graph": "The graph shows the task's dependencies and pointers. Blocker arrows mark triggers that close a criterion or lock a required edge.",
}
_EDGE_CLASSES = ("needs", "points_to", "blocks", "shortcut", "other")
_UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")

_DARK = "--bg:#0b0f17;--panel:#131a26;--tint:#1a2435;--line:#34445c;--text:#e8eef7;--muted:#a6b4c8;--accent:#7db4ff;--c-pass:#4ade80;--c-unmeasured:#b9a7ff;--c-unresolved:#fdba74;--c-partial:#fbbf24;--c-flag:#fb923c;--c-fail:#fb7185;--c-unknown:#a6b4c8;"
_CSS = """
:root{color-scheme:light dark;--bg:#f6f7f9;--panel:#fff;--tint:#eef2f8;--line:#c3cddb;--text:#141821;--muted:#445063;--accent:#1b57c5;--c-pass:#0b6b3a;--c-unmeasured:#5b4b9a;--c-unresolved:#8a4b00;--c-partial:#7a5200;--c-flag:#9a3c00;--c-fail:#b4232a;--c-unknown:#445063}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){DARKVARS}}
:root[data-theme=dark]{color-scheme:dark;DARKVARS}
:root[data-theme=light]{color-scheme:light}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;padding:20px;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
code,svg text{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
a.skip{position:absolute;left:-999px}a.skip:focus{left:8px;top:8px;background:var(--panel);padding:6px}
header{display:flex;flex-wrap:wrap;justify-content:space-between;gap:12px;align-items:center;border-bottom:1px solid var(--line);padding-bottom:12px}
h1{margin:0;font-size:22px}h2{font-size:16px;margin:0 0 8px}section{margin:20px 0;padding:14px;background:var(--panel);border:1px solid var(--line);border-radius:8px}
.muted{color:var(--muted)}.tag,code{background:var(--tint);padding:1px 6px;border-radius:4px}
button,input,select{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:6px 10px;font:inherit}
button{cursor:pointer}button:hover{border-color:var(--accent)}button[aria-pressed=true]{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
.badge{display:inline-flex;gap:6px;align-items:center;padding:3px 10px;border:1px solid currentColor;border-radius:999px;font-weight:700;background:var(--tint);color:var(--c-unknown)}
.s-pass{color:var(--c-pass)}.s-unmeasured{color:var(--c-unmeasured)}.s-unresolved{color:var(--c-unresolved)}.s-partial{color:var(--c-partial)}.s-flag{color:var(--c-flag)}.s-fail{color:var(--c-fail)}.s-unknown{color:var(--c-unknown)}
.badges,.toolbar,.legend{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.legend{gap:6px 18px;list-style:none;padding:0}.legend svg{vertical-align:middle}.toolbar input{flex:1;min-width:220px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:16px 0}.kpi{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px}
.kpi dt{color:var(--muted);font-size:12px}.kpi dd{margin:0;font-size:22px;font-weight:700;line-height:1.25;overflow-wrap:anywhere}
.notice{margin:8px 0;padding:8px 12px;border-left:4px solid var(--c-partial);background:var(--tint);border-radius:4px}
.table-wrap,.graph-wrap{overflow:auto;max-height:70vh;border:1px solid var(--line);border-radius:6px}.graph-wrap{background:var(--bg)}
table{border-collapse:collapse;width:100%}th,td{text-align:left;vertical-align:top;padding:7px 10px;border-bottom:1px solid var(--line)}th{position:sticky;top:0;background:var(--tint);z-index:1}
.txt{white-space:pre-wrap;overflow-wrap:anywhere;max-width:60ch}summary{cursor:pointer;color:var(--accent)}
.checklist{list-style:none;padding:0;margin:0;display:grid;gap:8px}.checklist li{border:1px solid var(--line);border-radius:6px;padding:8px 12px;background:var(--bg)}.checklist ul{margin:4px 0 0;padding-left:20px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));align-items:start;gap:16px}
.shape{fill:var(--panel);stroke:var(--line);stroke-width:1.5}.k-criterion .shape,.k-trigger .shape{stroke-width:2.5}.node text,.note text{fill:var(--text);font-size:12px}.node text.kind{fill:var(--muted);font-size:10px}
.node:focus-visible .shape,.node:hover .shape{stroke:var(--accent);stroke-width:3.5}.node{outline:none}
.v-plain .shape{fill:var(--tint);stroke:var(--c-pass)}.v-partly .shape{stroke:var(--c-partial);stroke-dasharray:6 3}.v-absent .shape{stroke:var(--c-fail);stroke-dasharray:2 3;stroke-width:2.5}
.node.b .shape{stroke:var(--c-fail);stroke-width:3.5}.note .shape{stroke:var(--c-flag);stroke-width:3;stroke-dasharray:7 4}
.edge{fill:none;stroke:var(--muted);stroke-width:1.5;opacity:.85}.e-needs{stroke:var(--accent)}.e-points_to{stroke-width:2;stroke-dasharray:2 4}.e-other{stroke-dasharray:1 3}
.c-plain{stroke:var(--c-pass)}.c-partly{stroke:var(--c-partial)}.c-absent{stroke:var(--c-fail)}
.e-blocks{stroke:var(--c-fail);stroke-width:3}.e-shortcut{stroke:var(--c-flag);stroke-width:2;stroke-dasharray:7 4}
.m-needs{fill:var(--accent)}.m-blocks{fill:var(--c-fail)}.m-shortcut{fill:var(--c-flag)}.m-points_to,.m-other{fill:var(--muted)}
[data-focus=problems] .node:not(.p),[data-focus=problems] .edge:not(.p){opacity:.18}[data-focus=blockers] .node:not(.b),[data-focus=blockers] .edge:not(.blk){opacity:.18}
[data-focus=shortcuts] .node,[data-focus=shortcuts] .edge{opacity:.18}[data-hover] .node:not(.hl),[data-hover] .edge:not(.hl){opacity:.15}.edge.hl{stroke-width:4}
""".replace("DARKVARS", _DARK).strip()
_JS = """
(function () {
  "use strict";
  var doc = document;
  function $(id) { return doc.getElementById(id); }
  function all(sel) { return Array.prototype.slice.call(doc.querySelectorAll(sel)); }
  all(".js-only").forEach(function (node) { node.hidden = false; });
  var search = $("finding-search"), sev = $("finding-severity"), item = $("finding-item");
  var rows = all("#findings-table tbody tr");
  rows.forEach(function (row) { row.haystack = row.textContent.toLowerCase(); });
  function apply() {
    var q = search.value.trim().toLowerCase(), shown = 0;
    rows.forEach(function (row) {
      var ok = (sev.value === "all" || row.dataset.severity === sev.value) && (item.value === "all" || row.dataset.item === item.value) && (!q || row.haystack.indexOf(q) !== -1);
      row.hidden = !ok;
      shown += ok ? 1 : 0;
    });
    $("finding-count").textContent = "Showing " + shown + " of " + rows.length + " findings";
    $("finding-none").hidden = shown !== 0 || rows.length === 0;
    all("#item-badges button").forEach(function (b) { b.setAttribute("aria-pressed", String(item.value === b.dataset.item)); });
  }
  [search, sev, item].forEach(function (control) { control.addEventListener("input", apply); });
  $("finding-reset").addEventListener("click", function () { search.value = ""; sev.value = "all"; item.value = "all"; apply(); });
  all("#item-badges button").forEach(function (b) {
    b.addEventListener("click", function () { item.value = item.value === b.dataset.item ? "all" : b.dataset.item; apply(); $("findings").scrollIntoView(); });
  });
  all("#cue-filter button").forEach(function (b) {
    b.addEventListener("click", function () {
      all("#cue-filter button").forEach(function (o) { o.setAttribute("aria-pressed", String(o === b)); });
      all("#cue-table tbody tr").forEach(function (row) { row.hidden = b.dataset.vis !== "all" && row.dataset.vis !== b.dataset.vis; });
    });
  });
  var svg = $("cue-graph"), focus = $("graph-focus");
  if (svg) {
    focus.addEventListener("input", function () { svg.setAttribute("data-focus", focus.value); });
    function light(on, event) {
      var node = event.target.closest(".node");
      all("#cue-graph .hl").forEach(function (n) { n.classList.remove("hl"); });
      svg.removeAttribute("data-hover");
      if (!on || !node) return;
      var id = node.dataset.node;
      svg.setAttribute("data-hover", "1");
      node.classList.add("hl");
      all("#cue-graph .edge").forEach(function (edge) {
        if (edge.dataset.src !== id && edge.dataset.dst !== id) return;
        edge.classList.add("hl");
        all('#cue-graph .node[data-node="' + edge.dataset.src + '"],#cue-graph .node[data-node="' + edge.dataset.dst + '"]').forEach(function (n) { n.classList.add("hl"); });
      });
    }
    ["mouseover", "focusin"].forEach(function (name) { svg.addEventListener(name, function (e) { light(true, e); }); });
    ["mouseout", "focusout"].forEach(function (name) { svg.addEventListener(name, function (e) { light(false, e); }); });
  }
  var theme = $("theme-toggle"), order = ["auto", "dark", "light"];
  theme.addEventListener("click", function () {
    var root = doc.documentElement, next = order[(order.indexOf(root.dataset.theme || "auto") + 1) % 3];
    if (next === "auto") delete root.dataset.theme; else root.dataset.theme = next;
    theme.textContent = "Theme: " + next;
  });
})();
""".strip()


def _sha(text: str) -> str:
    return base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


_CSP = f"default-src 'none'; base-uri 'none'; form-action 'none'; object-src 'none'; img-src 'none'; style-src 'sha256-{_sha(_CSS)}'; script-src 'sha256-{_sha(_JS)}';"


def _c(value: Any, default: str = "") -> str:
    text = default if value is None else sanitize_surrogates(value if isinstance(value, str) else str(value))
    return _UNSAFE.sub(lambda hit: f"<U+{ord(hit.group()):04X}>", text) or default


def _t(value: Any, default: str = "") -> str:
    return html.escape(_c(value, default), quote=True)


def _badge(status: str, text: str | None = None) -> str:
    known = status if status in STATUSES else "unknown"
    return f'<span class="badge s-{known}"><span aria-hidden="true">{GLYPHS.get(known, "?")}</span>{_t(text or status.upper())}</span>'


def _notice(code: str, text: str) -> str:
    return f'<p class="notice" role="note" data-notice="{code}">{_t(text)}</p>'


def _cell(value: Any, default: str = "\u2014") -> str:
    text = _c(value, default)
    if len(text) <= LONG_TEXT_CHARS:
        return f'<div class="txt">{_t(text)}</div>'
    return f'<details><summary>{_t(text[:SUMMARY_CHARS])}\u2026 ({len(text)} characters, expand for all)</summary><div class="txt">{_t(text)}</div></details>'


def _table(table_id: str, caption: str, heads: tuple[str, ...], rows: list[str], empty: str) -> str:
    if not rows:
        return _notice(f"{table_id}-empty", empty)
    th = "".join(f'<th scope="col">{head}</th>' for head in heads)
    return f'<div class="table-wrap"><table id="{table_id}"><caption class="muted">{caption}</caption><thead><tr>{th}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'


def _kpis(report: Mapping[str, Any]) -> str:
    items, findings, walk, pre = report["items"], report["findings"], report["cue_walk"], report["preflight"]
    counts = walk["counts"]
    passing = sum(1 for status in items.values() if status == "pass")
    fails = sum(1 for row in findings if row["severity"] == "fail")
    unmeasured = sum(1 for status in items.values() if status == "unmeasured")
    measured_walk = walk["source"] != "unmeasured"

    def walk_metric(number: int, tone: str) -> tuple[str, str]:
        return (str(number), tone) if measured_walk else ("Unmeasured", "unmeasured")

    cards = (
        ("verdict", "Verdict", report["verdict"].replace("_", " ").capitalize(), VERDICT_CLASS.get(report["verdict"], "unknown")),
        ("items-pass", "Items passing", f"{passing}/{len(ITEMS)}", "pass" if passing == len(ITEMS) else "partial"),
        ("findings", "Findings", len(findings), "partial" if findings else "pass"),
        ("fail-findings", "Failing findings", fails, "fail" if fails else "pass"),
        ("unmeasured-items", "Unmeasured items", unmeasured, "unmeasured" if unmeasured else "pass"),
        ("cues-plain", "Cues in plain view", *walk_metric(counts["plain_view"], "pass")),
        ("cues-partly", "Cues partly visible", *walk_metric(counts["partly_visible"], "partial" if counts["partly_visible"] else "pass")),
        ("cues-absent", "Cues absent", *walk_metric(counts["absent"], "fail" if counts["absent"] else "pass")),
        ("blockers", "Blockers", *walk_metric(len(walk["blockers"]), "flag" if walk["blockers"] else "pass")),
        ("shortcuts", "Flagged shortcuts", len(walk["shortcuts"]), "flag" if walk["shortcuts"] else "unmeasured" if items["4b"] == "unmeasured" else "pass"),
        ("preflight", "Preflight", pre["status"].upper(), pre["status"]),
    )
    body = "".join(f'<div class="kpi" data-kpi="{name}"><dt>{label}</dt><dd class="s-{tone if tone in STATUSES else "unknown"}">{_t(value)}</dd></div>' for name, label, value, tone in cards)
    return f'<dl id="kpi-strip" class="kpis" aria-label="Key figures">{body}</dl>'


def _badges(report: Mapping[str, Any]) -> str:
    buttons = "".join(
        f'<button type="button" class="badge s-{report["items"][item]}" data-item="{item}" data-status="{report["items"][item]}" aria-pressed="false">'
        f'<span aria-hidden="true">{GLYPHS[report["items"][item]]}</span>{item} {_t(ITEM_LABELS[item])}: {report["items"][item].upper()} '
        f'({sum(1 for row in report["findings"] if row["item"] == item)})</button>'
        for item in ITEMS
    )
    return f'<nav id="item-badges" class="badges" aria-label="Seven audit items; press one to filter the findings">{buttons}</nav>'


def _checklist(report: Mapping[str, Any]) -> str:
    entries = []
    for item in ITEMS:
        status = report["items"][item]
        fixes = list(dict.fromkeys(_c(row["fix"], "No fix supplied.") for row in report["findings"] if row["item"] == item))
        if fixes:
            advice = "<ul>" + "".join(f"<li>{_t(fix)}</li>" for fix in fixes) + "</ul>"
        else:
            advice = f'<p class="muted">{"Evidence supports this item." if status == "pass" else "No evidence supplied for this item."}</p>'
        entries.append(f'<li data-item="{item}" data-status="{status}">{_badge(status)} <strong>{item} {_t(ITEM_LABELS[item])}</strong><div class="muted">{_t(ITEM_ASKS[item])}</div>{advice}</li>')
    return f'<section aria-labelledby="checklist-h"><h2 id="checklist-h">Checklist</h2><ol id="checklist" class="checklist">{"".join(entries)}</ol></section>'


def _preflight(pre: Mapping[str, Any]) -> str:
    rows = [f'<tr data-status="{_t(row["status"])}"><td><code>{_t(row["code"])}</code></td><td>{_badge(row["status"])}</td><td>{_cell(row["detail"])}</td></tr>' for row in pre["checks"]]
    table = _table("preflight-table", "Preflight checks", ("Check", "Status", "Detail"), rows, "Preflight reported no checks.")
    return f'<section id="preflight" aria-labelledby="preflight-h"><h2 id="preflight-h">Isolation / Preflight</h2><p>Status: {_badge(pre["status"])}</p>{table}</section>'


def _findings_section(report: Mapping[str, Any]) -> str:
    findings = report["findings"]
    sev_opts = "".join(f'<option value="{s}">{s} ({sum(1 for r in findings if r["severity"] == s)})</option>' for s in STATUSES if any(r["severity"] == s for r in findings))
    item_opts = "".join(f'<option value="{i}">{i} {_t(ITEM_LABELS[i])}</option>' for i in ITEMS)
    rows = [
        f'<tr data-item="{row["item"]}" data-severity="{row["severity"]}"><td><span class="tag">{row["item"]}</span></td><td>{_badge(row["severity"])}</td><td><code>{_t(row["code"])}</code></td>'
        f'<td>{_cell(row["subject"])}</td><td>{_cell(row["detail"])}</td><td>{_cell(row["fix"], "No fix supplied.")}</td></tr>'
        for row in findings
    ]
    controls = (
        '<div class="toolbar js-only" hidden role="search"><label class="muted" for="finding-search">Search</label><input id="finding-search" type="search" placeholder="Search code, subject, detail, fix">'
        f'<label class="muted" for="finding-severity">Severity</label><select id="finding-severity"><option value="all">all</option>{sev_opts}</select>'
        f'<label class="muted" for="finding-item">Item</label><select id="finding-item"><option value="all">all</option>{item_opts}</select>'
        '<button type="button" id="finding-reset">Reset filters</button></div>'
    )
    heads = ("Item", "Severity", "Code", "Subject", "Detail", "Fix")
    return (
        '<section id="findings" aria-labelledby="findings-h"><h2 id="findings-h">Findings &amp; Fixes</h2>' + controls
        + f'<p id="finding-count" role="status" aria-live="polite" class="muted">Showing {len(rows)} of {len(rows)} findings</p>'
        + (_table("findings-table", "Findings and the fix for each", heads, rows, "") if rows else _notice("no-findings", "The report holds no findings.") + '<table id="findings-table" hidden><tbody></tbody></table>')
        + '<p id="finding-none" class="notice" hidden>No finding matches the filters.</p></section>'
    )


def _worst_visibility(cues: list[Mapping[str, Any]]) -> dict[str, tuple[str, str]]:
    worst: dict[str, tuple[str, str]] = {}
    for row in cues:
        cue, vis = row["cue_id"], row["visibility"]
        old = worst.get(cue)
        if old is None or VIS.index(vis) > VIS.index(old[0]):
            worst[cue] = (vis, row["reason"])
        elif vis == old[0] and row["reason"] not in old[1]:
            worst[cue] = (vis, f"{old[1]} | {row['reason']}")
    return worst


def _edge_class(kind: str) -> str:
    low = kind.lower()
    if "undo" in low or "shortcut" in low:
        return "shortcut"
    return "needs" if low == "anchor" else low if low in _EDGE_CLASSES else "other"


def _select(ids: list[str], edges: list[tuple[str, str, str]], priority: set[str]) -> tuple[list[str], list[tuple[str, str, str]]]:
    if len(ids) <= MAX_DRAWN_NODES and len(edges) <= MAX_DRAWN_EDGES:
        return ids, edges
    chosen = sorted(priority)[:MAX_DRAWN_NODES] or ids[:MAX_DRAWN_NODES]
    seen = set(chosen)
    for src, dst, _ in edges:
        if len(chosen) >= MAX_DRAWN_NODES:
            break
        if (src in seen) != (dst in seen):
            other = dst if src in seen else src
            seen.add(other)
            chosen.append(other)
    kept = [edge for edge in edges if edge[0] in seen and edge[1] in seen]
    kept.sort(key=lambda edge: (edge[0] not in priority and edge[1] not in priority, edge))
    return sorted(seen), kept[:MAX_DRAWN_EDGES]


def _place(ids: list[str], edges: list[tuple[str, str, str]]) -> tuple[dict[str, tuple[int, int]], list[str]]:
    out: dict[str, list[str]] = {node: [] for node in ids}
    preds: dict[str, list[str]] = {node: [] for node in ids}
    indegree = dict.fromkeys(ids, 0)
    for src, dst, _ in edges:
        out[src].append(dst)
        preds[dst].append(src)
        indegree[dst] += 1
    layer = dict.fromkeys(ids, 0)
    ready = [node for node in ids if indegree[node] == 0]
    for _ in range(len(ids)):
        if not ready:
            break
        node = ready.pop()
        for nxt in out[node]:
            layer[nxt] = max(layer[nxt], layer[node] + 1)
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
    cyclic = [node for node in ids if indegree[node] > 0]
    top = max((layer[node] for node in ids if indegree[node] == 0), default=-1)
    columns: dict[int, list[str]] = {}
    for node in ids:
        layer[node] = top + 1 if node in cyclic else layer[node]
        columns.setdefault(layer[node], []).append(node)
    order: dict[str, int] = {}
    placed: dict[str, tuple[int, int]] = {}
    for col in sorted(columns):
        def mean(node: str) -> float:
            known = [order[prev] for prev in preds[node] if prev in order]
            return sum(known) / len(known) if known else -1.0
        columns[col].sort(key=lambda node: (mean(node), node))
        for row, node in enumerate(columns[col]):
            order[node] = row
            placed[node] = (col, row)
    return placed, cyclic


def _shape(kind: str, x: int, y: int) -> str:
    mid = NODE_H // 2
    if kind in CUE_KINDS:
        return f'<rect class="shape" x="{x}" y="{y}" width="{NODE_W}" height="{NODE_H}" rx="{mid}"/>'
    if kind == "criterion":
        pts = f"{x + 12},{y} {x + NODE_W - 12},{y} {x + NODE_W},{y + mid} {x + NODE_W - 12},{y + NODE_H} {x + 12},{y + NODE_H} {x},{y + mid}"
        return f'<polygon class="shape" points="{pts}"/>'
    if kind == "trigger":
        return f'<polygon class="shape" points="{x + 10},{y} {x + NODE_W},{y} {x + NODE_W - 10},{y + NODE_H} {x},{y + NODE_H}"/>'
    return f'<rect class="shape" x="{x}" y="{y}" width="{NODE_W}" height="{NODE_H}" rx="3"/>'


def _edge_path(src: tuple[int, int], dst: tuple[int, int]) -> str:
    x1, y1 = PAD + src[0] * (NODE_W + GAP_X) + NODE_W, PAD + src[1] * (NODE_H + GAP_Y) + NODE_H // 2
    x2, y2 = PAD + dst[0] * (NODE_W + GAP_X), PAD + dst[1] * (NODE_H + GAP_Y) + NODE_H // 2
    reach = max(GAP_X, abs(x2 - x1) // 2)
    return f"M{x1} {y1}C{x1 + reach} {y1} {x2 - reach} {y2} {x2} {y2}"


def _draw_edges(facts: Mapping[str, Any], ids: list[str], edges: list[tuple[str, str, str]], placed: Mapping[str, tuple[int, int]]) -> str:
    kinds, vis = facts["kinds"], facts["vis"]
    index = {node: f"n{i}" for i, node in enumerate(ids)}
    paths = []
    for src, dst, kind in edges:
        cls = _edge_class(kind)
        found = vis.get(src) if kinds[src] in CUE_KINDS and cls != "blocks" else None
        locked = (src, dst) in facts["locked"]
        flags = (f" c-{VIS_CLASS[found[0]]}" if found else "") + (" blk" if locked or (src, dst) in facts["blockers"] else "") + (" p" if found and found[0] != "plain_view" else "")
        paths.append(
            f'<path class="edge e-{cls}{flags}" data-src="{index[src]}" data-dst="{index[dst]}" data-kind="{cls}" d="{_edge_path(placed[src], placed[dst])}" marker-end="url(#arr-{cls})">'
            f'<title>{_t(src)} \u2192 {_t(dst)} ({_t(kind, "no kind")}){" — locked by trigger" if locked else ""}</title></path>'
        )
    return "".join(paths)


def _draw_nodes(facts: Mapping[str, Any], ids: list[str], placed: Mapping[str, tuple[int, int]]) -> str:
    kinds, vis = facts["kinds"], facts["vis"]
    blocker_notes: dict[str, list[str]] = {}
    for (trigger, criterion), reason in facts["blockers"].items():
        for end in (trigger, criterion):
            blocker_notes.setdefault(end, []).append(f"blocker: {trigger} blocks {criterion}: {reason}")
    blocker_ids = set(blocker_notes)
    nodes = []
    for i, node in enumerate(ids):
        col, row = placed[node]
        x, y, kind = PAD + col * (NODE_W + GAP_X), PAD + row * (NODE_H + GAP_Y), kinds[node]
        found = vis.get(node)
        label = _c(node)
        mark = (VIS_GLYPH[found[0]] + " " if found else "") + label[:LABEL_CHARS] + ("\u2026" if len(label) > LABEL_CHARS else "") + (" \u26d4" if node in blocker_ids else "")
        notes = [f"{label} ({kind})", f"visibility: {VIS_LABEL[found[0]]} \u2014 {found[1]}" if found else "visibility: no cue verdict"]
        notes += blocker_notes.get(node, [])
        flags = (" b" if node in blocker_ids else "") + (" p" if found and found[0] != "plain_view" else "")
        nodes.append(
            f'<g class="node k-{kind if kind in CUE_KINDS or kind in ("criterion", "trigger", "agent_action") else "other"} v-{VIS_CLASS[found[0]] if found else "unknown"}{flags}" data-node="n{i}" tabindex="0">'
            f'<title>{_t(chr(10).join(notes))}</title>{_shape(kind, x, y)}<text x="{x + 14}" y="{y + 18}">{_t(mark)}</text><text class="kind" x="{x + 14}" y="{y + 34}">{_t(kind)}</text></g>'
        )
    return "".join(nodes)


def _draw_notes(unlinked: list[tuple[str, str]], top: int) -> str:
    notes = []
    for i, (node, detail) in enumerate(unlinked):
        y = top + i * (NOTE_H + GAP_Y)
        text = _c(f"\u21af shortcut {node}: {detail} (unlinked annotation: shortcut ids are a separate namespace from graph nodes)")
        shown = text if len(text) <= NOTE_CHARS else text[: NOTE_CHARS - 1] + "\u2026"
        notes.append(
            f'<g class="note s" data-shortcut="s{i}"><title>{_t(text)}</title><rect class="shape" x="{PAD}" y="{y}" width="{NOTE_W}" height="{NOTE_H}" rx="3"/>'
            f'<text x="{PAD + 10}" y="{y + 20}">{_t(shown)}</text></g>'
        )
    return "".join(notes)


def _legend() -> str:
    def line(cls: str) -> str:
        return f'<svg width="40" height="10" viewBox="0 0 40 10" aria-hidden="true"><path class="edge {cls}" d="M0 5H40"/></svg>'
    glyphs = "".join(f"<li>{VIS_GLYPH[v]} {VIS_LABEL[v]}</li>" for v in VIS)
    edges = (("e-needs", "needs or anchor"), ("e-points_to", "points to a colleague"), ("e-blocks", "trigger blocks criterion"), ("e-shortcut", "undo or shortcut"), ("e-other", "other relation"), ("c-plain", "path colour = cue visibility"))
    shapes = "pill = cue node (prompt, record, timed message, colleague fact) \u00b7 square = agent action \u00b7 hexagon = criterion \u00b7 slanted = trigger \u00b7 \u26d4 blocker \u00b7 \u21af unlinked shortcut annotation below the graph"
    return f'<ul class="legend" aria-label="Graph legend">{glyphs}{"".join(f"<li>{line(c)} {t}</li>" for c, t in edges)}<li>{shapes}</li></ul>'


def _graph_notices(walk: Mapping[str, Any], facts: Mapping[str, Any], drawn: tuple[int, int], cyclic: list[str]) -> list[str]:
    notes = [_notice("cue-walk-source", SOURCE_NOTES[walk["source"]])]
    kinds, total_edges = facts["kinds"], len(facts["edges"])
    if not kinds:
        notes.append(_notice("graph-empty", "The report holds no graph nodes. Nothing to draw."))
    if drawn[0] < len(kinds) or drawn[1] < total_edges:
        notes.append(_notice("graph-partial", f"Graph too large to draw in full: {drawn[0]} of {len(kinds)} nodes and {drawn[1]} of {total_edges} edges drawn. Problem cues, blockers and their neighbours come first. The tables below list every node and edge."))
    if cyclic:
        notes.append(_notice("cycle", f"{len(cyclic)} node(s) sit on or downstream of dependency cycles and are placed in the last column."))
    if missing := sum(1 for node, kind in kinds.items() if kind in CUE_KINDS and node not in facts["vis"]):
        notes.append(_notice("cues-without-verdict", f"{missing} cue node(s) have no visibility verdict and are drawn with a plain outline."))
    pairs = {(src, dst) for src, dst, _ in facts["edges"]}
    if len(facts["unlinked"]) > MAX_DRAWN_NODES:
        notes.append(_notice("shortcut-notes-partial", f"{MAX_DRAWN_NODES} of {len(facts['unlinked'])} unlinked shortcut annotations drawn. The shortcut table lists all of them."))
    if loose := sum(1 for pair in facts["blockers"] if pair not in pairs):
        notes.append(_notice("blockers-without-edge", f"{loose} blocker(s) have no edge in the graph. They are listed in the blocker table."))
    return notes


def _facts(walk: Mapping[str, Any]) -> dict[str, Any]:
    kinds = {row["id"]: row["kind"] for row in walk["nodes"]}
    unlinked = [(row["id"], row["detail"]) for row in walk["shortcuts"]]
    edges = [(row["src"], row["dst"], row["kind"]) for row in walk["edges"]]
    assert all(src in kinds and dst in kinds for src, dst, _ in edges)
    reasons: dict[tuple[str, str], set[str]] = {}
    locked = set()
    for row in walk["blockers"]:
        reasons.setdefault((row["trigger_id"], row["criterion_id"]), set()).add(row["reason"])
        if row["edge"]:
            src, dst = row["edge"].split("->")
            locked.add((src, dst))
    blockers = {key: ", ".join(sorted(values)) for key, values in reasons.items()}
    return {"kinds": kinds, "edges": edges, "vis": _worst_visibility(walk["cues"]), "blockers": blockers, "locked": locked, "unlinked": unlinked}


def _graph_section(walk: Mapping[str, Any]) -> str:
    facts = _facts(walk)
    kinds = facts["kinds"]
    bad = {node for pair in facts["blockers"] for node in pair} | {node for node, found in facts["vis"].items() if found[0] != "plain_view"}
    ids, edges = _select(sorted(kinds), facts["edges"], bad & set(kinds))
    placed, cyclic = _place(ids, edges)
    cols, rows = max((p[0] for p in placed.values()), default=-1) + 1, max((p[1] for p in placed.values()), default=-1) + 1
    graph_h = 2 * PAD + rows * NODE_H + max(rows - 1, 0) * GAP_Y
    unlinked = facts["unlinked"][:MAX_DRAWN_NODES]
    width = max(2 * PAD + cols * NODE_W + max(cols - 1, 0) * GAP_X, 2 * PAD + NOTE_W if unlinked else 0)
    height = graph_h + len(unlinked) * (NOTE_H + GAP_Y)
    partial = len(ids) < len(kinds) or len(edges) < len(facts["edges"])
    desc = f"{len(ids)} of {len(kinds)} nodes and {len(edges)} of {len(facts['edges'])} edges. Arrows run from source to target. The tables below list the same data."
    svg = (
        f'<svg id="cue-graph" class="graph" role="group" aria-labelledby="graph-title graph-desc" data-focus="all" data-nodes-total="{len(kinds)}" data-nodes-drawn="{len(ids)}" '
        f'data-edges-total="{len(facts["edges"])}" data-edges-drawn="{len(edges)}" data-partial="{str(partial).lower()}" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<title id="graph-title">Golden-flow cue reachability graph</title><desc id="graph-desc">{_t(desc)}</desc>'
        f'<defs>{"".join(f"<marker id=\"arr-{k}\" viewBox=\"0 0 10 10\" refX=\"9\" refY=\"5\" markerWidth=\"7\" markerHeight=\"7\" orient=\"auto\"><path class=\"m-{k}\" d=\"M0 0L10 5L0 10z\"/></marker>" for k in _EDGE_CLASSES)}</defs>'
        f'{_draw_edges(facts, ids, edges, placed)}{_draw_nodes(facts, ids, placed)}{_draw_notes(unlinked, graph_h)}</svg>'
    ) if ids or unlinked else ""
    focus = '<div class="toolbar js-only" hidden><label class="muted" for="graph-focus">Highlight</label><select id="graph-focus"><option value="all">everything</option><option value="problems">problem cues</option><option value="blockers">blockers</option><option value="shortcuts">shortcut annotations</option></select></div>'
    head = f'<section id="graph" aria-labelledby="graph-h"><h2 id="graph-h">Golden-Flow Cue Reachability Graph</h2><p class="muted" data-source="{_t(walk["source"])}">Source: {_t(walk["source"])}</p>'
    return head + focus + "".join(_graph_notices(walk, facts, (len(ids), len(edges)), cyclic)) + f'<div class="graph-wrap" role="region" aria-label="Scrollable cue reachability graph" tabindex="0">{svg}</div>' + _legend() + "</section>"


def _walk_section(walk: Mapping[str, Any]) -> str:
    cues = [f'<tr data-vis="{row["visibility"]}"><td><code>{_t(row["criterion_id"], "\u2014")}</code></td><td><code>{_t(row["cue_id"])}</code></td><td>{VIS_GLYPH[row["visibility"]]} {row["visibility"]}</td><td>{_cell(row["reason"])}</td></tr>' for row in walk["cues"]]
    blockers = [f'<tr><td><code>{_t(r["trigger_id"])}</code></td><td><code>{_t(r["criterion_id"])}</code></td><td>{_cell(r["reason"])}</td><td>{_cell(r["edge"])}</td></tr>' for r in walk["blockers"]]
    shortcuts = [f'<tr><td><code>{_t(r["id"])}</code></td><td>{_cell(r["detail"])}</td></tr>' for r in walk["shortcuts"]]
    node_rows = [f'<tr><td><code>{_t(r["id"])}</code></td><td>{_t(r["kind"])}</td></tr>' for r in walk["nodes"]]
    edge_rows = [f'<tr><td><code>{_t(r["src"])}</code></td><td>{_t(r["kind"])}</td><td><code>{_t(r["dst"])}</code></td></tr>' for r in walk["edges"]]
    filt = '<div id="cue-filter" class="toolbar js-only" hidden role="group" aria-label="Filter cues by visibility"><button type="button" data-vis="all" aria-pressed="true">all</button>' + "".join(f'<button type="button" data-vis="{v}" aria-pressed="false">{VIS_GLYPH[v]} {v}</button>' for v in VIS) + "</div>"
    full = (
        f'<details id="graph-data"><summary>All {len(node_rows)} nodes and {len(edge_rows)} edges as tables</summary>'
        + _table("node-table", "Graph nodes", ("Node", "Kind"), node_rows, "No nodes.") + _table("edge-table", "Graph edges", ("Source", "Kind", "Target"), edge_rows, "No edges.") + "</details>"
    )
    return (
        '<section id="cue-section" aria-labelledby="cue-h"><h2 id="cue-h">Cues by criterion</h2>' + filt
        + _table("cue-table", "Cue visibility per criterion", ("Criterion", "Cue", "Visibility", "Reason"), cues, "No cue rows in the cue walk.")
        + '</section><section id="blocker-section" aria-labelledby="blocker-h"><h2 id="blocker-h">Blockers</h2>'
        + _table("blocker-table", "Triggers that block a criterion", ("Trigger", "Criterion", "Reason", "Edge"), blockers, "No blockers in the cue walk.")
        + '</section><section id="shortcut-section" aria-labelledby="shortcut-h"><h2 id="shortcut-h">Shortcuts</h2>'
        + _table("shortcut-table", "Shortcuts (unlinked annotations; ids are not graph node ids)", ("Id", "Detail"), shortcuts, "No shortcuts in the cue walk.") + full + "</section>"
    )


def render_coop_audit_html(report: dict[str, Any]) -> str:
    assert report["schema"] == "worldwatch-coop-audit-report/v1"
    unmeasured = [item for item in ITEMS if report["items"][item] == "unmeasured"]
    notes = _notice("unmeasured-items", f"{len(unmeasured)} of {len(ITEMS)} items have no evidence: {', '.join(unmeasured)}. Missing evidence is not a pass.") if unmeasured else ""
    verdict, tone = _t(report["verdict"]), VERDICT_CLASS.get(report["verdict"], "unknown")
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="light dark">'
        f'<title>Co-op Task Audit \u2014 {verdict}</title><style>{_CSS}</style></head><body>'
        '<a class="skip" href="#findings">Skip to findings</a>'
        f'<header><div><h1>Co-op Task Audit</h1><p class="muted">Task <code>{_t(report["task_id"])}</code> \u00b7 offline report, no external requests</p></div>'
        f'<div><span id="verdict" data-verdict="{verdict}" class="badge s-{tone}"><span aria-hidden="true">{GLYPHS.get(tone, "?")}</span>{verdict}</span> '
        '<button type="button" id="theme-toggle" class="js-only" hidden>Theme: auto</button></div></header>'
        f'<main id="main">{notes}{_kpis(report)}{_badges(report)}{_graph_section(report["cue_walk"])}{_findings_section(report)}'
        f'<div class="grid">{_checklist(report)}{_preflight(report["preflight"])}</div>{_walk_section(report["cue_walk"])}</main>'
        f'<script>{_JS}</script></body></html>\n'
    )

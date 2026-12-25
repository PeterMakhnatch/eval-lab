from __future__ import annotations

from base64 import b64encode
from collections.abc import Sequence
from hashlib import sha256
from html import escape
from typing import Any

Row = dict[str, Any]
LABELS = {
    "reciprocal_failure": "Each fix passed alone. Applying both brought the failure back.",
    "merge_regression": "The base and both single edits passed. Only the combination failed.",
    "joint_only": "Neither repair passed alone. Only the combination passed.",
    "unverified": "This comparison needs inspection.",
    "repaired": "The combined repair passed. At least one edit also passed alone.",
    "merged_pass": "The base and the combination passed.",
    "branch_regression": "The combination failed. At least one individual edit already failed.",
    "one_fix_lost": "One repair passed alone. Adding the other edit lost that pass.",
    "unfixed": "The original, individual and combined snapshots all failed.",
}
ISSUES = {
    "unmeasured": "At least one check has no verdict.",
    "missing_stage": "A snapshot is missing.",
    "context_changed": "The shared context changed.",
    "stage_changed": "A stage has different file versions across runs.",
    "conflicting_repeat": "The same two file hashes have both pass and fail reports.",
    "unisolated_edit": "A single edit changed its teammate’s file.",
    "wrong_combination": "The combined snapshot does not contain the two submitted file versions.",
}
STAGES = ("base", "left", "right", "both")
STYLE = """
:root{color-scheme:light dark;--page:#f7f8f5;--card:white;--text:#162c3d;--soft:#4d6071;--edge:#d4dde0;--plain:#edf1f4;
--pass:#115d42;--green:#dbf2e7;--fail:#922e12;--red:#ffe3d7;--amber:#7a4f06;--warn:#faedc9}
@media(prefers-color-scheme:dark){:root{--page:#101b25;--card:#182736;--text:#f4f5f7;--soft:#acbdce;--edge:#35495b;
--plain:#273b50;--pass:#8bdfbc;--green:#143f34;--fail:#ffb18f;--red:#532c22;--amber:#ffe098;--warn:#49370a}}
*{box-sizing:border-box}body{margin:0;font:16px/1.48 system-ui,sans-serif;background:var(--page);color:var(--text)}
main{max-width:1080px;margin:auto;padding:38px 24px}h1{font-size:clamp(32px,5vw,50px);letter-spacing:-.05em;margin:5px 0}
p{margin:9px 0;color:var(--soft)}.brand{font:600 12px monospace;letter-spacing:1px;text-transform:uppercase}
.scores,.grid,.tools{display:grid;gap:9px}.scores{grid-template-columns:repeat(3,1fr);margin:25px 0}
.scores div,details{background:var(--card);border:1px solid var(--edge);border-radius:12px;padding:16px 19px;min-width:0}
.scores span{display:block;font-size:28px;font-weight:650}.tools{grid-template-columns:minmax(170px,1fr) auto;align-items:center}
fieldset{min-width:0;padding:0;margin:0;border:0;display:flex;flex-wrap:wrap;gap:6px}input,button{font:inherit;color:inherit;
background:var(--card);border:1px solid var(--edge);padding:9px 13px;border-radius:22px;min-width:0}
button,summary{cursor:pointer}button{font-size:14px}button[aria-pressed=true]{background:var(--text);color:var(--page)}
:focus-visible{outline:3px solid #388fc4;outline-offset:2px}output{display:block;color:var(--soft);margin:14px 0;font-size:14px}
details{margin-bottom:9px;padding:0}summary{list-style:none;padding:15px 18px}summary::-webkit-details-marker{display:none}
.grid{grid-template-columns:minmax(0,2.4fr) repeat(4,minmax(65px,1fr)) minmax(0,1.7fr);align-items:center}
.name{font:600 14px/1.4 ui-monospace,monospace;overflow-wrap:anywhere}.name:before{content:"＋ ";color:var(--soft)}
details[open] .name:before{content:"− "}.cell{font-weight:600;text-align:center;font-size:14px;border-radius:8px;padding:6px 0}
.cell small{display:block;font-size:11px;font-weight:500}.pass{background:var(--green);color:var(--pass)}
.fail{background:var(--red);color:var(--fail)}.review{background:var(--warn);color:var(--amber)}
.label{font-size:14px;padding:5px 7px;border-radius:6px;overflow-wrap:anywhere}.inside{padding:0 18px 15px}
.inside p{color:inherit}.hash{overflow-wrap:anywhere;font:12px/1.6 ui-monospace,monospace;padding:10px;background:var(--plain);
border-radius:6px;margin:6px 0}.hash b{display:inline-block;min-width:75px}.hash strong{display:block}
footer{padding-top:19px;font-size:14px;color:var(--soft)}[hidden]{display:none!important}
@media(max-width:720px){main{padding:21px 12px}.tools{grid-template-columns:1fr}.grid{grid-template-columns:repeat(4,minmax(0,1fr))}
.grid .name,.label{grid-column:1/-1}.scores{gap:6px}.scores div{padding:12px 9px;font-size:12px}
.grid{gap:5px}.cell{font-size:12px}.cell small{font-size:10px}.label{padding:6px 0;background:none}summary{padding:13px 11px}
.inside{padding:0 12px 12px}input{width:100%}button{padding:8px 11px}}
"""
SCRIPT = """
const rows=Array.from(document.querySelectorAll('details')),search=document.querySelector('input');
const buttons=Array.from(document.querySelectorAll('button'));
let selected="all";
function show(){
 let count=0;
 const query=search.value.trim().toLowerCase();
 for(const row of rows){
  row.hidden=(selected!=="all" && row.dataset.kind!==selected) ||
     !row.querySelector('summary').textContent.toLowerCase().includes(query);
  if(!row.hidden)count++;
 }
 document.querySelector('output').textContent=count+" of "+rows.length+" cases. Expand a case to check its evidence.";
}
for(const button of buttons)button.addEventListener('click',()=>{
 selected=button.dataset.kind;
 for(const item of buttons)item.setAttribute("aria-pressed",String(item===button));
 show();
});
search.addEventListener("input",show);
show();
"""


def _evidence(rows: list[Row]) -> str:
    lines = []
    for item in sorted(rows, key=lambda x: (STAGES.index(x["stage"]), x["left"], x["right"], x["context"], x["status"])):
        text = "".join(f'<b>{k.title()}</b>{escape(item[k])}<br>' for k in ("left", "right", "context"))
        lines.append(f'<div class="hash"><strong>{item["stage"].title()} · {item["status"]}</strong>{text}</div>')
    return "".join(lines)


def _group(case: Row) -> str:
    if case["issues"]:
        return "review"
    return "pass" if case["observed"]["both"] == "pass" else "fail"


def _card(row: Row, inputs: list[Row]) -> str:
    kind = _group(row)
    state = row["outcome"]
    issue = " ".join(ISSUES[k] for k in row["issues"])
    values = []
    for k in STAGES:
        raw = row["observed"][k]
        style = "review" if kind == "review" else raw
        values.append(f'<span class="cell {style}"><small>{k.title()}</small>{raw.title()}</span>')
    label = escape(state.replace("_", " ").capitalize())
    return (f'<details data-kind="{kind}"><summary class="grid"><span class="name">{escape(row["case"])}</span>'
            f'{"".join(values)}<span class="label {kind}">{label}</span></summary><div class="inside">'
            f'<p>{LABELS[state]} {issue}</p><strong>Recorded SHA-256 fingerprints</strong>'
            f'{_evidence(inputs)}</div></details>')


def render(cases: Sequence[Row], inputs: dict[str, list[Row]], limit: str, demo: bool) -> str:
    assert 0 < len(cases) == len(inputs) <= 2048
    order = ("review", "fail", "pass")
    parts = sorted(cases, key=lambda row: (order.index(_group(row)), row["case"]))
    labels = {"review": "Unverified", "fail": "Combined failure", "pass": "Combined pass"}
    totals = "".join(f'<div><span>{sum(_group(row) == k for row in cases)}</span>{labels[k]}</div>' for k in order)
    buttons = "".join(f'<button data-kind="{k}" aria-pressed="{str(k == "all").lower()}">{label}</button>'
                      for k, label in {"all": "All", **labels}.items())
    summary = "".join(_card(row, inputs[row["case"]]) for row in parts)
    pin = b64encode(sha256(SCRIPT.encode()).digest()).decode()
    origin = "Scripted examples" if demo else "Saved CI evidence"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{pin}'; base-uri 'none'; form-action 'none'">
<title>Repair comparisons · Tidegauge</title><style>{STYLE}</style></head>
<body><main><div class="brand">Tidegauge · {origin}</div><h1>Did the fixes work together?</h1>
<p>Each row compares the original pair, each edit alone and both edits together. Amber cells need inspection.</p>
<div class="scores">{totals}</div>
<div class="tools"><input type="search" aria-label="Search by case or outcome" placeholder="Search by case or outcome">
<fieldset aria-label="Filter cases">{buttons}</fieldset></div>
<output aria-live="polite">{len(parts)} cases. Expand a case to see the recorded files.</output>{summary}
<footer>{escape(limit)}</footer></main><script>{SCRIPT}</script></body></html>"""

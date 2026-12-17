from __future__ import annotations

import base64
import hashlib
import json
import os
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

Row = dict[str, Any]
MAX_BYTES = 32 << 20


def case(before: Row, after: Row, cell: str, orchestration_mode: str | None = None) -> Row:
    def side(item: Row) -> Row:
        return {
            "line": item["_line"], "verifier": item["current_verifier_sha256"],
            "source": item["source_sha256"], "definition": item["files_sha256"]["task.json"],
            "checks": item["checks"], "failure_count": len(item["failures"]),
        }

    return {
        "task": before["task"], "mode": before["mode"], "orchestration_mode": orchestration_mode, "transition": cell,
        "events": before["files_sha256"]["events.jsonl"], "bundle": before["files_sha256"]["repo.bundle"],
        "recorded": int(before["stored_reward"]), "historical": before["historical_verifier_sha256"],
        "image": before["image"], "before": side(before), "after": side(after),
    }


def _hash(source: str) -> str:
    return base64.b64encode(hashlib.sha256(source.encode()).digest()).decode()


def coverage_text(report: Row) -> str:
    def label(info: Row) -> str:
        if info["status"] == "complete":
            return f"complete ({info['received']}/{info['expected']})"
        if info["status"] == "empty":
            return "empty (coverage unknown)"
        return f"unknown ({info['received']} received)"

    data = report["coverage"]
    return f"Batch coverage · Before {label(data['before'])} · After {label(data['after'])}"


def render(report: Row, cases: list[Row]) -> str:
    assert len(cases) == report["total"]["paired"] <= 10_000
    body = BODY.format(coverage=escape(coverage_text(report)))
    return document("Verifier comparison", body, JS, {"total": report["total"], "cases": cases})


def document(title: str, body: str, script: str, payload: Row, extra_css: str = "") -> str:
    css = CSS + extra_css
    data = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    data = data.replace("<", r"\u003c").replace(">", r"\u003e").replace("&", r"\u0026")
    policy = f"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{_hash(css)}'; script-src 'sha256-{_hash(script)}'"
    html = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escape(title)} · Eval Lab</title>'
        f'<style>{css}</style></head><body>{body}'
        f'<script type="application/json" id="receipts">{data}</script><script>{script}</script></body></html>'
    )
    if len(html.encode()) > MAX_BYTES:
        raise ValueError("HTML report exceeds 32 MiB. Compare fewer tasks.")
    return html


def write(path: Path, report: Row, cases: list[Row]) -> None:
    write_new(path, render(report, cases))


def write_new(path: Path, text: str) -> None:
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", newline="\n") as tmp:
        tmp.write(text)
        tmp.flush()
        os.link(tmp.name, path)


BODY = """
<header><div class="wrap"><div class="eyebrow">Eval Lab &nbsp; / &nbsp; Recorded trials</div>
<h1>Verifier comparison</h1>
<p>Two graders score the same saved work. A change in score alone cannot tell you which grader is right.</p>
<p id="coverage">{coverage}</p>
<div id="numbers"></div></div></header>
<main class="wrap"><noscript>Enable JavaScript to inspect this local report.</noscript>
<details id="omissions"><summary id="excluded"></summary><div id="reasons"></div></details>
<section aria-labelledby="heading">
<div class="controls"><h2 id="heading">Paired trials</h2><button id="reset">Clear filters</button></div>
<div id="cells" class="controls" role="group" aria-label="Score changes"></div>
<div class="controls fields"><label>Task<select id="task"><option value="">All tasks</option></select></label>
<label>Base mode<select id="mode"><option value="">All modes</option></select></label>
<label>Orchestration<select id="orchestration_mode"><option value="">All methods</option></select></label>
<label>Find evidence<input id="search" type="search" placeholder="Bundle, event, check or verifier"></label></div>
<p id="count" role="status"></p><div id="results"></div>
<div class="controls pages"><button id="previous">Previous</button><span id="page"></span><button id="next">Next</button></div>
</section>
<footer>Only pairs with matching evidence and runtime appear here. Lines start at 1 in each input file.
Coverage counts receipts, including unmeasured trials. Coverage is unknown for receipts without batch metadata.
Unknown orchestration means at least one receipt lacks a label. Check values come from the grader receipts. A missing check has no result. This offline file omits prompts, trial names and logs.</footer>
</main>
"""

CSS = """
:root{color-scheme:light dark;--ink:#172923;--muted:#4f645e;--paper:#fff;--bg:#f4f6f3;--line:#cedbd4;--teal:#0a6554;--warm:#904709;--tint:#e8f3ed}
@media(prefers-color-scheme:dark){:root{--ink:#e3f1ed;--muted:#adc4b9;--paper:#1c2a25;--bg:#121d19;--line:#3b5249;--teal:#87e2c8;--warm:#ffc789;--tint:#203b32}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,sans-serif;font-variant-numeric:tabular-nums}
.wrap{max-width:1020px;padding:24px;margin:auto}header{background:var(--paper);border-bottom:1px solid var(--line)}
.eyebrow{font-size:.74rem;letter-spacing:.12em;text-transform:uppercase;color:var(--teal);font-weight:750}
h1{margin:14px 0 4px;font-size:clamp(1.85rem,4vw,2.6rem);letter-spacing:-.04em;line-height:1.1}h2{font-size:1.35rem;letter-spacing:-.02em;margin:0 auto 0 0}
p{margin:10px 0;color:var(--muted)}#numbers{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:24px 0 6px}
.metric{padding-left:14px;border-left:2px solid var(--line);font-size:.87rem;color:var(--muted)}.metric b{display:block;font-size:1.85rem;color:var(--ink)}
#omissions{margin-bottom:28px;padding:14px 18px}summary{cursor:pointer;font-weight:650}details{background:var(--paper);border:1px solid var(--line);border-radius:12px}
#reasons{display:grid;grid-template-columns:1fr 1fr;gap:14px}#reasons div{min-width:0;overflow-wrap:anywhere}
.controls{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:14px 0}.fields{display:grid;grid-template-columns:1.1fr .7fr .95fr 1.3fr}
label{display:grid;gap:6px;min-width:0;color:var(--muted);font-size:.85rem;font-weight:600}
button,input,select{padding:9px 13px;border-radius:9px;border:1px solid var(--line);font:inherit;background:var(--paper);color:var(--ink)}
input,select{width:100%;min-width:0;font-size:1rem;font-weight:400}button,select{cursor:pointer}button{font-size:.9rem;font-weight:550}
button[aria-pressed=true]{background:var(--teal);border-color:var(--teal);color:var(--paper)}button:hover:not(:disabled),summary:hover{border-color:var(--teal);text-decoration:underline}
button:disabled{opacity:.48;cursor:default}#results details{margin:10px 0}#results summary{display:grid;grid-template-columns:6.3rem 1fr auto;gap:14px;align-items:center;padding:16px}
summary span{min-width:0;overflow-wrap:anywhere}summary small{font-weight:450;color:var(--muted)}.state{border-radius:7px;background:var(--bg);padding:5px;font-size:.86rem;text-align:center}
.changed{background:var(--tint);color:var(--teal)}.failed{color:var(--warm)}.pass{color:var(--teal)}.readout{padding:0 16px 16px}
table{border-collapse:collapse;width:100%;margin:12px 0;table-layout:fixed}th,td{text-align:left;padding:8px 4px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
th:first-child{width:52%}th{font-size:.85rem}code{font-size:.82rem;overflow-wrap:anywhere}dt{color:var(--muted);font-size:.8rem;margin-top:9px}dd{margin:0}
.pages{justify-content:space-between;margin:22px 0}footer{font-size:.88rem;color:var(--muted);padding:20px 0;border-top:1px solid var(--line)}
@media(max-width:640px){.wrap{padding:18px 14px}#numbers{grid-template-columns:1fr 1fr}.metric b{font-size:1.5rem}.fields{grid-template-columns:1fr 1fr}
#results summary small{grid-column:1/-1}#results summary{grid-template-columns:5.5rem 1fr;padding:12px;gap:8px;font-size:.95rem}
#cells button{padding:8px;font-size:.83rem}.controls{gap:7px}.readout{padding:0 12px 12px}#reasons{grid-template-columns:1fr}}
"""

JS = """
"use strict";
const el = id => document.getElementById(id);
const {total,cases} = JSON.parse(el("receipts").textContent);
const labels = {"00":"Fail → Fail","01":"Fail → Pass","10":"Pass → Fail","11":"Pass → Pass"};
const count = n => n.toLocaleString("en-US");
const changed = x => x.transition[0] !== x.transition[1];
const scores = total.transitions, flips = scores["01"]+scores["10"];
let choice = flips ? "changed" : "all", page = 0;
function node(parent,tag,text,style) {
 const x=document.createElement(tag);
 if(text!==undefined)x.textContent=text;
 if(style)x.className=style;
 parent.append(x);
 return x;
}
for(const [label,value] of [["Paired trials",total.paired],["Changed verdicts",flips],["Passed before",scores["10"]+scores["11"]],["Passed after",scores["01"]+scores["11"]]]){
 const box=node(el("numbers"),"div",label,"metric");node(box,"b",count(value));
}
const excluded = total.before+total.after-2*total.paired;
el("excluded").textContent=count(excluded)+" excluded receipts across both inputs";
for(const side of ["before","after"]){
 const list=node(el("reasons"),"div");
 node(list,"h3",side==="before"?"Before":"After");
 node(list,"p",count(total[side])+" input receipts");
 for(const [reason,n] of Object.entries(total.excluded[side]))node(list,"p",count(n)+" · "+reason.replaceAll("_"," "));
}
const filters=["task","mode","orchestration_mode"];
const value=(x,k)=>x[k]??"unknown";
for(const k of filters){
 for(const name of [...new Set(cases.map(x=>value(x,k)))].sort())node(el(k),"option",name).value=name;
}
function controls(){
 for(const [id,text,value] of [["all","All",total.paired],["changed","Changed",flips],...Object.keys(labels).sort().map(k=>[k,labels[k],scores[k]])]){
  const btn=node(el("cells"),"button",text+" · "+count(value)); btn.dataset.state=id;
  btn.addEventListener("click",()=>{choice=id;page=0;render()});
 }
}
function checks(x){return [...new Set([...Object.keys(x.before.checks),...Object.keys(x.after.checks)])].sort()}
function matched(x,q){
 if(filters.some(k=>el(k).value && el(k).value!==value(x,k)))return false;
 if(choice!=="all" && (choice==="changed"?!changed(x):x.transition!==choice))return false;
 if(!q)return true;
 return [...filters.map(k=>value(x,k)),x.bundle,x.events,x.before.verifier,x.after.verifier,...checks(x)].some(v=>v.toLowerCase().includes(q));
}
function detail(x){
 const item=node(el("results"),"details"), caption=node(item,"summary");
 node(caption,"span",labels[x.transition],"state"+(changed(x)?" changed":""));
 node(caption,"span",x.task+" · base "+x.mode+" · orchestration "+value(x,"orchestration_mode"));
 node(caption,"small",x.bundle.slice(0,12)+"  ·  Inspect");
 const view=node(item,"div",undefined,"readout");
 node(view,"p","Input lines "+x.before.line+" before and "+x.after.line+" after. The archived score was "+x.recorded+".");
 const table=node(view,"table"), title=node(node(table,"thead"),"tr"), body=node(table,"tbody");
 for(const v of ["Reported check","Before","After"])node(title,"th",v);
 for(const key of checks(x)){
  const row=node(body,"tr");node(row,"td",key);
  for(const side of [x.before,x.after]){
   const ok=Object.hasOwn(side.checks,key)?side.checks[key]:null;
   node(row,"td",ok===null?"Missing":ok?"Pass":"Fail",ok===null?"":ok?"pass":"failed");
  }
 }
 node(view,"p","Reported failures · "+x.before.failure_count+" before and "+x.after.failure_count+" after. Gates can also affect a verdict.");
 const list=node(view,"dl");
 for(const [name,ref] of [["Git bundle",x.bundle],["Event log",x.events],["Grader at recording",x.historical||"Unknown"],["Grader before",x.before.verifier],["Grader after",x.after.verifier],["Task definition before",x.before.definition],["Task definition after",x.after.definition],["Source before",x.before.source],["Source after",x.after.source],["Local image",x.image]]){
  node(list,"dt",name);node(node(list,"dd"),"code",ref);
 }
}
function render(){
 const q=el("search").value.toLowerCase().trim(), selected=cases.filter(x=>matched(x,q)), n=selected.length, pages=Math.max(1,Math.ceil(n/25));
 for(const b of el("cells").children)b.setAttribute("aria-pressed",String(choice===b.dataset.state));
 el("results").replaceChildren();
 el("count").textContent=count(n)+" matching trials. Filter counts above cover all pairs.";
 for(const x of selected.slice(page*25,page*25+25))detail(x);
 if(!n)node(el("results"),"p",cases.length?"No pairs match. Change the filters.":"No comparable pairs. Inspect the excluded receipts above.");
 el("page").textContent=(page+1)+" of "+pages;el("previous").disabled=page===0;el("next").disabled=page>=pages-1;
}
for(const k of [...filters,"search"])el(k).addEventListener("input",()=>{page=0;render()});
el("reset").onclick=()=>{for(const k of [...filters,"search"])el(k).value="";choice="all";page=0;render()};
for(const [id,delta] of [["previous",-1],["next",1]])el(id).onclick=()=>{page+=delta;render();el("heading").scrollIntoView()};
controls();render();
"""

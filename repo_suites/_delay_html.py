from __future__ import annotations

from typing import Any

from . import _regrade_html as html

Row = dict[str, Any]


def _case(row: Row) -> Row:
    grades, delay = row["grades"], row["delay_receipt"]
    files = row["original_files_sha256"]
    original, edited = grades["original"], grades["delayed_receipt"]
    timing = [delay[key] for key in ("original", "delayed_receipt")]
    return {
        "task": row["task"], "workflow": row["orchestration_mode"], "line": row["line"], "lines": row["lines"],
        "saved": row["stored_reward"], "control": original["grade"], "delayed": edited["grade"],
        "repeat": grades["repeat"]["grade"], "moved": delay["messages"], "delivered": row["deliveries"],
        "reads": [t["receipt_seq"] for t in timing], "pushes": [t["recipient_last_push_seq"] for t in timing],
        "timely": [t["timely_deliveries"] for t in timing], "failures": [original["failures"], edited["failures"]],
        "proof": {
            "Event log": files["events.jsonl"], "Git bundle": files["repo.bundle"], "Delayed log": edited["events_sha256"],
            "Original head": original["event_head"], "Delayed head": edited["event_head"],
            "Saved verifier": row["historical_verifier_sha256"], "Current verifier": row["current_verifier_sha256"],
            "Grader source": row["grader_source_sha256"], "Image": row["image"], "Task definition": row["task_sha256"],
            "Configuration": row["config_sha256"], "Summary": files["summary.json"], "Reward": files["reward.json"],
        },
    }


def render(summary: dict[str, Any], cases: list[dict[str, Any]]) -> str:
    totals = summary["transitions"]
    assert len(cases) == summary["edits"] == sum(totals.values())
    changes = totals["10"] + totals["01"]
    headline = "No measured edits to compare."
    if len(cases) == 1:
        headline = "The delay changed the grade." if changes else "The grade stayed the same."
    elif cases:
        headline = f"{changes:,} of {len(cases):,} edits changed the grade."
    return html.document("Delayed receipts", BODY.replace("HEADLINE", headline), JS,
                         {"summary": summary, "cases": [_case(c) for c in cases]}, CSS)


BODY = """
<header><div class="wrap"><div class="eyebrow">Eval Lab &nbsp; / &nbsp; Message impact</div>
<h1>Did a later inbox read change the grade?</h1>
<p id="answer">HEADLINE</p>
<p>The edit moves one whole inbox read just after the recipient’s last push. The same messages arrive in both versions.</p>
<p>This tests the verifier. It cannot predict how agents would respond to a delay.</p><div id="numbers"></div></div></header>
<main class="wrap"><noscript>Enable JavaScript to explore this offline report.</noscript>
<section aria-labelledby="outcomes"><h2 id="outcomes">Control → delayed read</h2>
<p>The current verifier grades the unchanged log twice. Both controls must agree. The saved grade comes from the original run.</p>
<div id="cells" role="group" aria-label="Filter edits by grade change"></div>
<p class="note">One run can have several edits. Each starts from the same log. A delivery is timely if it precedes its recipient’s last push.</p>
<details class="panel"><summary id="tasks">Results by task</summary>
<table><caption>All measured edits, before filters. Select a task to inspect its edits.</caption>
<thead><tr><th scope="col">Task</th><th scope="col">Runs</th><th scope="col">Edits</th>
<th scope="col">Lost credit</th><th scope="col">Gained credit</th></tr></thead><tbody id="tasklist"></tbody></table></details>
<details class="panel"><summary id="excluded">Input records and verifier history</summary>
<div id="notes"></div><div id="reasons"></div><p id="limit"></p></details></section>
<section aria-labelledby="heading"><div class="controls"><h2 id="heading" tabindex="-1">Inspect edits</h2>
<button id="reset">Clear filters</button></div>
<div class="controls fields">
<label>Task<select id="task"><option value="">All tasks</option></select></label>
<label>Timely deliveries left<select id="scope"><option value="">Any number</option>
<option value="none">None left</option><option value="some">Some left</option></select></label>
<label>Evidence<select id="evidence"><option value="">All evidence</option><option value="different">Saved grade differs</option>
<option value="unknown">Saved verifier unknown</option><option value="changed">Verifier changed</option>
<option value="same">Same verifier</option></select></label>
<label>Input line or hash<input type="search" id="search" maxlength="72" placeholder="#14 or hash prefix"></label></div>
<p id="count" role="status"></p><div id="results"></div>
<div class="controls pages" id="pages"><button id="prev">Previous</button><span id="page" role="status"></span><button id="next">Next</button></div>
</section><footer>Line numbers start at 1 in the input JSONL file. Hashes identify the supplied records.
They cannot authenticate the source. This offline report omits message text and agent logs.</footer></main>
"""

CSS = """
#answer{font-size:1.18rem;font-weight:700;color:var(--teal);margin:18px 0 10px}
.metric b{line-height:1.25}.note,#count,caption{font-size:.9rem;color:var(--muted)}
#cells{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:18px 0 12px}
#cells button{display:grid;text-align:left;gap:5px;padding:14px;font-size:1rem}
#cells b{font-size:1.45rem;line-height:1.15}#cells small{font-weight:450}
#cells button[aria-pressed=false]:not(:disabled) b{color:var(--teal)}
.panel{padding:14px 16px;margin:12px 0;overflow-wrap:anywhere}.panel summary{color:var(--teal)}
.panel th:first-child{width:40%}.panel th:not(:first-child),.panel td{text-align:right}
.panel button{text-align:left;color:var(--teal);padding:8px 0;border:0;overflow-wrap:anywhere;max-width:100%;text-decoration:underline}
caption{text-align:left;margin:4px 0 8px}#reasons{display:block}.panel p{font-size:.92rem}
#heading{scroll-margin:20px}section+section{margin-top:30px}.fields{grid-template-columns:1.2fr 1fr 1.1fr 1fr}
#results .edit>summary{grid-template-columns:minmax(0,1.5fr) repeat(3,minmax(0,.45fr)) minmax(0,.7fr) 1rem;gap:10px}
#results .edit>summary::after{content:"+";font-size:1.2rem;color:var(--teal)}
#results .edit[open]>summary::after{content:"−"}#results .edit[open]{border-color:var(--teal)}
.edit small{display:block;line-height:1.45;font-size:.82rem}.edit[open] .readout{border-top:1px solid var(--line)}
#results .proof summary{display:list-item;padding:12px}.proof dl{padding:0 12px 12px;margin:0}
.readout{font-size:.93rem;overflow-wrap:anywhere}.readout th:first-child{width:45%}.readout th,.readout td{padding:8px 3px}
.warn{color:var(--warm)}[hidden]{display:none!important}button,select,input{min-height:44px}
:focus-visible{outline:3px solid var(--teal);outline-offset:3px}
@media(max-width:760px){.fields,#cells{grid-template-columns:repeat(2,minmax(0,1fr))}
#results .edit>summary{grid-template-columns:repeat(3,minmax(0,1fr)) 1rem;gap:8px;padding:12px}
.edit>summary>:first-child,.edit>summary>:nth-child(5){grid-column:1/4}
.edit>summary>:nth-child(5) small{display:inline;margin-right:8px}
#results .edit>summary::after{grid-area:1/4}.panel{padding:12px}.panel th:first-child{width:34%}
.panel th,.panel td{font-size:.78rem;padding:7px 2px}.panel button{font-size:.84rem}}
@media(max-width:405px){.fields{grid-template-columns:1fr}.panel th:first-child{width:30%}.panel th{font-size:.72rem}}
"""

JS = """
"use strict";
const el=id=>document.getElementById(id), {summary:s,cases}=JSON.parse(el("receipts").textContent);
function add(parent,tag,text,style){
 const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(style)n.className=style;parent.append(n);return n;
}
const fmt=n=>n.toLocaleString("en-US"), grade=n=>n?"Pass":"Fail", move=r=>String(r.control)+r.delayed;
const scope=r=>r.timely[1]?"some":"none", different=r=>r.control!==r.saved;
const verifier=r=>!r.proof["Saved verifier"]?"unknown":r.proof["Saved verifier"]===r.proof["Current verifier"]?"same":"changed";
const runCount=rows=>new Set(rows.map(r=>r.proof["Event log"]+r.proof["Git bundle"])).size;
const groups=new Map(), limit=12, filters=["task","scope","evidence","search"];
let choice="",page=0;
function overview(){
 el("limit").textContent=s.limitation;
 const full=cases.filter(r=>scope(r)==="none").length;
 for(const [label,n] of [["Distinct runs",s.runs],["Measured edits",s.edits],["No timely deliveries left",full],["Some still timely",s.edits-full]]){
  const box=add(el("numbers"),"div",label,"metric");add(box,"b",fmt(n));
 }
 for(const [key,label] of [["10","Lost credit"],["11","Kept credit"],["01","Gained credit"],["00","Still failed"]]){
  const b=add(el("cells"),"button",label);b.dataset.move=key;b.disabled=!s.transitions[key];
  add(b,"b",fmt(s.transitions[key]));add(b,"small",grade(+key[0])+" → "+grade(+key[1]));
  b.onclick=()=>{choice=choice===key?"":key;draw(0)};
 }
 for(const r of cases){if(!groups.has(r.task))groups.set(r.task,[]);groups.get(r.task).push(r)}
 el("tasks").textContent+=" · "+fmt(groups.size);
 for(const name of [...groups.keys()].sort()){
  const rows=groups.get(name),row=add(el("tasklist"),"tr");
  const cell=add(row,"th");cell.scope="row";const btn=add(cell,"button",name);
  for(const n of [runCount(rows),rows.length,...["10","01"].map(k=>rows.filter(r=>move(r)===k).length)])add(row,"td",fmt(n));
  add(el("task"),"option",name).value=name;
  btn.onclick=()=>{reset();el("task").value=name;draw(0);focusHeading()};
 }
 el("excluded").textContent+=" · "+fmt(s.lines)+(s.lines===1?" input line":" input lines");
 const note=text=>add(el("notes"),"p",text);
 note("Unmeasured lines · "+fmt(s.unmeasured)+". Extra copies · "+fmt(s.duplicate_copies)+". Conflicting lines · "+fmt(s.conflicting_line_count)+".");
 note("Distinct runs with a different saved grade · "+fmt(s.recorded_mismatches)+". Verifier changed · "+
  fmt(s.changed_historical_verifier)+". Saved verifier unknown · "+fmt(s.unknown_historical_verifier)+".");
 if(s.conflicting_lines.length)note("Conflicts excluded on lines "+s.conflicting_lines.map(v=>v.join(", ")).join(" / ")+".");
 if(s.unmeasured)add(el("reasons"),"strong","Reasons for unmeasured lines");
 for(const [reason,n] of Object.entries(s.reasons))add(el("reasons"),"p",fmt(n)+" · "+reason.replaceAll("_"," "));
}
function detail(card,r){
 if(card.children.length>1)return;
 const box=add(card,"div",undefined,"readout");
 add(box,"p","The read moved "+fmt(r.moved)+(r.moved===1?" message":" messages")+" past the last push. "+
  "Total messages delivered · "+fmt(r.delivered)+". Repeated control · "+grade(r.repeat)+".");
 const table=add(box,"table"),head=add(add(table,"thead"),"tr");
 table.createCaption().textContent="Event numbers follow hub order. Timely means before each recipient’s last push.";
 for(const label of ["Measurement","Control","Delayed"])add(head,"th",label).scope="col";
 const body=add(table,"tbody");
 for(const [label,values] of [["Inbox read event",r.reads],["Last push event",r.pushes],["Timely deliveries",r.timely],["Failures",r.failures]]){
  const row=add(body,"tr");add(row,"th",label).scope="row";for(const n of values)add(row,"td",fmt(n));
 }
 if(different(r))add(box,"p","The saved grade differs from the unchanged control.","warn");
 add(box,"p",{"same":"The verifier hashes match.","unknown":"The saved verifier hash is unknown.",
  "changed":"The verifier hash differs from the recorded one."}[verifier(r)]);
 const proof=add(box,"details",undefined,"proof");add(proof,"summary","Source lines and SHA-256 hashes");
 const list=add(proof,"dl");add(list,"dt","Input lines");add(list,"dd",r.lines.join(", "));
 for(const [name,hash] of Object.entries(r.proof)){add(list,"dt",name);add(add(list,"dd"),"code",hash||"Unknown")}
}
function show(r){
 const card=add(el("results"),"details",undefined,"edit"),header=add(card,"summary");
 const name=add(header,"span",r.task);
 add(name,"small","Line "+r.line+" · Read "+r.reads[0]+" · "+(r.workflow||"Unknown workflow"));
 for(const [key,label] of [["saved","Saved"],["control","Control"],["delayed","Delayed"]]){
  const box=add(header,"span",undefined,r[key]?"pass":"failed");add(box,"small",label);add(box,"b",grade(r[key]));
 }
 const t=add(header,"span");add(t,"small","Timely");add(t,"b",r.timely.map(fmt).join(" → "));
 card.ontoggle=()=>{if(card.open)detail(card,r)};
}
function matches(r,q){
 const proof=el("evidence").value;
 if(choice&&choice!==move(r)||el("task").value&&el("task").value!==r.task||el("scope").value&&el("scope").value!==scope(r))return false;
 if(proof&&(proof==="different"?!different(r):proof!==verifier(r)))return false;
 return !q||r.lines.some(n=>"#"+n===q)||(!q.startsWith("#")&&(r.lines.some(n=>String(n)===q)||
  Object.values(r.proof).some(v=>v&&v.startsWith(q))));
}
function draw(index){
 const q=el("search").value.trim().toLowerCase(),rows=cases.filter(r=>matches(r,q));
 for(const b of el("cells").children)b.setAttribute("aria-pressed",String(b.dataset.move===choice));
 page=index;el("results").replaceChildren();rows.slice(page*limit,(page+1)*limit).forEach(show);
 el("count").textContent="Matching edits · "+fmt(rows.length)+" of "+fmt(s.edits)+". Distinct runs · "+fmt(runCount(rows));
 if(!rows.length)add(el("results"),"p",cases.length?"No matches. Clear filters to see every edit.":"No measured edits in this file.");
 const pages=Math.ceil(rows.length/limit);el("pages").hidden=pages<=1;
 el("page").textContent="Page "+(page+1)+" of "+pages;el("prev").disabled=!page;el("next").disabled=page+1>=pages;
}
function reset(){choice="";for(const k of filters)el(k).value=""}
function focusHeading(){el("heading").focus({preventScroll:true});el("heading").scrollIntoView()}
overview();draw(0);
for(const k of filters)el(k).addEventListener(k==="search"?"input":"change",()=>draw(0));
el("reset").onclick=()=>{reset();draw(0)};
el("prev").onclick=()=>{draw(page-1);focusHeading()};el("next").onclick=()=>{draw(page+1);focusHeading()};
"""

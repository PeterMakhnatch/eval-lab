from __future__ import annotations

from typing import Any

from . import _regrade_html as html


def render(summary: dict[str, Any], cases: list[dict[str, Any]]) -> str:
    assert summary["traced"] == len(cases)
    return html.document("Review timeline", BODY, JS, {"summary": summary, "cases": cases}, CSS)


BODY = """
<header><div class="wrap"><div class="eyebrow">Eval Lab &nbsp; / &nbsp; Saved review traces</div>
<h1>Which event changed the result?</h1>
<p>Each point shows the grade if the run had ended at that event. The last point replays the recorded close.</p>
<div id="numbers"></div><p id="coverage"></p>
</div></header>
<main class="wrap"><noscript>Enable JavaScript to inspect the saved receipts.</noscript>
<section aria-labelledby="split"><h2 id="split">Compare workflows</h2>
<p>Choose a workflow to inspect its traces. A grade can stay the same while individual checks fail or recover.</p>
<div id="workflows"></div><div id="warnings" role="status"></div>
<details id="omissions"><summary id="excluded"></summary><div id="reasons"></div></details>
</section>
<section aria-labelledby="heading">
<div class="controls"><h2 id="heading">Review timelines</h2><button id="reset">Clear filters</button></div>
<div class="controls" id="cells" role="group" aria-label="Select a change"></div>
<div class="controls fields">
<label>Workflow<select id="workflow"><option value="">All workflows</option></select></label>
<label>Task<select id="task"><option value="">All tasks</option></select></label>
<label>Find a seat, check, event or hash<input type="search" id="search" placeholder="For example, task_done" maxlength="160"></label>
</div>
<p id="count" role="status"></p><div id="results"></div>
<div class="controls pages"><button id="prev">Previous</button><span id="page"></span><button id="next">Next</button></div>
</section>
<footer>Line numbers refer to the input JSONL file. Counts include repeated receipts.
The timeline shows event order. It cannot show that a reviewer or a teammate caused a change.
Hashes identify the evidence supplied by the caller. This report does not authenticate the sender.</footer></main>
"""

CSS = """
#workflows{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(230px,100%),1fr));gap:12px;margin:16px 0}
#workflows button{display:grid;gap:5px;text-align:left;overflow-wrap:anywhere;padding:15px}
#workflows strong{font-size:1.04rem}#workflows span{font-size:.9rem}#workflows small{font-weight:500}
#warnings p,.notice{color:var(--warm);font-weight:600}#omissions{margin:18px 0}
.fields{grid-template-columns:1fr 1fr 1.5fr}#results summary small{overflow-wrap:anywhere;max-width:21rem}
#results details[open]{border-color:var(--teal)}#results summary{grid-template-columns:7.2rem 1fr auto}
#results small,.readout{overflow-wrap:anywhere}#results .badge{min-width:0;font-size:.86rem}
#results a{color:var(--teal);font-size:.88rem}.timeline{list-style:none;margin:12px 0;padding:0}
.timeline li{border-left:2px solid var(--line);padding:10px 12px 12px;position:relative;margin-left:5px}
.timeline li::before{content:"";position:absolute;left:-5px;top:18px;width:8px;height:8px;border-radius:100%;background:var(--muted)}
.timeline .move{background:var(--tint);border-color:var(--teal)}.timeline .move::before{background:var(--teal)}
.timeline li:last-child{border-bottom:1px solid var(--line)}.event{display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}
.event strong{flex:1 0 38%}.event small{font-size:.82rem;color:var(--muted)}.event b{font-size:.94rem}
.timeline p{margin:5px 0 0;font-size:.91rem}.timeline .notice{font-weight:600}
#results .proof{display:grid;grid-template-columns:1fr;gap:5px;margin:8px 0 16px}
#results .readout button{font-size:.86rem;padding:7px 10px}
@media(max-width:690px){.fields{grid-template-columns:1fr 1fr}.fields label:last-child{grid-column:1/-1}
#results summary{grid-template-columns:6.5rem 1fr}#results summary small{grid-column:1/-1}
.event{gap:4px 8px}.event small{flex-basis:100%}}
"""

JS = """
"use strict";
const el=id=>document.getElementById(id);
const {summary:s,cases}=JSON.parse(el("receipts").textContent);
const c=s.counts, limit=12, fmt=n=>n.toLocaleString("en-US");
const grade=x=>x===null?"Missing":x?"Pass":"Fail";
const workflow=x=>x.mode+" · "+(x.orchestration_mode||"unspecified");
const changed=x=>x.grade_changes.length>0;
const hidden=x=>x.check_change_without_grade_change||x.failure_change_without_grade_change;
const different=x=>x.original_reward!==x.final;
const moved=e=>e.grade_changed||Object.keys(e.changed_checks).length||e.failures_added||e.failures_cleared;
const groups=[
 ["all","All traces",()=>true],["changed","Grade changed",changed],["flat","Checks or failures only",hidden],
 ["again","Multiple grade changes",x=>x.grade_changes.length>1],["record","Recorded grade differs",different],
 ["copies","Repeated evidence",x=>x.copies>1]
];
let page=0, active="all", pinned=null;
function add(parent,tag,text,cls){
 const n=document.createElement(tag);if(text!==undefined)n.textContent=text;
 if(cls)n.className=cls;parent.append(n);return n;
}
function filters(){
 const list=[...new Set(cases.map(workflow))].sort();
 for(const v of list)add(el("workflow"),"option",v).value=v;
 for(const v of [...new Set(cases.map(x=>x.task))].sort())add(el("task"),"option",v).value=v;
 const root=el("workflows");
 for(const w of s.workflows.slice(0,12)){
  const b=add(root,"button"),v=workflow(w),n=w.counts;
  add(b,"strong",v);add(b,"span",fmt(n.grade_changed)+" of "+fmt(n.traced)+" changed grade");
  add(b,"small",fmt(n.no_grade_change.either)+" changed checks or failures only");
  b.dataset.workflow=v;
  b.onclick=()=>{reset();el("workflow").value=v;refresh();el("heading").scrollIntoView()};
 }
 if(s.workflows.length>12)add(root,"p","Use the workflow filter to see every workflow.");
 for(const [key,label,test] of groups){
  const b=add(el("cells"),"button",label+" · "+fmt(cases.filter(test).length));
  b.dataset.key=key;b.onclick=()=>{active=key;refresh()};
 }
}
function overview(){
 for(const [value,text] of [[c.traced,"Measured traces"],[c.grade_changed,"Grade changed"],
   [c.no_grade_change.either,"Checks or failures only"],[c.recorded_close_differs,"Recorded grade differs"]]){
  const card=add(el("numbers"),"div",undefined,"metric");add(card,"b",fmt(value));add(card,"span",text);
 }
 el("coverage").textContent=fmt(s.lines)+" receipts · "+fmt(s.duplicates.unique_evidence)+" distinct event and Git bundle pairs";
 const warn=t=>add(el("warnings"),"p",t);
 if(s.duplicates.extra_copies)warn(fmt(s.duplicates.extra_copies)+" extra copies · "+fmt(s.duplicates.conflicting)+" conflicting groups");
 if(s.builds.length>1)warn("These counts combine "+s.builds.length+" grader builds. Check each trace before comparing.");
 if(s.mixed_verifiers.length)warn("The same task and workflow appear with different verifier fingerprints.");
 el("excluded").textContent=fmt(s.unmeasured)+" unmeasured · "+fmt(s.synthetic_excluded)+" synthetic examples excluded";
 for(const [reason,n] of Object.entries(s.reasons))add(el("reasons"),"p",reason+" · "+fmt(n));
 if(!s.unmeasured&&!s.synthetic_excluded)el("omissions").hidden=true;
}
function eventRow(ul,e,i){
 const step=add(ul,"li",undefined,moved(e)?"move":undefined),line=add(step,"div",undefined,"event");
 add(line,"strong","#"+e.event+" · "+e.kind);
 add(line,"small",[e.seat||"System",i===0?"Start":e.source==="recorded_close"?"Final replay":
   e.refs_changed?"Git refs changed":"Git refs unchanged"].join(" · "));
 add(line,"b",grade(e.grade)+(e.grade_changed?" · grade changed":""),e.grade?"pass":"failed");
 const changes=Object.entries(e.changed_checks).map(([name,x])=>name+" "+grade(x.before)+" → "+grade(x.after));
 const checks=Object.entries(e.checks).map(([name,v])=>name+" "+grade(v));
 let delta=[];
 if(e.failures_added)delta.push("+"+e.failures_added+" added");
 if(e.failures_cleared)delta.push("−"+e.failures_cleared+" cleared");
 const note=fmt(e.failure_count)+(e.failure_count===1?" failure":" failures")+(delta.length?" · "+delta.join(" · "):"");
 add(step,"p",note,delta.length?"notice":undefined);
 if(changes.length)add(step,"p",changes.join(" · "),"notice");
 if(i===0||changes.length||e.source==="recorded_close")add(step,"p",checks.length?"Checks now · "+checks.join(" · "):"No check details");
}
function expand(card,r){
 const box=add(card,"div",undefined,"readout");
 add(box,"p","Recorded "+grade(r.original_reward)+" · Final replay "+grade(r.final)+
   (different(r)?" · Original verifier equivalence unknown":""),different(r)?"notice":undefined);
 const bounds=r.boundary==="explicit_event"?"Selected event":"Inferred review start";
 add(box,"p",bounds+" · #"+r.from_event+" through #"+r.through_event+" · "+fmt(r.events.length)+" events");
 const toggle=add(box,"button",""),list=add(box,"ol",undefined,"timeline");
 let compact=false;
 function fill(){
  toggle.textContent=compact?"Show every event":"Show changes and endpoints";
  toggle.setAttribute("aria-pressed",String(compact));list.replaceChildren();
  r.events.forEach((e,i)=>{if(!compact||!i||i===r.events.length-1||moved(e))eventRow(list,e,i)});
 }
 toggle.onclick=()=>{compact=!compact;fill()};fill();
 const proof=add(box,"dl",undefined,"proof");
 const build=s.builds.find(b=>b.id===r.build);
 for(const [k,v] of [["Event head",r.event_head],["Verifier",r.verifier],["Git bundle",r.evidence[1]],
     ["Events file",r.evidence[0]],["Grader source",build.grader_source_sha256],["Image",build.image]]){
   add(proof,"dt",k);add(add(proof,"dd"),"code",v);
 }
 add(box,"a","Link to line "+r.line).href="#line-"+r.line;
}
function show(r){
 const card=add(el("results"),"details"),title=add(card,"summary");
 card.id="line-"+r.line;
 add(title,"span",grade(r.before)+" → "+grade(r.final),"state "+(r.before>r.final?"failed":changed(r)?"changed":""));
 add(title,"span",r.task);
 let tags=[workflow(r),"Line "+r.line];
 if(changed(r))tags.push("First change #"+r.grade_changes[0]);
 if(hidden(r))tags.push("Evidence changed");
 if(r.copies>1)tags.push("Repeated");
 add(title,"small",tags.join(" · "));
 card.ontoggle=()=>{if(card.open&&card.children.length===1)expand(card,r)};
 if(pinned===r.line){expand(card,r);card.open=true}
}
function draw(){
 const query=el("search").value.trim().toLowerCase(),mode=el("workflow").value,task=el("task").value;
 const [,label,test]=groups.find(([key])=>key===active);
 const rows=cases.filter(r=>test(r)&&(!mode||mode===workflow(r))&&(!task||r.task===task)&&
  (!query||JSON.stringify(r).toLowerCase().includes(query)));
 const max=Math.max(1,Math.ceil(rows.length/limit));page=Math.max(0,Math.min(page,max-1));
 for(const b of el("cells").children)b.setAttribute("aria-pressed",String(active===b.dataset.key));
 for(const b of el("workflows").querySelectorAll("button"))b.setAttribute("aria-pressed",String(mode===b.dataset.workflow));
 el("count").textContent=label+" · "+fmt(rows.length)+" matching "+(rows.length===1?"trace":"traces");
 el("results").replaceChildren();
 if(active==="record")add(el("results"),"p","Arrows compare the start with the final replay. Open a trace for the recorded grade.");
 if(!rows.length)add(el("results"),"p",cases.length?"No traces match. Clear the filters or change the search.":"No measured traces in this file.");
 rows.slice(page*limit,(page+1)*limit).forEach(show);
 el("page").textContent="Page "+(page+1)+" of "+max;
 el("prev").disabled=page===0;el("next").disabled=page+1===max;
}
function reset(){active="all";el("search").value="";el("workflow").value="";el("task").value=""}
function clearPin(){
 pinned=null;
 if(location.hash.startsWith("#line-"))history.replaceState(null,"",location.href.split("#")[0]);
}
function refresh(){clearPin();page=0;draw()}
function move(delta){clearPin();page+=delta;draw();el("heading").scrollIntoView()}
function jump(){
 const target=location.hash.match(/^#line-([0-9]{1,4})$/);
 const n=target?cases.findIndex(r=>r.line===Number(target[1])):-1;
 if(n<0){pinned=null;draw();return}
 reset();page=Math.floor(n/limit);pinned=cases[n].line;draw();el("line-"+pinned).scrollIntoView();
}
overview();filters();
el("reset").onclick=()=>{reset();refresh()};
el("prev").onclick=()=>move(-1);el("next").onclick=()=>move(1);
el("workflow").onchange=refresh;el("task").onchange=refresh;el("search").oninput=refresh;
window.addEventListener("hashchange",jump);jump();
"""

from __future__ import annotations

from . import _regrade_html as html
from .replay import Row


def render(report: Row, cases: list[Row]) -> str:
    assert report["compared"] == len(cases)
    return html.document("Review outcomes", BODY, JS, {"summary": report, "cases": cases}, EXTRA)


BODY = """
<header><div class="wrap"><div class="eyebrow">Eval Lab &nbsp; / &nbsp; Recorded trials</div>
<h1>What changed after review?</h1>
<p>The current verifier grades the last event before the inferred review start and the final submission.</p>
<p id="coverage"></p><p id="duplicates" hidden></p><div id="numbers"></div></div></header>
<main class="wrap"><noscript>Enable JavaScript to inspect this local report.</noscript>
<section id="split" aria-labelledby="split-title" hidden>
<h2 id="split-title">Where did grades change?</h2>
<p>Choose a workflow to see all its trials. The arrows compare the score before review with the final replay.</p>
<div id="workflows"></div>
</section>
<section id="history" aria-labelledby="history-title" hidden>
<h2 id="history-title">Did the final replay match the recorded grade?</h2>
<p id="historical-count"></p><p id="directions"></p>
</section>
<details id="omissions"><summary id="excluded"></summary><div id="reasons"></div></details>
<section aria-labelledby="heading">
<div class="controls"><h2 id="heading">Inspect the evidence</h2><button id="reset">Clear filters</button></div>
<div id="cells" class="controls" role="group" aria-label="Compare outcomes"></div>
<div class="controls fields">
<label>Workflow<select id="mode"><option value="">All workflows</option></select></label>
<label>Task<select id="task"><option value="">All tasks</option></select></label>
<label>Search evidence<input type="search" id="search" placeholder="Check, failure or hash" maxlength="256"></label>
</div>
<p id="count" aria-live="polite"></p><div id="results"></div>
<div class="controls pages"><button id="prev">Previous</button><span id="page"></span><button id="next">Next</button></div>
</section><footer>The main counts include each measured directory once. A separate count groups copies with the same events and Git bundle. A change in grade does not prove that the reviewer caused it.
Batch positions start at 1. The report reads saved receipts and does not rerun code or verify the original bundles.</footer></main>
"""

EXTRA = """
#workflows{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(230px,100%),1fr));gap:12px;margin:14px 0 24px}
#workflows button{padding:15px;text-align:left;display:grid;gap:7px;align-content:start}
#workflows span{font-size:.9rem}#workflows small{font-weight:500}#workflows strong{font-size:1rem}
#history{border-left:3px solid var(--warm);padding:3px 16px;margin:14px 0 26px}
#history p,#history h2{margin:5px 0}#history h2{font-size:1.04rem}#directions{font-size:.9rem}
.fields{grid-template-columns:1fr 1.35fr 1.4fr}#results .state{font-weight:650}
#results .readout p{overflow-wrap:anywhere}#results summary small{text-align:right}
#results .regressed,#duplicates,#results .twin{color:var(--warm)}
#reasons div{padding-top:9px}.readout li{overflow-wrap:anywhere}.readout ul{margin:5px 0 15px;padding-left:20px}
@media(max-width:640px){.fields{grid-template-columns:1fr 1fr}.fields label:last-child{grid-column:1/-1}
#results summary small{text-align:left}#results summary{grid-template-columns:6.3rem minmax(0,1fr)}}
"""

JS = """
"use strict";
const byId=id=>document.getElementById(id);
const {summary:s,cases}=JSON.parse(byId("receipts").textContent);
const fmt=x=>x.toLocaleString("en-US");
const outcome=x=>x===1?"Pass":x===0?"Fail":"Missing";
const changed=r=>r.before!==r.final;
const scored=r=>r.original_reward===0||r.original_reward===1;
const mismatch=r=>scored(r)&&r.original_reward!==r.final;
const hidden=r=>!changed(r)&&r.changed;
const labels={"review-loop":"Code review","falsify-loop":"Solo + probes","team-falsify":"Team + probes"};
const dup=s.duplicate_evidence||{repeated:[]},twins=new Map();
const positions=ids=>ids.slice(0,15).map(p=>"#"+p).join(", ")+(ids.length>15?" and "+fmt(ids.length-15)+" more":"");
for(const g of dup.repeated)for(const p of g.positions)twins.set(p,g);
const groups=[
 ["changed","Grade changed",changed],
 ["hidden","Same grade, different evidence",hidden],
 ["mismatch","Recorded grade differs",mismatch],
 ["revised","Later push",r=>r.later>0],
 ["repeated","Repeated evidence",r=>twins.has(r.index)],
 ["all","All compared",()=>true]
];
const o=s.outcomes, limit=25;
let active=cases.some(changed)?"changed":cases.some(hidden)?"hidden":"all", page=0;
function add(parent,tag,value,cls){
 const el=document.createElement(tag);
 if(value!==undefined)el.textContent=value;
 if(cls)el.className=cls;
 parent.appendChild(el);return el;
}
function setup(){
 byId("coverage").textContent=fmt(s.directories)+" directories · "+fmt(s.compared)+" compared · "+fmt(s.distinct_summaries)+" distinct compared summaries";
 for(const [name,value] of [["Pass → Fail",o.regressed],["Fail → Pass",o.improved],["Pass → Pass",o.still_passed],["Fail → Fail",o.still_failed]]){
  const item=add(byId("numbers"),"div",undefined,"metric");add(item,"b",fmt(value));add(item,"span",name);
 }
 byId("excluded").textContent=fmt(s.unmeasured)+" unmeasured · Excluded from grade counts";
 if(!s.unmeasured)byId("omissions").hidden=true;
 for(const [name,count] of Object.entries(s.reasons))add(byId("reasons"),"div",fmt(count)+" · "+name);
 if(dup.repeated.length){
  const u=dup.unique_outcomes,box=byId("duplicates");box.hidden=false;
  box.textContent=fmt(dup.extra_copies)+(dup.extra_copies===1?" extra directory repeats":" extra directories repeat")+" the same events and Git bundle at positions "+
   dup.repeated.slice(0,20).map(g=>positions(g.positions)+(g.conflicts.length?" (different "+g.conflicts.join(", ")+")":g.compared?" (same grade evidence)":" (unmeasured)")).join(" · ")+
   (dup.repeated.length>20?" · "+fmt(dup.repeated.length-20)+" more groups":"")+
   ". Distinct records with a grade · "+fmt(dup.unique_compared)+" · Pass → Fail "+fmt(u.regressed)+" · Fail → Pass "+fmt(u.improved)+
   " · Pass → Pass "+fmt(u.still_passed)+" · Fail → Fail "+fmt(u.still_failed)+" · Excluded due to conflicting evidence "+fmt(dup.conflicting)+".";
 }
 if(s.workflows?.length){
  byId("split").hidden=false;
  for(const w of s.workflows){
   const name=w.workflow,b=add(byId("workflows"),"button"),g=w.outcomes;
   b.dataset.workflow=name;
   add(b,"strong",labels[name]+" · "+fmt(w.compared));
   add(b,"span","Pass → Fail "+fmt(g.regressed)+" · Fail → Pass "+fmt(g.improved));
   add(b,"small",fmt(w.same_score_changed_checks_or_failures)+" changed checks or failures only");
   b.onclick=()=>{
    active="all";byId("mode").value=name;byId("task").value="";byId("search").value="";
    refresh();byId("heading").scrollIntoView();
   };
  }
 }
 const h=s.historical_parity;
 if(h&&s.compared){
  const d=h.directions;
  byId("history").hidden=false;
  byId("historical-count").textContent=fmt(h.matched)+" matched · "+fmt(h.mismatched)+" differed · "+
    fmt(h.unavailable)+" missing recorded grade";
  byId("directions").textContent=h.available?
    "Recorded fail, replay pass "+fmt(d.recorded_0_replayed_1)+" · Recorded pass, replay fail "+fmt(d.recorded_1_replayed_0)+
    ". This comparison alone cannot explain a change.":"These receipts only support the before and after comparison.";
 }
 for(const [key,label,test] of groups){
  if(key==="mismatch"&&!h?.available)continue;
  if(key==="repeated"&&!twins.size)continue;
  const b=add(byId("cells"),"button",label+" · "+fmt(cases.filter(test).length));
  b.dataset.key=key;b.onclick=()=>{active=key;refresh()};
 }
 for(const id of ["mode","task"]){
  for(const value of [...new Set(cases.map(r=>r[id]))].sort()){
   const opt=add(byId(id),"option",id==="mode"?labels[value]:value);opt.value=value;
  }
  byId(id).onchange=refresh;
 }
 byId("search").oninput=refresh;
 byId("reset").onclick=()=>{for(const k of ["mode","task","search"])byId(k).value="";active="all";refresh()};
 byId("prev").onclick=()=>move(-1);byId("next").onclick=()=>move(1);
}
function checks(parent,r){
 const table=add(parent,"table"),head=add(add(table,"thead"),"tr");
 for(const v of ["Check","Earlier","Final"])add(head,"th",v);
 const body=add(table,"tbody");
 for(const name of [...new Set([...Object.keys(r.left),...Object.keys(r.right)])].sort()){
  const tr=add(body,"tr");add(tr,"td",name);
  for(const v of [r.left,r.right]){
   const score=Object.hasOwn(v,name)?Number(v[name]):null;
   add(tr,"td",outcome(score),score===1?"pass":score===0?"failed":"");
  }
 }
}
function show(r){
 const card=add(byId("results"),"details"),title=add(card,"summary");
 const grade=outcome(r.before)+" → "+outcome(r.final);
 add(title,"span",grade,"state "+(r.before>r.final?"regressed":changed(r)?"changed":""));
 add(title,"span",r.task);add(title,"small",labels[r.mode]+" · #"+r.index+(hidden(r)?" · Evidence changed":"")+(twins.has(r.index)?" · Repeated evidence":"")+
   (mismatch(r)?" · Recorded grade differs":""));
 const box=add(card,"div",undefined,"readout");
 add(box,"p","Event "+r.seq+" · "+r.kind+" · Later pushes "+r.later+" · "+(r.same?"Same Git references":"Git references changed"));
 const history=r.historical_verifier?(r.historical_verifier===r.verifier?
  "Same verifier fingerprint":"Different verifier fingerprint"):"No recorded verifier fingerprint in receipt";
 add(box,"p","Recorded "+outcome(r.original_reward)+" · Final replay "+outcome(r.final)+" · "+history,mismatch(r)?"twin":undefined);
 const twin=twins.get(r.index);
 if(twin)add(box,"p","Same events and Git bundle as "+positions(twin.positions.filter(p=>p!==r.index))+
  (twin.conflicts.length?" · Differences in "+twin.conflicts.join(", "):" · Same grade evidence"),"twin");
 checks(box,r);
 const reasons=[["New failures",r.last.filter(x=>!r.first.includes(x))],["Cleared failures",r.first.filter(x=>!r.last.includes(x))],
                ["Present at both points",r.first.filter(x=>r.last.includes(x))]];
 for(const [label,items] of reasons){
  if(!items.length)continue;add(box,"strong",label);const list=add(box,"ul");
  for(const item of items)add(add(list,"li"),"code",item);
 }
 const dl=add(box,"dl");
 for(const [name,value] of [["Summary SHA-256",r.key],["Selected event hash",r.event],["Verifier SHA-256",r.verifier]]){
  add(dl,"dt",name);add(add(dl,"dd"),"code",value);
 }
}
function move(n){page+=n;draw();byId("heading").scrollIntoView()}
function refresh(){page=0;draw()}
function draw(){
 const [,label,test]=groups.find(([k])=>k===active);
 for(const b of byId("cells").children)b.setAttribute("aria-pressed",String(b.dataset.key===active));
 const term=byId("search").value.trim().toLowerCase(),mode=byId("mode").value,task=byId("task").value;
 for(const b of byId("workflows").children)b.setAttribute("aria-pressed",String(mode===b.dataset.workflow));
 const selected=cases.filter(r=>test(r)&&(!mode||r.mode===mode)&&(!task||r.task===task)&&(!term||JSON.stringify(r).toLowerCase().includes(term)));
 const count=selected.length,pages=Math.max(1,Math.ceil(count/limit));
 page=Math.min(Math.max(0,page),pages-1);byId("results").replaceChildren();
 byId("count").textContent=label+" · "+fmt(count)+" matching "+(count===1?"trial":"trials");
 if(active==="mismatch")add(byId("results"),"p","Row arrows still compare before review with the final replay. Open a row to see the recorded grade.");
 if(active==="hidden")add(byId("results"),"p","The grade stayed the same. At least one check result or failure reason changed.");
 if(!count)add(byId("results"),"p",cases.length?"No results for these filters.":"No measured pairs. Inspect the exclusions above.");
 for(const row of selected.slice(page*limit,page*limit+limit))show(row);
 byId("prev").disabled=page===0;byId("next").disabled=page+1>=pages;
 byId("page").textContent="Page "+(page+1)+" of "+pages;
}
setup();draw();
"""

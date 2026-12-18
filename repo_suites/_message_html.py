from __future__ import annotations

from typing import Any

from . import _regrade_html as html


def _headline(summary: dict[str, Any]) -> str:
    groups = summary["patterns"]
    total = summary["unique"]
    losses = sum(groups[k] for k in ("100", "101", "110"))
    gains = sum(groups[k] for k in ("001", "010", "011"))
    changed = losses + gains
    assert 0 <= changed <= total and total == changed + groups["000"] + groups["111"]
    if not total:
        return "No distinct, measured runs to compare."
    noun = "run" if total == 1 else "runs"
    return (f"At least one removal changed the grade in {changed:,} of {total:,} {noun}. "
            f"{losses:,} lost credit and {gains:,} gained it.")


def render(summary: dict[str, Any], cases: list[dict[str, Any]]) -> str:
    assert summary["unique"] == len(cases) == sum(summary["patterns"].values())
    body = BODY.replace("REMOVAL_TOTALS", _headline(summary))
    return html.document("Message impact", body, JS, {"summary": summary, "cases": cases}, CSS)


BODY = """
<header><div class="wrap"><div class="eyebrow">Eval Lab &nbsp; / &nbsp; Message impact</div>
<h1>Do message records change the grade?</h1>
<p id="answer">REMOVAL_TOTALS</p><p id="kept" hidden></p><p id="text-outcomes" hidden></p><p id="limit"></p><p class="alert" id="cautions" hidden></p><div id="numbers"></div></div></header>
<main class="wrap"><noscript>Enable JavaScript to inspect the saved comparisons.</noscript>
<section id="cells" aria-labelledby="patterns">
<div class="controls"><h2 id="patterns">Grade patterns</h2><button data-pattern="all">All runs</button></div>
<p>Each pattern compares the full log with two ways of removing message events. Choose a pattern to inspect its runs.</p>
<div class="band legend" aria-hidden="true"><span>Full log</span><span>Sends only</span><span>No messages</span><span>Pattern</span><span>Runs</span></div>
<div id="groups" role="group" aria-label="Filter by grade pattern"></div></section>
<section id="kind-edits" hidden aria-labelledby="edits-title">
<h2 id="edits-title">Did the tag matter?</h2>
<p id="tag-outcomes"></p>
<div id="paired" hidden><p id="paired-outcome"></p><div class="pair-options" role="group" aria-label="Filter original passes tested with both edits">
<button data-pair="110">Tag only<b></b></button><button data-pair="101">Text only<b></b></button>
<button data-pair="100">Either edit<b></b></button><button data-pair="111">Neither edit<b></b></button>
</div><p class="scope">Each edit started from the original log. The verifier saw the same code and delivery events in both tests.</p></div>
</section>
<div class="notes"><details id="guide"><summary>Controls and glossary</summary>
<dl><dt>Full log and repeat</dt><dd>The current verifier grades the unedited log twice. The results must match.</dd>
<dt>Sends only</dt><dd>Remove receive events. Sends remain in the log. A single receive can deliver several messages.</dd>
<dt>No messages</dt><dd>Remove both send and receive events. Keep all other actions and code fixed.</dd>
<dt>Pattern</dt><dd>Read left to right. 1 means pass and 0 means fail. The repeat and optional text and tag edits sit outside this pattern.</dd>
<dt>Text replaced</dt><dd>Replace the text of each send with one fixed marker. Keep send and receive events. This edit tests one replacement.</dd>
<dt>Tags changed</dt><dd>Change every contract send to ordinary. Keep the text and all delivery events. A run without a contract send has no tag result.</dd>
<dt>Stored grade</dt><dd>The reward saved with the run. A difference alone cannot identify which verifier was right.</dd></dl></details>
<details id="omissions"><summary id="excluded"></summary><div id="reasons"></div><p id="scope"></p></details></div>
<section aria-labelledby="heading">
<div class="controls"><h2 id="heading" tabindex="-1">Inspect runs</h2><button id="reset">Clear filters</button></div>
<div class="controls fields"><label>Search tasks or lines<input id="search" type="search" placeholder="Task name or #952" maxlength="160"></label>
<label class="flag"><input id="different" type="checkbox">Stored grade differs</label></div>
<div class="selectors">
<label>Workflow<select id="workflow"><option value="">All workflows</option></select></label>
<label id="replacement" hidden>Text replaced<select id="transition"><option value="">All runs</option>
<option value="10">Pass → Fail</option><option value="11">Pass → Pass</option><option value="00">Fail → Fail</option>
<option value="01">Fail → Pass</option><option value="none">No text test</option></select></label>
<label id="tags" hidden>Tags changed<select id="tag-move"><option value="">All runs</option>
<option value="10">Pass → Fail</option><option value="11">Pass → Pass</option><option value="00">Fail → Fail</option>
<option value="01">Fail → Pass</option><option value="absent">No contract sends</option>
<option value="none">No tag test requested</option></select></label></div>
<p id="count" role="status"></p><div id="results"></div>
<div class="controls pages"><button id="prev">Previous</button><span id="page" role="status" aria-live="polite"></span><button id="next">Next</button></div>
</section><footer>Lines start at 1 in the input JSONL file. A repeated run appears once.
The saved hashes identify the supplied evidence. They do not authenticate its source.</footer></main>
"""

CSS = """
.selectors{display:flex;gap:16px;flex-wrap:wrap;margin-top:14px}.selectors label{flex:1;min-width:min(100%,190px)}
.selectors select{display:block;font:inherit;color:var(--ink);background:var(--tint);width:100%;padding:9px;border:1px solid var(--muted);border-radius:6px}
#kind-edits{margin-top:28px}#kind-edits h2{margin-bottom:12px}
.pair-options{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(190px,100%),1fr));gap:10px;margin:18px 0 10px}
.pair-options button{text-align:left;display:flex;gap:8px;align-items:center;justify-content:space-between;padding:14px}
.pair-options b{font-size:1.25rem;font-variant-numeric:tabular-nums}
.pair-options [aria-pressed=true]{background:var(--tint);color:var(--teal);box-shadow:inset 3px 0 var(--teal)}
#kind-edits .scope{font-size:.88rem;color:var(--muted)}
#text-outcomes{color:var(--ink);max-width:70ch}
#answer{font-size:1.12rem;color:var(--teal);font-weight:650;margin-top:16px}
#numbers .metric b{line-height:1.3}.metric.alert b,.alert{color:var(--warm)}
#cells .controls{margin-top:0}.band{display:grid;grid-template-columns:1fr 1fr 1fr 3.6fr 1.4fr;align-items:center;gap:12px}
.legend{padding:6px 12px;color:var(--muted);font-size:.8rem;font-weight:600}.band>:nth-child(-n+3){text-align:center}
#groups button{width:100%;margin:5px 0;text-align:left;padding:11px 12px;min-height:48px}
#groups [aria-pressed=true]{background:var(--tint);color:var(--ink);box-shadow:inset 3px 0 var(--teal)}
#groups code,.pattern{letter-spacing:.09em;font-weight:700}#groups code{margin-right:10px;color:var(--muted)}
.tally{display:flex;align-items:center;gap:9px}.tally b{min-width:2ch;text-align:right}
progress{width:100%;height:9px;accent-color:var(--teal);min-width:0;flex:1}
.notes{display:grid;grid-template-columns:1fr 1fr;align-items:start;gap:12px;margin:20px 0 30px}
.notes details,#omissions{padding:14px 16px;margin:0;min-width:0}.notes summary{overflow-wrap:anywhere}
.notes dl,.notes p,#reasons{font-size:.9rem;margin:12px 0 0}.notes dt{font-weight:700;color:var(--ink)}
#reasons{display:block;overflow-wrap:anywhere}#heading{scroll-margin-top:18px}#reasons div{display:flex;justify-content:space-between;gap:12px;margin-top:6px}
.fields{grid-template-columns:1fr auto;gap:18px}.flag{display:flex;align-items:center;cursor:pointer;align-self:end;min-height:44px}
.flag input{width:1.15rem;height:1.15rem;accent-color:var(--teal)}#count{font-size:.9rem}
#results .case>summary{grid-template-columns:4.4rem 1fr auto 1rem;line-height:1.4}
#results .case>summary::after{content:"+";font-size:1.2rem;color:var(--teal)}
#results .case[open]>summary::after{content:"−"}#results .case[open]{border-color:var(--teal)}
#results .case>summary small{display:block;font-size:.86rem;overflow-wrap:anywhere}
#results .case>summary .alert{font-weight:600}.case{scroll-margin-top:16px}.readout{overflow-wrap:anywhere}
.readout p{font-size:.93rem}.readout th:first-child{width:29%}.readout th:last-child{width:29%}.readout th,.readout td{font-size:.88rem}
caption{text-align:left;color:var(--muted);font-size:.85rem;margin:8px 0}tr.moved{background:var(--tint)}
#results .proof summary{display:list-item;padding:11px 14px;font-size:.9rem}.proof dl{padding:0 14px 12px;margin:0}
.readout a{color:var(--teal);font-size:.9rem}:focus-visible{outline:3px solid var(--teal);outline-offset:3px}
@media(max-width:700px){.notes,.fields{grid-template-columns:1fr;gap:8px}.flag{min-height:36px}
.band{grid-template-columns:1fr 1fr 1.25fr .7fr;gap:6px;font-size:.85rem}.legend{font-size:.73rem}
.legend span:nth-child(4),progress{display:none}.band>:last-child{justify-self:end}
#groups button>:nth-child(4){grid-area:2/1/3/-1;font-size:.8rem;padding-top:3px;border-top:1px solid var(--line)}
#results .case>summary{grid-template-columns:3.4rem minmax(0,1fr) 1rem;gap:8px;padding:12px}
#results .case>summary>small{grid-area:2/2/3/3}#results .case>summary::after{grid-area:1/3}
.readout th,.readout td{font-size:.78rem;padding:8px 2px}.readout td small{display:block}.readout th:first-child{width:28%}}
"""

JS = """
"use strict";
const el=id=>document.getElementById(id),fmt=n=>n.toLocaleString("en-US"),grade=n=>Number(n)?"Pass":"Fail";
const {summary:s,cases}=JSON.parse(el("receipts").textContent),p=s.patterns,limit=12;
const arms=[["original","Full log"],["without_receives","Sends only"],["without_messages","No messages"],["repeat","Repeat"]];
const labels={"100":"Both removals lose credit","110":"Passes with sends, fails without messages","101":"Only the log with sends alone fails",
 "111":"Both removals keep credit","000":"Full log and both removals fail","001":"Only the log without messages passes",
 "010":"Only the log with sends alone passes","011":"Both removals gain credit"};
const extra=[["redacted_text","Text replaced"],["retagged","Tags changed"]];
const trials=r=>[...arms.slice(0,3),...extra.filter(([key])=>r.grades[key]),arms[3]];
const runs=n=>n===1?"run":"runs";
const differs=r=>r.stored_reward!==r.grades.original.grade;
let choice="all",page=0;
function add(parent,tag,text,cls){
 const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;parent.append(n);return n;
}
const workflow=r=>r.orchestration_mode||"Unspecified";
const transition=(r,key)=>r.grades[key]?String(r.grades.original.grade)+String(r.grades[key].grade):key==="retagged"&&r.retag?"absent":"none";
function tagOverview(){
 if(!s.tag_edits&&!s.tag_unmeasured)return;
 el("tags").hidden=false;el("kind-edits").hidden=false;
 const m=s.tag_transitions;
 el("tag-outcomes").textContent="Changing contract tags to ordinary cost "+fmt(m["10"])+" of "+fmt(m["10"]+m["11"])+
  " original passes. "+fmt(m["01"])+" of "+fmt(m["01"]+m["00"])+" failures gained credit. "+
  fmt(s.tag_unmeasured)+" requested "+runs(s.tag_unmeasured)+" had no contract sends.";
 const a=s.paired_patterns,n=a["100"]+a["101"]+a["110"]+a["111"];
 if(!n)return;
 el("paired").hidden=false;
 el("paired-outcome").textContent="Which edit cost credit? Both tests ran separately on "+fmt(n)+
  (n===1?" original pass.":" original passes.")+" Choose a result to inspect the runs.";
 for(const b of document.querySelectorAll("[data-pair]")){
  const k=b.dataset.pair;
  b.querySelector("b").textContent=fmt(a[k]);b.disabled=!a[k];
  b.onclick=()=>{reset();el("transition").value=k.slice(0,2);el("tag-move").value=k[0]+k[2];refresh();
   el("heading").focus({preventScroll:true});el("heading").scrollIntoView()};
 }
}
function overview(){
 tagOverview();
 for(const k of [...new Set(cases.map(workflow))].sort())add(el("workflow"),"option",k).value=k;
 if(s.text_edits){
  el("replacement").hidden=false;
  const m=s.text_transitions,o=el("text-outcomes");o.hidden=false;
  o.textContent="Text replaced in "+fmt(s.text_edits)+" "+runs(s.text_edits)+". In that group, "+
   fmt(m["10"])+" of "+fmt(m["10"]+m["11"])+" full-log passes lost credit. "+
   fmt(m["01"])+" of "+fmt(m["01"]+m["00"])+" full-log failures gained credit.";
 }
 const kept=p["101"]+p["111"],passed=s.passed_original;
 if(passed){
  el("kept").hidden=false;
  el("kept").textContent=fmt(kept)+" of "+fmt(passed)+" passing "+runs(passed)+" kept credit with all message events removed.";
 }
 el("limit").textContent=s.limitation;
 for(const [n,label,warn] of [[s.unique,"Distinct runs"],[passed,"Full-log passes"],[s.recorded_mismatches,"Stored grades differ",true],
  [s.unknown_historical_verifier,"Historical verifier unknown",true]]){
  const metric=add(el("numbers"),"div",undefined,"metric"+(warn&&n?" alert":""));add(metric,"b",fmt(n));metric.append(label);
 }
 const alerts=[];
 if(s.conflicting_line_count)alerts.push(fmt(s.conflicting_line_count)+" input lines omitted for conflicts");
 if(s.changed_historical_verifier)alerts.push(fmt(s.changed_historical_verifier)+" included "+runs(s.changed_historical_verifier)+" with a different historical verifier");
 if(s.unmeasured)alerts.push(fmt(s.unmeasured)+" unmeasured lines");
 if(alerts.length){el("cautions").hidden=false;el("cautions").textContent=alerts.join(" · ")}
 el("excluded").textContent=fmt(s.lines)+" input lines · "+fmt(s.compared)+" compared";
 for(const [label,n] of [["Synthetic lines excluded",s.synthetic_excluded],["Unmeasured lines",s.unmeasured],
  ...Object.entries(s.reasons).map(([k,v])=>["↳ "+k,v]),["Exact duplicates",s.duplicate_copies],
  ["Overlapping versions",s.overlapping_versions],["Conflicting groups excluded",s.conflicting],
  ["Lines in those groups",s.conflicting_line_count]]){
  const row=add(el("reasons"),"div");add(row,"span",label);add(row,"b",fmt(n));
 }
 if(s.batch){
  const info=add(el("reasons"),"p","Batch · "+fmt(s.batch.size)+" lines");
  for(const [k,v] of [["ID",s.batch.id],["Directory list",s.batch.names_sha256],["Options",s.batch.options_sha256]]){
   const item=add(info,"span",k+" ");add(item,"code",v);add(info,"br");
  }
 }
 if(s.conflicting_lines.length)add(el("reasons"),"p","Conflicting input lines · "+s.conflicting_lines.map(g=>g.join(", ")).join(" / "));
 el("scope").textContent=s.note||"Counts cover distinct runs in this file. Coverage beyond this input is unknown.";
}
function patterns(){
 for(const key of ["100","110","101","111","000","001","010","011"]){
  if(!p[key])continue;
  const b=add(el("groups"),"button",undefined,"band");b.dataset.pattern=key;
  b.setAttribute("aria-label",key+". "+labels[key]+". "+fmt(p[key])+" "+runs(p[key])+". "+[...key].map((v,i)=>arms[i][1]+" "+grade(v)).join(", "));
  for(const bit of key)add(b,"span",grade(bit),bit==="1"?"pass":"failed");
  const label=add(b,"span");add(label,"code",key);label.append(labels[key]);
  const tally=add(b,"span",undefined,"tally"),bar=add(tally,"progress");bar.max=s.unique;bar.value=p[key];bar.setAttribute("aria-hidden","true");
  add(tally,"b",fmt(p[key]));
 }
 if(!cases.length)el("groups").textContent="No measured patterns.";
 for(const b of el("cells").querySelectorAll("button"))b.onclick=()=>{choice=b.dataset.pattern;refresh()};
}
function source(box,r){
 const proof=add(box,"details",undefined,"proof");add(proof,"summary","Source and fingerprints");
 const list=add(proof,"dl"),field=(k,v)=>{add(list,"dt",k);add(add(list,"dd"),"code",v??"Unknown")};
 field("Runtime",r.runtime.join(" · "));field("Image",r.image);field("Grader source",r.grader_source_sha256);
 field("Current verifier",r.current_verifier_sha256);field("Historical verifier",r.historical_verifier_sha256);
 field("Task",r.task_sha256);field("Configuration",r.config_sha256);
 for(const [k,v] of Object.entries(r.original_files_sha256))field("Original "+k,v);
 for(const [k,name] of extra)if(r.edit_lines[k])field(name+" · input lines",r.edit_lines[k].join(", "));
 for(const [k,name] of trials(r)){field(name+" · event log",r.grades[k].events_sha256);field(name+" · event head",r.grades[k].event_head)}
}
function expand(card,r){
 if(card.children.length>1)return;
 const box=add(card,"div",undefined,"readout");
 add(box,"p",fmt(r.sends)+" sends · "+fmt(r.receives)+" receives · "+fmt(r.deliveries)+" messages delivered");
 add(box,"p","Stored grade "+grade(r.stored_reward)+" · Full-log replay "+grade(r.grades.original.grade)+
  (!r.historical_verifier_sha256?" · Historical verifier unknown":
   r.historical_verifier_sha256!==r.current_verifier_sha256?" · Historical verifier differs":""),
  differs(r)||(r.historical_verifier_sha256&&r.historical_verifier_sha256!==r.current_verifier_sha256)?"alert":"");
 const table=add(box,"table"),head=add(add(table,"thead"),"tr");
 table.createCaption().textContent="Failure totals show how many were added (+) or cleared (−) compared with the full log.";
 for(const h of ["Log","Grade","Events cut","Failures"])add(head,"th",h).scope="col";
 const body=add(table,"tbody");
 for(const [key,name] of trials(r)){
  const g=r.grades[key],row=add(body,"tr",undefined,g.grade_changed?"moved":"");add(row,"th",name).scope="row";
  add(row,"td",grade(g.grade),g.grade?"pass":"failed");add(row,"td",fmt(g.removed_events));
  add(add(row,"td",fmt(g.failures)+" "),"small","(+"+fmt(g.added)+" / −"+fmt(g.cleared)+")");
 }
 if(r.grades.redacted_text)add(box,"p",'Text replaced uses {"redacted":true} for every send. Receipts and message types stay intact.');
 if(r.retag)add(box,"p",r.retag.count?
  "Changed "+fmt(r.retag.count)+(r.retag.count===1?" contract tag":" contract tags")+" to ordinary. Message text and delivery events stayed fixed.":
  "No contract sends. The tag test was requested but could not run.");
 add(box,"p","Executable checks stayed fixed · "+Object.entries(r.executable_checks).map(([k,v])=>k+" "+grade(v)).join(" · "));
 if(r.lines.length>1)add(box,"p","Matching input lines · "+r.lines.join(", "));
 source(box,r);add(box,"a","Link to line "+r.line).href="#line-"+r.line;
}
function show(r){
 const card=add(el("results"),"details",undefined,"case"),title=add(card,"summary");card.id="line-"+r.line;
 add(title,"span",r.pattern,"state pattern");const task=add(title,"span",r.task);add(task,"small",labels[r.pattern]);
 add(title,"small","Line "+r.line+" · "+(r.orchestration_mode||r.mode)+(r.copies>1?" · "+fmt(r.copies)+" records":"")+
  (differs(r)?" · Stored grade differs":""),differs(r)?"alert":"");
 card.ontoggle=()=>{if(card.open)expand(card,r)};
}
function draw(){
 const q=el("search").value.trim().toLowerCase(),only=el("different").checked;
 const mode=el("workflow").value,move=el("transition").value,tag=el("tag-move").value;
 for(const b of document.querySelectorAll("[data-pair]")){
  const k=b.dataset.pair;
  b.setAttribute("aria-pressed",String(move===k.slice(0,2)&&tag===k[0]+k[2]));
 }
 const matches=r=>q.startsWith("#")?r.lines.some(n=>"#"+n===q):r.task.toLowerCase().includes(q);
 const rows=cases.filter(r=>(!mode||workflow(r)===mode)&&(!move||transition(r,"redacted_text")===move)&&
  (!tag||transition(r,"retagged")===tag)&&(choice==="all"||r.pattern===choice)&&(!only||differs(r))&&matches(r));
 const max=Math.max(1,Math.ceil(rows.length/limit));page=Math.max(0,Math.min(page,max-1));
 for(const b of el("cells").querySelectorAll("button"))b.setAttribute("aria-pressed",String(choice===b.dataset.pattern));
 el("count").textContent=(choice==="all"?"All patterns":choice+" · "+labels[choice])+" · "+fmt(rows.length)+" matching "+runs(rows.length);
 el("results").replaceChildren();rows.slice(page*limit,(page+1)*limit).forEach(show);
 if(!rows.length)add(el("results"),"p",cases.length?"No matching runs. Clear the filters to see all runs.":"No measured runs in this file.");
 el("page").textContent="Page "+(page+1)+" of "+max;el("prev").disabled=!page;el("next").disabled=page+1===max;
}
function reset(){choice="all";el("search").value="";el("different").checked=false;el("workflow").value="";el("transition").value="";el("tag-move").value=""}
function refresh(next=0){
 if(location.hash.startsWith("#line-"))history.replaceState(null,"",location.href.split("#")[0]);
 page=next;draw();
}
function jump(){
 const i=cases.findIndex(r=>r.lines.some(n=>"#line-"+n===location.hash));
 if(i<0){if(!el("results").firstElementChild)draw();return}
 const r=cases[i],id="line-"+r.line;
 if(!el(id)){reset();page=Math.floor(i/limit);draw()}
 const card=el(id);expand(card,r);card.open=true;
 card.firstElementChild.focus({preventScroll:true});card.scrollIntoView();
}
overview();patterns();el("reset").onclick=()=>{reset();refresh()};el("search").oninput=()=>refresh();el("different").onchange=()=>refresh();
el("workflow").onchange=el("transition").onchange=el("tag-move").onchange=()=>refresh();
function turn(next){
 refresh(next);
 const target=el("results").querySelector(".case>summary")||el("heading");
 target.focus({preventScroll:true});el("heading").scrollIntoView();
}
el("prev").onclick=()=>turn(page-1);el("next").onclick=()=>turn(page+1);
window.addEventListener("hashchange",jump);jump();
"""

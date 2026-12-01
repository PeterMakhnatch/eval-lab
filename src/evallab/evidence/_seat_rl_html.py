from __future__ import annotations

import base64
import hashlib
import json

_CSS = """\
:root{--bg:#0d1117;--panel:#161b22;--panel2:#21262d;--border:#30363d;--text:#e6edf3;--muted:#8b949e;--green:#3fb950;--red:#f85149;--amber:#d29922;--purple:#bc8cff;--blue:#58a6ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}header{padding:18px 24px;background:var(--panel);border-bottom:1px solid var(--border)}h1{font-size:20px;margin:0 0 5px}h2{font-size:16px;margin:0 0 12px}.subtitle,.muted{color:var(--muted)}main{max-width:1600px;margin:auto;padding:18px 24px 50px}.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:16px}.card{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:15px;margin-bottom:16px}.kpi-label{font-size:11px;color:var(--muted);text-transform:uppercase}.kpi-value{font-size:22px;font-weight:650;margin-top:4px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(440px,1fr));gap:16px}.filters{display:flex;flex-wrap:wrap;gap:9px;align-items:end;margin-bottom:12px;padding:10px;background:var(--panel2);border-radius:6px}label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:12px}select,input{min-width:130px;padding:6px 8px;color:var(--text);background:var(--bg);border:1px solid var(--border);border-radius:5px}input{min-width:220px}.table-wrap{overflow:auto;max-height:720px}table{width:100%;border-collapse:collapse;font-size:12px}th,td{text-align:left;vertical-align:top;padding:7px 9px;border-bottom:1px solid var(--border)}th{position:sticky;top:0;background:var(--panel2);color:var(--muted);z-index:1}tr.train td{background:rgba(63,185,80,.10)}tr.masked td{background:rgba(248,81,73,.055)}tr.blind td{background:rgba(210,153,34,.14)}tr.flagged td{box-shadow:inset 3px 0 var(--purple)}.badge{display:inline-block;padding:2px 6px;border:1px solid currentColor;border-radius:4px;font:600 10px ui-monospace,monospace;white-space:nowrap}.train-text{color:var(--green)}.masked-text{color:var(--red)}.blind-text{color:var(--amber)}.flag-text{color:var(--purple)}.mono,pre{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:0;max-width:720px;max-height:240px;overflow:auto}.count{margin-left:auto;align-self:center}.empty{color:var(--muted);font-style:italic}code{color:var(--blue);overflow-wrap:anywhere}@media(max-width:600px){main{padding:12px}.grid{display:block}input{min-width:150px}}
"""

_JS = """\
(function(){
"use strict";
const payload=JSON.parse(document.getElementById("seat-rl-data").textContent);
const manifest=payload.manifest||{};
const rows=Array.isArray(payload.rows)?payload.rows:[];
const trajectories=[];
const edges=[];
const MAX_VISIBLE_TURNS=2000;
const MAX_VISIBLE_PREFIX_GROUPS=2000;
function text(value){
 if(value===null||value===undefined)return "";
 if(typeof value==="object")return JSON.stringify(value);
 return String(value);
}
function node(tag,value,className){
 const element=document.createElement(tag);
 element.textContent=text(value);
 if(className)element.className=className;
 return element;
}
function addRow(body,cells,className){
 const tr=document.createElement("tr");
 if(className)tr.className=className;
 cells.forEach(function(value){const td=document.createElement("td");if(value instanceof Node)td.appendChild(value);else td.textContent=text(value);tr.appendChild(td);});
 body.appendChild(tr);
 return tr;
}
function empty(body,message,columns){addRow(body,[node("span",message,"empty")],"").firstElementChild.colSpan=columns;}
function number(value){return typeof value==="number"&&Number.isFinite(value)?value:0;}
function percent(part,total){return total>0?(100*part/total).toFixed(1)+"%":"0.0%";}
function firstNumber(object,keys){
 for(const key of keys){if(object&&typeof object[key]==="number"&&Number.isFinite(object[key]))return object[key];}
 return null;
}
function flatten(){
 rows.forEach(function(row){
  const episode=text(row.episode_id);
  if(Array.isArray(row.trajectories)){
   row.trajectories.forEach(function(t){trajectories.push(Object.assign({episode_id:episode,task_key:row.task_key,ecosystem:row.ecosystem,team_reward:row.team_reward},t));});
  }else trajectories.push(row);
  if(Array.isArray(row.causal_message_edges))row.causal_message_edges.forEach(function(edge){edges.push(Object.assign({episode_id:episode},edge));});
 });
}
function kpi(label,value){const card=node("div","","card");card.appendChild(node("div",label,"kpi-label"));card.appendChild(node("div",value,"kpi-value"));return card;}
function renderHeader(){
 document.getElementById("subtitle").textContent=[manifest.format,manifest.row_schema,manifest.schema_version].filter(Boolean).join(" · ");
 document.getElementById("target-trainer-badge").textContent=text(manifest.target_trainer||"unknown");
 const box=document.getElementById("kpis");
 box.appendChild(kpi("Exported trajectories",trajectories.length));
 box.appendChild(kpi("Cross-seat causal edges",edges.length));
 box.appendChild(kpi("Rows",rows.length));
 box.appendChild(kpi("Scrubbed secrets",text(manifest.scrubbed_secrets||0)));
 const digest=node("code",manifest.trajectories_sha256||"No trajectory digest");
 const digestCard=node("div","","card");digestCard.appendChild(node("div","Trajectories SHA-256","kpi-label"));digestCard.appendChild(digest);box.appendChild(digestCard);
}
function renderPrefixGroups(){
 const groups={};
 trajectories.forEach(function(trajectory){
  const hash=text(trajectory.adv_group_id);
  if(!hash)return;
  if(!groups[hash])groups[hash]={count:0,episodes:new Set(),seatRoles:new Set()};
  const group=groups[hash];
  group.count+=1;
  group.episodes.add(text(trajectory.episode_id));
  group.seatRoles.add(text(trajectory.seat_id||"unknown")+" / "+text(trajectory.role_id||"unknown"));
 });
 const hashes=Object.keys(groups).sort();
 const body=document.getElementById("prefix-group-rows");
 hashes.slice(0,MAX_VISIBLE_PREFIX_GROUPS).forEach(function(hash){
  const group=groups[hash];
  addRow(body,[node("code",hash),group.count,Array.from(group.episodes).sort().join(", "),Array.from(group.seatRoles).sort().join(", ")]);
 });
 if(!hashes.length)empty(body,"No counterfactual prefix groups",4);
 document.getElementById("prefix-group-count").textContent=hashes.length+" prefix groups"+(hashes.length>MAX_VISIBLE_PREFIX_GROUPS?"; showing first "+MAX_VISIBLE_PREFIX_GROUPS:"");
}
function rejectionCounts(funnel){
 const counts={};
 const source=manifest.rejection_reasons||funnel.rejection_reasons||funnel.drop_reasons||{};
 if(Array.isArray(source))source.forEach(function(item){
  if(typeof item==="string")counts[item]=(counts[item]||0)+1;
  else if(item&&typeof item==="object"){const reason=text(item.reason||item.code||item.rejection_reason||"unknown");counts[reason]=(counts[reason]||0)+number(item.count||item.n||1);}
 });
 else Object.keys(source).sort().forEach(function(reason){const value=source[reason];counts[reason]=typeof value==="number"?value:Array.isArray(value)?value.length:number(value&&value.count);});
 const trials=manifest.trials||funnel.trials||[];
 if(!Object.keys(counts).length&&Array.isArray(trials))trials.forEach(function(trial){
  if(trial&&(trial.admitted===false||trial.dropped===true||trial.accepted===false)){
   const codes=Array.isArray(trial.reason_codes)?trial.reason_codes:[];
   if(codes.length)codes.forEach(function(reason){const key=text(reason||"unknown");counts[key]=(counts[key]||0)+1;});
   else{const reason=text(trial.reason||trial.rejection_reason||trial.drop_reason||"unknown");counts[reason]=(counts[reason]||0)+1;}
  }
 });
 return counts;
}
function renderFunnel(){
 const funnel=manifest.admission_drop_funnel||manifest.funnel||manifest.admission||{};
 const counts=rejectionCounts(funnel);
 const rejected=Object.values(counts).reduce(function(sum,value){return sum+number(value);},0);
 const admitted=firstNumber(manifest,["admitted","admitted_trials"])??firstNumber(funnel,["admitted","admitted_trials","exported","selected"])??rows.length;
 const dropped=firstNumber(manifest,["dropped","dropped_trials","rejected"])??firstNumber(funnel,["dropped","dropped_trials","rejected"])??rejected;
 const total=firstNumber(manifest,["total_trials","trials_total","trials_seen"])??firstNumber(funnel,["total_trials","trials_total","trials_seen","scanned","total"])??(admitted+dropped);
 const body=document.getElementById("funnel-rows");
 [["Trials evaluated",total],["Admitted / exported",admitted],["Dropped / rejected",dropped]].forEach(function(item){addRow(body,[item[0],item[1],percent(item[1],total)]);});
 Object.keys(counts).sort().forEach(function(reason){addRow(body,["Drop reason: "+reason,counts[reason],percent(counts[reason],Math.max(dropped,1))],"masked");});
 if(!body.children.length)empty(body,"No admission records",3);
}
function summarize(keyName,useMessageRole){
 const groups={};
 trajectories.forEach(function(trajectory){
  const messages=Array.isArray(trajectory.messages)?trajectory.messages:[];
  messages.forEach(function(message){
   const source=useMessageRole?message:trajectory;
   const key=text(source[keyName]||"unknown");
   if(!groups[key])groups[key]={turns:0,trainable:0,masked:0,trainChars:0,maskChars:0};
   const group=groups[key],length=text(message.content).length;
   group.turns+=1;
   if(message.loss_mask===1){group.trainable+=1;group.trainChars+=length;}
   else{group.masked+=1;group.maskChars+=length;}
  });
 });
 return groups;
}
function renderSummary(bodyId,groups){
 const body=document.getElementById(bodyId);
 Object.keys(groups).sort().forEach(function(key){const g=groups[key];addRow(body,[key,g.turns,g.trainable,g.masked,g.trainChars,g.maskChars,percent(g.trainable,g.turns),percent(g.trainChars,g.trainChars+g.maskChars)]);});
 if(!Object.keys(groups).length)empty(body,"No exported turns",8);
}
function flags(message){return Array.isArray(message.causal_flags)?message.causal_flags.map(text):[];}
function isBlind(message){return flags(message).some(function(flag){return /blind|dup_unseen/i.test(flag);});}
function stateBadge(message){
 const trainable=message.loss_mask===1;
 const labels=[trainable?"TRAINABLE=1":"MASKED=0"];
 if(isBlind(message))labels.push("BLIND");
 const causal=flags(message);
 if(causal.length)labels.push("CAUSAL FLAG: "+causal.join(", "));
 const span=node("span",labels.join(" · "),trainable?"badge train-text":isBlind(message)?"badge blind-text":"badge masked-text");
 return span;
}
function fillSelect(id,values,label){
 const select=document.getElementById(id);select.appendChild(new Option("All "+label,"ALL"));
 values.sort().forEach(function(value){select.appendChild(new Option(value,value));});
}
function messageMatches(message,trajectory,query){
 const haystack=[trajectory.episode_id,trajectory.seat_id,trajectory.role,message.role,message.content,message.turn_action_class,flags(message).join(" ")].join(" ").toLowerCase();
 return haystack.includes(query);
}
function renderTurns(){
 const episode=document.getElementById("filter-episode").value;
 const seat=document.getElementById("filter-seat").value;
 const role=document.getElementById("filter-role").value;
 const mask=document.getElementById("filter-mask").value;
 const query=document.getElementById("filter-search").value.trim().toLowerCase();
 const matches=[];
 trajectories.forEach(function(trajectory){
  if(episode!=="ALL"&&text(trajectory.episode_id)!==episode)return;
  if(seat!=="ALL"&&text(trajectory.seat_id)!==seat)return;
  const messages=Array.isArray(trajectory.messages)?trajectory.messages:[];
  messages.forEach(function(message){
   if(role!=="ALL"&&text(message.role||"unknown")!==role)return;
   const trainable=message.loss_mask===1;
   if(mask==="TRAINABLE"&&!trainable)return;
   if(mask==="MASKED"&&trainable)return;
   if(mask==="BLIND"&&!isBlind(message))return;
   if(mask==="FLAG"&&!flags(message).length)return;
   if(query&&!messageMatches(message,trajectory,query))return;
   matches.push({trajectory:trajectory,message:message});
  });
 });
 const body=document.getElementById("turn-rows");body.replaceChildren();
 matches.slice(0,MAX_VISIBLE_TURNS).forEach(function(item){
  const t=item.trajectory,m=item.message;
  const content=node("pre",m.content);
  const classes=[m.loss_mask===1?"train":"masked",isBlind(m)?"blind":"",flags(m).length?"flagged":""].filter(Boolean).join(" ");
  addRow(body,[t.episode_id,(t.seat_id||"unknown")+" / "+(t.role||"unknown"),text(m.step_id)+" / "+text(m.world_seq),m.turn_action_class||"",stateBadge(m),m.unread_peer_msgs??0,content],classes);
 });
 if(!matches.length)empty(body,"No turns match these filters",7);
 document.getElementById("turn-count").textContent=matches.length+" matching turns"+(matches.length>MAX_VISIBLE_TURNS?"; showing first "+MAX_VISIBLE_TURNS:"");
}
function edgeValue(edge,keys){for(const key of keys){if(edge[key]!==undefined&&edge[key]!==null)return edge[key];}return "";}
function renderEdges(){
 const body=document.getElementById("edge-rows");
 edges.forEach(function(edge){addRow(body,[edge.episode_id,edgeValue(edge,["from_seat","sender_seat","sender","source_seat","from"]),edgeValue(edge,["to_seat","recipient_seat","receiver","target_seat","to"]),edgeValue(edge,["message_id","msg_id","message","world_seq"]),edgeValue(edge,["caused_action","action","causal_effect","effect","evidence"]),edgeValue(edge,["causal_flags","flags","edge_type","kind"])]);});
 if(!edges.length)empty(body,"No cross-seat causal message edges",6);
}
function messageRoles(){
 const roles=new Set();
 trajectories.forEach(function(trajectory){const messages=Array.isArray(trajectory.messages)?trajectory.messages:[];messages.forEach(function(message){roles.add(text(message.role||"unknown"));});});
 return Array.from(roles);
}
function init(){
 flatten();renderHeader();renderPrefixGroups();renderFunnel();renderSummary("seat-summary-rows",summarize("seat_id",false));renderSummary("role-summary-rows",summarize("role",true));renderEdges();
 fillSelect("filter-episode",Array.from(new Set(trajectories.map(function(t){return text(t.episode_id);}))),"episodes");
 fillSelect("filter-seat",Array.from(new Set(trajectories.map(function(t){return text(t.seat_id||"unknown");}))),"seats");
 fillSelect("filter-role",messageRoles(),"message roles");
 document.querySelectorAll(".filters select,.filters input").forEach(function(control){control.addEventListener(control.tagName==="INPUT"?"input":"change",renderTurns);});
 renderTurns();
}
init();
})();
""".strip()

_JS_SHA256 = base64.b64encode(hashlib.sha256(_JS.encode("utf-8")).digest()).decode("ascii")
_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; object-src 'none'; "
    "connect-src 'none'; font-src 'none'; img-src data:; style-src 'unsafe-inline'; "
    f"script-src 'sha256-{_JS_SHA256}'"
)

_BODY = """\
<header><h1>Seat RL Export Preview</h1><div id="subtitle" class="subtitle"></div><div class="subtitle">Target trainer schema: <span id="target-trainer-badge" class="badge flag-text"></span></div></header>
<main>
<div id="kpis" class="kpis"></div>
<section class="card"><h2>Counterfactual Prefix Groups (adv_group_id)</h2><p class="muted">Canonical trajectories grouped by identical task and pre-action prefix.</p><div id="prefix-group-count" class="muted"></div><div class="table-wrap"><table><thead><tr><th>Group hash</th><th>Trajectory count</th><th>Episode IDs</th><th>Seat ID / role ID</th></tr></thead><tbody id="prefix-group-rows"></tbody></table></div></section>
<section class="card"><h2>Validity Admission / Drop Funnel by Reason</h2><div class="table-wrap"><table><thead><tr><th>Stage or drop reason</th><th>Count</th><th>Share</th></tr></thead><tbody id="funnel-rows"></tbody></table></div></section>
<div class="grid">
<section class="card"><h2>Per-Seat Trainable vs Masked Summary</h2><div class="table-wrap"><table><thead><tr><th>Seat</th><th>Turns</th><th>Trainable turns</th><th>Masked turns</th><th>Trainable chars</th><th>Masked chars</th><th>Trainable turn share</th><th>Trainable char share</th></tr></thead><tbody id="seat-summary-rows"></tbody></table></div></section>
<section class="card"><h2>Per-Role Trainable vs Masked Summary</h2><div class="table-wrap"><table><thead><tr><th>Role</th><th>Turns</th><th>Trainable turns</th><th>Masked turns</th><th>Trainable chars</th><th>Masked chars</th><th>Trainable turn share</th><th>Trainable char share</th></tr></thead><tbody id="role-summary-rows"></tbody></table></div></section>
</div>
<section class="card"><h2>Turn-by-Turn Observation-Mask Inspector</h2>
<div class="filters"><label>Episode<select id="filter-episode"></select></label><label>Seat<select id="filter-seat"></select></label><label>Role<select id="filter-role"></select></label><label>Mask / flag<select id="filter-mask"><option value="ALL">All turns</option><option value="TRAINABLE">TRAINABLE=1</option><option value="MASKED">MASKED=0</option><option value="BLIND">BLIND</option><option value="FLAG">CAUSAL FLAG</option></select></label><label>Search<input id="filter-search" type="search" placeholder="content, action, flag"></label><span id="turn-count" class="count muted"></span></div>
<div class="table-wrap"><table><thead><tr><th>Episode</th><th>Seat / role</th><th>Step / world seq</th><th>Action class</th><th>Training state</th><th>Unread peer msgs</th><th>Scrubbed content</th></tr></thead><tbody id="turn-rows"></tbody></table></div></section>
<section class="card"><h2>Cross-Seat causal_message_edges</h2><div class="table-wrap"><table><thead><tr><th>Episode</th><th>From seat</th><th>To seat</th><th>Message / world seq</th><th>Caused action / evidence</th><th>Causal flags / edge type</th></tr></thead><tbody id="edge-rows"></tbody></table></div></section>
</main>"""


def render_preview(manifest: dict[str, object], rows: list[dict[str, object]]) -> str:
    assert isinstance(manifest, dict)
    assert isinstance(rows, list)
    payload = json.dumps(
        {"manifest": manifest, "rows": rows},
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    safe_payload = (
        payload.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">\n'
        "<title>Seat RL Export Preview</title>\n"
        f"<style>{_CSS}</style>\n</head>\n<body>\n{_BODY}\n"
        f'<script id="seat-rl-data" type="application/json">{safe_payload}</script>\n'
        f"<script>{_JS}</script>\n</body>\n</html>\n"
    )

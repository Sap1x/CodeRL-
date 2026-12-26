"use strict";
const $ = id => document.getElementById(id);
const escapeHTML = value => String(value??"").replace(/[&<>"']/g, x=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[x]));
const paths={
  refresh:"M20 11a8 8 0 1 0-2 6M20 4v7h-7",
  plus:"M12 5v14M5 12h14",search:"M20 20l-5-5M17 10A7 7 0 1 1 3 10a7 7 0 0 1 14 0",
  box:"M3 5h18v15H3zM3 10h18M8 15h4",
  git:"M8 5a2 2 0 1 0-4 0 2 2 0 0 0 4 0M8 19a2 2 0 1 0-4 0 2 2 0 0 0 4 0M6 7v10M16 4l-3 3 3 3M13 7h2q4 0 4 5v5M21 19a2 2 0 1 0-4 0 2 2 0 0 0 4 0",
  download:"M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4",
  clock:"M21 12a9 9 0 1 0-18 0 9 9 0 0 0 18 0M12 7v5l3 2"
};
function icons(){
  document.querySelectorAll("[data-icon]:empty").forEach(el=>{
    el.innerHTML=`<svg width="16" height="16" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[el.dataset.icon]}"/></svg>`;
  });
}
let me, jobs=[], selected="", current=null, view="inbox", tab="Findings", timer, loading=0;
const names={attention:"Needs attention",review:"Review needed",limited:"Limited",clear:"Checks passed",failed:"Failed",
  superseded:"Superseded",running:"Running",queued:"Queued",contract:"Contract failed",static:"Static check",syntax:"Syntax",difference:"Behaviour changed",
  advisory:"Model note",inspect:"Inspect",pass:"Pass",fail:"Fail",skip:"Skipped"};
const badge=state=>`<span class="badge ${escapeHTML(state)}">${escapeHTML(names[state]||state)}</span>`;
const date=ts=>new Date(ts*1000).toLocaleString(undefined,{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"});
const short=x=>escapeHTML(x.revision.slice(0,8));
const state=x=>x.status||x.result?.status||x.state;
const empty=(title,detail,action="")=>`<div class="empty"><span data-icon="box"></span><h2>${escapeHTML(title)}</h2><p>${escapeHTML(detail)}</p>${action}</div>`;
const note=text=>`<div class="note">${escapeHTML(text)}</div>`;
const button=(action,label)=>`<button data-action="${action}">${label}</button>`;
function toast(text){
  const el=$("toast");
  (document.querySelector("dialog[open]")||document.body).append(el);
  el.textContent=text;
  el.hidden=false;
  clearTimeout(timer);
  timer=setTimeout(()=>el.hidden=true,3800);
}
async function api(path,body){
  const r=await fetch("/api/"+path,{headers:{"X-CodeRL":"1","Content-Type":"application/json"},
    method:body===undefined?"GET":"POST",body:body===undefined?undefined:JSON.stringify(body)});
  if(!r.ok){
    if(r.status===401 && path!=="login") logoutLocal();
    const error=await r.json().catch(()=>({}));
    throw Error(typeof error.detail==="string"?error.detail:"Request failed. Try again.");
  }
  return r.json();
}
function logoutLocal(){
  me=null; current=null; jobs=[]; selected=""; loading++;
  $("detail").replaceChildren();$("list").replaceChildren();$("analytics").replaceChildren();
  $("repo").replaceChildren();$("createForm").reset();$("search").value="";
  document.querySelectorAll("dialog[open]").forEach(el=>el.close());
  for(const k of ["views","userbar","workspace"]) $(k).hidden=true;
  $("login").hidden=false;
}
async function enter(){
  me=await api("me");
  if(!me.signed_in){$("oauth").hidden=!me.oauth;logoutLocal();return;}
  $("login").hidden=true;
  for(const k of ["views","userbar","workspace"]) $(k).hidden=false;
  $("repo").replaceChildren(new Option("All repositories",""),...me.repos.map(r=>new Option(r,r)));
  $("compose").hidden=!me.operator;
  await refresh();
}
function filter(){
  const query=$("search").value.toLowerCase().trim();
  return jobs.filter(j=>(!$("repo").value||j.repo===$("repo").value)&&
    [j.title,j.repo,j.revision,names[state(j)]].join(" ").toLowerCase().includes(query));
}
function list(){
  const visible=filter();
  $("list").innerHTML=visible.map(j=>`<button class="entry ${j.id===selected?"active":""}" data-id="${j.id}" aria-pressed="${j.id===selected}">
    <span class="row">${badge(state(j))}<span class="caption">${date(j.created)}</span></span>
    <strong>${escapeHTML(j.title)}</strong><span class="tiny">${escapeHTML(j.repo)} · ${short(j)}</span></button>`).join("")||
    `<div class="empty"><p>${jobs.length?"No matching reviews":"No reviews yet"}</p></div>`;
}
function insights(){
  const done=jobs.filter(j=>j.state==="done"&&j.total!==undefined);
  const sum=(key,items=done)=>items.reduce((n,j)=>n+(j[key]||0),0);
  const duration=done.map(j=>j.duration_ms).sort((a,b)=>a-b);
  const stats=[["Completed reviews",done.length,"Python reviews"],["Cases replayed",sum("total")-sum("skipped"),`${sum("skipped")} skipped`],
    ["Changed outcomes",sum("failed"),"Compared with baseline"],["Median analysis",duration.length?duration[Math.floor((duration.length-1)/2)]+" ms":"—","Excludes queue and GitHub"]];
  $("analytics").innerHTML=`<div class="stats">${stats.map(([name,value,label])=>`<div class="panel stat"><p>${name}</p><b>${value}</b><p>${label}</p></div>`).join("")}</div>
  <section class="panel content"><h2>Repository activity</h2><div class="table"><table>
    <thead><tr><th>Repository</th><th>Reviews</th><th>Passed</th><th>Changed</th><th>Skipped</th></tr></thead>
    <tbody>${me.repos.map(r=>{const rr=done.filter(j=>j.repo===r);return `<tr><td>${escapeHTML(r)}</td><td>${rr.length}</td><td>${sum("passed",rr)}</td><td>${sum("failed",rr)}</td><td>${sum("skipped",rr)}</td></tr>`;}).join("")}</tbody></table></div>
    <p>Includes local examples. Counts describe outcomes on the changed code before any proposed repair.</p></section>`;
}
function showView(){
  $("pageTitle").textContent=view==="inbox"?"Review inbox":"Review insights";
  document.querySelectorAll("[data-view]").forEach(el=>el.classList.toggle("active",el.dataset.view===view));
  $("inbox").hidden=view!=="inbox";$("analytics").hidden=view!=="analytics";
  $("subtitle").textContent=view==="inbox"?`${jobs.length} recent review${jobs.length===1?"":"s"} · ${me.repos.length} workspace${me.repos.length===1?"":"s"}`:"Based on the latest 100 jobs visible to you.";
  if(view==="analytics") insights();
}
async function refresh(force=false){
  const next=await api("reviews");
  if(!me)return;
  jobs=next;
  showView();list();
  const j=jobs.find(j=>j.id===selected);
  if(!current||current.id!==selected||force||!j||current.state!==j.state){
    await select(j?.id||filter()[0]?.id||"");
  }
}
async function select(rid){
  const seq=++loading;
  if(rid!==selected)tab="Findings";
  selected=rid;list();
  const result=rid?await api("reviews/"+rid):null;
  if(seq!==loading)return;
  current=result;render();
}
function difference(text){
  return `<pre class="diff"><code>${text.trimEnd().split("\n").map(l=>`<span class="${l.startsWith("+")?"add":l.startsWith("-")?"del":""}">${escapeHTML(l)}</span>`).join("")}</code></pre>`;
}
function finding(f){
  const review=current.feedback.find(a=>a.finding===f.id);
  const code=f.after?difference("- "+f.before.trim()+"\n+ "+f.after.trim()):f.before?`<pre>${escapeHTML(f.before.trim())}</pre>`:"";
  return `<div class="finding">
    <div class="row">${badge(f.kind)}<span class="file">${escapeHTML(f.path)}<strong> · L${f.line}</strong></span></div>
    <h3>${escapeHTML(f.rule)}</h3><p>${escapeHTML(f.message)}</p>${code}
    ${f.memory?.length?`<details><summary>Past decisions · ${f.memory.length}</summary>
      ${f.memory.map(m=>note(m.decision+(m.note?" · "+m.note:""))).join("")}</details>`:""}
    <div class="row actions" data-fid="${f.id}">
      <input aria-label="Feedback for finding ${f.id+1}" maxlength="300" value="${escapeHTML(review?.note)}" placeholder="Optional feedback">
      ${["accepted","rejected"].map(d=>`<button class="${review?.decision===d?d:""}" data-decision="${d}" aria-pressed="${review?.decision===d}">${d==="accepted"?"Accept":"Reject"}</button>`).join("")}
    </div></div>`;
}
const repr=v=>escapeHTML(JSON.stringify(v));
function observed(row){
  return row?row.error?escapeHTML(row.error):row.skip?"Skipped":repr(row.value):"—";
}
function cases(file){
  return `<h3 class="file">${escapeHTML(file.path)}</h3><div class="table"><table>
    <thead><tr><th>Input</th><th>Expected</th><th>Changed</th><th>Candidate</th><th>PR result</th></tr></thead>
    <tbody>${file.cases.map(c=>`<tr><td><details><summary>${Object.entries(c.args).map(([k,v])=>escapeHTML(k)+" = "+repr(v)).join(", ")||"No arguments"}</summary>
    <code>${escapeHTML(c.function)} · ${escapeHTML(c.source)}${c.state?" · "+repr(c.state):""}</code></details></td>
    <td><code>${repr(c.expected)}</code></td><td><code>${observed(c.head)}</code></td><td><code>${observed(c.candidate)}</code></td>
    <td>${badge(c.passed?"pass":c.head.skip?"skip":"fail")}</td></tr>`).join("")}</tbody></table></div>`;
}
function link(url,title){
  return url?.startsWith("https://github.com/")?`<a href="${escapeHTML(url)}" rel="noreferrer" target="_blank">${title} ↗</a>`:"";
}
function render(){
  const j=current, holder=$("detail");
  if(!j){
    holder.innerHTML=empty("Ready for a review",jobs.length?"Choose a review from the list.":me.operator?"Try the refund example or compare two versions of your own Python code.":"Reviews appear here when an enabled pull request changes.",me.operator&&!jobs.length?button("demo","Run refund example"):"");
    icons();return;
  }
  const r=j.result, files=r.files||[], findings=files.flatMap(f=>f.findings), checks=files.flatMap(f=>f.cases);
  const total=r.total||0;
  const patches=files.filter(f=>f.patch), tests=files.filter(f=>f.tests);
  const limitations=[...r.limitations||[],...files.flatMap(f=>f.limitations.map(t=>f.path+" · "+t))];
  let html=`<div class="info"><div class="row">${badge(state(j))}<span class="caption">${j.kind==="example"?"Example":j.kind==="workflow_run"?"Workflow triage":j.kind==="pull_request"?"GitHub pull request":"Local review"}</span>
    <div class="spacer"></div>${j.state==="done"?button("json",'<span data-icon="download"></span> Report'):""}</div>
    <h2>${escapeHTML(j.title)}</h2><div class="meta"><span><i data-icon="git"></i>${escapeHTML(j.repo)}</span><code>${short(j)}</code>
    <span><i data-icon="clock"></i>${date(j.created)}</span>${r.duration_ms!==undefined?`<span>· ${r.duration_ms} ms analysis</span>`:""}${link(j.published,"GitHub check")}</div>`;
  if(total){
    html+=`<div class="summary"><div class="row"><b>Regression checks</b><span class="caption">${r.passed} passed · ${r.failed} changed · ${r.skipped} skipped</span></div>
    <div class="track" aria-hidden="true">${checks.map(c=>`<i class="${c.passed?"ok":c.head.skip?"":"bad"}"></i>`).join("")}</div></div>`;
  }
  if(!total && r.files)html+='<p class="caption">Files checked statically · '+r.static_files+'. No comparable cases ran.</p>';
  html+="</div>";
  if(j.state!=="done")html+=empty(j.error||"Waiting for results",j.state==="failed"?"Review worker settings and submit a new review.":"This page updates automatically.");
  else if(r.ci){
    html+=`<div class="content">${r.ci.map(g=>`<div class="finding"><h3>${escapeHTML(g.name)}</h3><p>${escapeHTML(g.steps.join(" · "))}</p>
    ${g.diagnostics.map(d=>note(d.category+" × "+d.occurrences+" · "+d.action)).join("")||note("No matched signatures.")}${link(g.url,"View job")}</div>`).join("")}</div>`;
  }else if(r.files){
    const tabs=[["Findings",findings.length],["Checks",total],["Patch",patches.length],["Tests",tests.length]];
    html+=`<div class="tabs">${tabs.map(([name,n])=>`<button data-tab="${name}" aria-pressed="${tab===name}" class="${tab===name?"active":""}">${name}<span class="count">${n}</span></button>`).join("")}</div><div class="content">`;
    if(tab==="Findings")html+=(findings.length?findings.map(finding).join("")+`<p class="caption">Feedback informs future reviews. It never modifies your repository.</p>`:empty("No findings reported","Check scope and skipped cases before drawing conclusions."));
    if(tab==="Checks")html+=total?files.filter(f=>f.cases.length).map(cases).join("")+note("Bounded Python replay. Expand an input to see the reference source. A behaviour change may be intentional."):note("No cases could be replayed.");
    if(tab==="Patch")html+=patches.length?`<div class="row"><h3>Candidate patch</h3><div class="spacer"></div>${button("patch","Download patch")}</div>`+note("Passed the displayed cases in the bounded evaluator. Inspect the changes and run your full tests before merging.")+patches.map(f=>difference(f.patch)).join(""):note("No patch met the replay criteria.");
    if(tab==="Tests")html+=tests.length?note("Standalone unittest files execute real Python. Inspect the code and run in an isolated checkout.")+files.map((f,i)=>f.tests?`<div class="row"><span class="file">${escapeHTML(f.path)}</span><div class="spacer"></div>${button("tests-"+i,"Download tests")}</div><pre>${escapeHTML(f.tests)}</pre>`:"").join(""):note("No tests generated.");
    html+="</div>";
  }
  if(limitations.length)html+=`<div class="content"><details open><summary>Scope limits · ${limitations.length}</summary>${[...new Set(limitations)].map(note).join("")}</details></div>`;
  holder.innerHTML=html; icons();
}
function download(name,text){
  const a=document.createElement("a");
  const url=URL.createObjectURL(new Blob([text],{type:"text/plain;charset=utf-8"}));
  a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
async function submit(payload){
  const j=await api("reviews",payload);
  $("new").close();$("search").value="";$("repo").value="";
  view="inbox";selected=j.id;tab="Findings";await refresh(true);
}
function guard(fn){return async e=>{try{await fn(e);}catch(error){toast(error.message);}};}
$("createForm").onsubmit=guard(async e=>{
  e.preventDefault();
  const contracts=JSON.parse($("contracts").value||"[]");
  await submit({path:$("path").value,base:$("base").value,head:$("head").value,contracts});
});
$("fill").onclick=()=>{
  $("path").value="pricing.py";
  $("base").value="def shipping(total):\n    if total >= 500:\n        return 0\n    return 40\n";
  $("head").value=$("base").value.replace(">=",">");
  $("contracts").value=JSON.stringify([{file:"pricing.py",function:"shipping",args:{total:500},expected:0}],null,2);
};
$("demo").onclick=guard(()=>submit({example:true}));
$("compose").onclick=()=>$("new").showModal();
$("refresh").onclick=guard(()=>refresh(true));
$("settings").onclick=()=>{
  $("connectBody").innerHTML=`<p>Signed in as ${escapeHTML(me.name)}</p><h3>Visible repositories</h3>${me.repos.map(r=>`<code>${escapeHTML(r)}</code>`).join("")}
    ${note(me.github?"GitHub webhook configured. Installation and event delivery still require a live check.":"Local mode. Configure a GitHub App to review incoming changes.")}
    <p>${me.model?"Model integration configured for selected repositories.":"Model integration off. Deterministic checks are available."}</p>
    <a href="https://github.com/settings/apps" target="_blank" rel="noreferrer">GitHub App settings ↗</a>`;
  $("connections").showModal();
};
$("loginForm").onsubmit=guard(async e=>{
  e.preventDefault();const token=$("token").value.trim();$("token").value="";await api("login",{token});await enter();
});
$("logout").onclick=guard(async()=>{await api("logout",{});logoutLocal();await enter();});
function filtered(){list();if(!filter().some(j=>j.id===selected))select(filter()[0]?.id||"").catch(e=>toast(e.message));}
$("search").oninput=filtered;$("repo").onchange=filtered;
document.addEventListener("click",guard(async e=>{
  const b=e.target.closest("button");
  if(!b)return;
  const d=b.dataset;
  if(d.close!==undefined)b.closest("dialog").close();
  if(d.view){view=d.view;showView();}
  if(d.id)await select(d.id);
  if(d.tab){tab=d.tab;render();}
  if(d.action==="demo")await submit({example:true});
  if(d.action==="json")download("review-"+current.id.slice(0,8)+".json",JSON.stringify(current,null,2));
  if(d.action==="patch")download("candidate.patch",current.result.files.map(f=>f.patch).join(""));
  if(d.action?.startsWith("tests-")){
    const idx=Number(d.action.split("-")[1]);
    download("test_coderl_"+String(idx).padStart(2,"0")+".py",current.result.files[idx].tests);
  }
  if(d.decision){
    const row=b.closest("[data-fid]"),rid=current.id;
    await api(`reviews/${rid}/feedback/${row.dataset.fid}`,{decision:d.decision,note:row.querySelector("input").value});
    if(selected===rid){
      const item=await api("reviews/"+rid);
      if(selected===rid){
        current=item;
        row.querySelectorAll("[data-decision]").forEach(btn=>{
          btn.classList.toggle(btn.dataset.decision,btn===b);btn.setAttribute("aria-pressed",String(btn===b));
        });
        toast("Feedback saved for this repository");
      }
    }
  }
}));
async function boot(){
  icons();
  const token=new URLSearchParams(location.hash.slice(1)).get("token");
  if(token){
    history.replaceState(null,"",location.pathname);
    try{await api("login",{token});}catch{toast("This link expired. Open the current terminal link.");}
  }
  await enter();
  setInterval(()=>{if(me&&!document.hidden)refresh().catch(e=>toast(e.message));},4000);
}
boot().catch(error=>{logoutLocal();toast(error.message);});

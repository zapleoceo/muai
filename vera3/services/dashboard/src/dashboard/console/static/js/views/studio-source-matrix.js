/** The Studio source list is a read-only data grant, not a Hub token grant. Save the exact existing Policy shape with its revision. */
import { h } from "../dom.js";
import { api, toast } from "../kit.js";
import { patchChildren } from "../patch.js";
import { channels } from "./agent-fields.js";

export function studioSourceMatrix(host, ctx) {
  let profiles = null, busy = false, failed = "", readFailed = false;
  const uncertain = new Map();
  const content = h("div",{class:"aa-matrix-content"});
  const root = h("section",{class:"aa-page aa-embedded aa-studio-sources","aria-label":"Источники профилей Studio"},
    h("h2",{},"Источники Studio · только чтение"),content);
  host.replaceChildren(root);
  const strings = list => Array.isArray(list)&&list.every(value=>typeof value==="string");
  const complete = p => p && Number.isSafeInteger(p.rev)&&p.rev>=0 &&
    typeof p.role==="string"&&typeof p.department==="string"&&(p.lead===null||typeof p.lead==="string")&&
    strings(p.sources)&&strings(p.peers)&&(p.limit===null||Number.isInteger(p.limit))&&typeof p.rules==="string";
  const fields = p => ({rev:p.rev,role:p.role,department:p.department,lead:p.lead,sources:p.sources,peers:p.peers,limit:p.limit,rules:p.rules});
  const editable = row => complete(row.policy)&&!uncertain.has(row.agent_def_id);
  function update(rows) {
    if (busy) return;
    if (!Array.isArray(rows)) {profiles=null;readFailed=rows===null;paint();return;}
    readFailed=false;
    const prior = new Map((profiles||[]).map(row=>[row.agent_def_id,row]));
    profiles = rows.map(row=>prior.get(row.agent_def_id)?.policy?.rev>row.policy?.rev?prior.get(row.agent_def_id):row);
    for (const row of profiles) if(complete(row.policy)&&row.policy.rev>uncertain.get(row.agent_def_id))
      uncertain.delete(row.agent_def_id);
    paint();
  }
  async function readFresh() {
    const fresh=await api("studio/team");
    if(!Array.isArray(fresh?.agents))throw Error("Нет списка профилей");
    const hidden=fresh.templates?.agents||[];
    profiles=fresh.agents.filter(row=>!hidden.includes(row.agent_def_id));
    uncertain.clear();
    readFailed=false;
  }
  async function retry() {
    if(busy)return;
    busy=true;paint();
    try{await readFresh();failed="";}
    catch{failed="Не удалось перечитать источники Studio.";}
    finally{busy=false;paint();}
  }
  async function change(profile, id) {
    if (busy || !editable(profile)) return;
    busy = true; failed = ""; paint();
    const p = fields(profile.policy), next = p.sources.includes(id)?p.sources.filter(k=>k!==id):[...p.sources,id];
    try {
      const payload={...p,sources:next};
      const answer=await api("studio/policy/"+encodeURIComponent(profile.agent_def_id),payload);
      if(!complete(answer)||answer.rev<=p.rev||
          JSON.stringify({...fields(answer),rev:p.rev})!==JSON.stringify(payload)) throw Error("Сервер не подтвердил изменение");
      profiles = profiles.map(row=>row.agent_def_id===profile.agent_def_id?{...row,policy:answer}:row);
      toast("Доступ сохранён","success");
    } catch(error) {
      failed = error.status===409?"Не сохранено. Правила уже изменились, перечитываем.":"Сервер не подтвердил изменение.";
      // Reload from the server after a conflicting change. Do not show a guessed grant.
      uncertain.set(profile.agent_def_id,p.rev);
      try {await readFresh();}
      catch { /* The changed row stays unknown until a verified read. */ }
    } finally {busy=false;paint();}
  }
  function paint() {
    if (profiles === null || profiles === undefined) {
      patchChildren(content,[h("p",{class:"muted"},failed||(readFailed?"Источники Studio недоступны.":"Читаем источники…")),(failed||readFailed)&&
        h("button",{type:"button",class:"plain",onclick:retry,disabled:busy},"Повторить")].filter(Boolean)); return;
    }
    const keys = Object.entries(channels);
    const header = h("thead",{},h("tr",{},h("th",{scope:"col"},"Источник"),
      ...profiles.map(profile=>h("th",{scope:"col","data-key":profile.agent_def_id},
        editable(profile)?h("button",{type:"button",class:"aa-matrix-agent",
          onclick:()=>ctx.studio.profile(profile,"settings")},profile.name):profile.name,
        !profile.active&&h("small",{},"Неактивен")))));
    const rows = keys.map(([id,[title,hint]])=>h("tr",{"data-key":id},
      h("th",{scope:"row",title:hint},title),
      ...profiles.map(profile=>{
        const canEdit=editable(profile), allowed=canEdit&&profile.policy.sources.includes(id);
        return h("td",{"data-key":profile.agent_def_id},canEdit?
          h("button",{type:"button",role:"switch","aria-label":"Источник · "+title+" · "+profile.name,
            "aria-checked":String(!!allowed),"aria-disabled":busy?"true":null,class:"aa-matrix-switch",
            onclick:()=>change(profile,id)},allowed?"Есть":"Нет"):h("span",{class:"muted"},"Неизвестно"));
      })));
    patchChildren(content,[failed&&h("p",{role:"alert",class:"note error"},failed),
      (uncertain.size>0||profiles.some(row=>!complete(row.policy)))&&
        h("button",{type:"button",class:"plain",onclick:retry,disabled:busy},"Перечитать права Studio"),
      profiles.length?h("div",{class:"aa-matrix-scroll",tabIndex:0,"aria-label":"Матрица источников Studio"},
        h("table",{class:"kit-table aa-matrix"},header,h("tbody",{},...rows))):h("p",{class:"muted"},"Профилей Studio нет.")].filter(Boolean),true);
  }
  paint();
  return {update};
}

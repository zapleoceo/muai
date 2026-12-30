import { flowLine } from "./flows.js";
import { acceptedHistory } from "./prompt-history.js";
/** Правила именно профилей Studio, а не права всех участников Офиса. */
import {api,box,button,dialogSheet,form,h,label,sub,toast} from "../kit.js";

const key=a=>a.agent_def_id;
const complete=p=>p&&Number.isSafeInteger(p.rev)&&typeof p.role==="string"&&typeof p.department==="string"&&
  (p.lead===null||typeof p.lead==="string")&&Array.isArray(p.sources)&&Array.isArray(p.peers)&&
  typeof p.rules==="string";
const fields=p=>({rev:p.rev,role:p.role,department:p.department,lead:p.lead,sources:p.sources,peers:p.peers,rules:p.rules});
export function editPolicy(ctx,a,saved=()=>{}){
  const p=a.policy;
  const rules=h("textarea",{rows:5,value:p.rules,autofocus:true});
  dialogSheet("Правила · "+a.name,form("Сохранить",async close=>{
    if(rules.value===p.rules){close();return;}
    // Сервер требует полную политику с текущей ревизией.
    const update={...fields(p),rules:rules.value};
    const answer=await api("studio/policy/"+key(a),update);
    if(!complete(answer)||answer.rev<=p.rev||JSON.stringify({...fields(answer),rev:p.rev})!==JSON.stringify(update))
      throw Error("Сервер не подтвердил изменение. Обновите страницу.");
    if(close()){a.policy=answer;saved(answer);await ctx.reload();toast("Правила сохранены");}
  },label("Инструкции для модели",rules),acceptedHistory(["policy:"+key(a)]),
    sub("После изменения пересохраните процессы с этим профилем.")));
}

export function policyDetails(ctx,a){
  const p=a.policy;
  if(!complete(p))return sub("Правила не получены.");
  const names=new Map((ctx.team?.catalog || ctx.agents || []).map(item=>[key(item),item.name]));
  const text=box("prose",p.rules||"Дополнительных инструкций нет");
  return h("section",{class:"stack","data-studio-policy":key(a),"data-key":"policy:"+key(a),"data-local":String(p.rev)},
    h("h3",{},"Инструкции для модели"),text,
    sub("Передача результата: "+(p.peers.length?p.peers.map(id=>names.get(id)||id).join(", "):"только владельцу")),
    button("Изменить правила",()=>editPolicy(ctx,a,answer=>{text.textContent=answer.rules||"Дополнительных инструкций нет";}),"plain","edit"));
}

export function studioTemplates(ctx){
  const data=ctx.team;
  if(!data)return null;
  const saved=data.catalog.filter(a=>!ctx.agents.includes(a));
  const paused=data.allPlans.filter(p=>!data.plans.includes(p));
  if(!saved.length&&!paused.length)return null;
  const full={...ctx,agents:data.catalog};
  return h("details",{class:"tile","data-key":"studio-templates"},h("summary",{},"Стартовые шаблоны Studio"),
    box("stack",...saved.map(a=>button(a.name,()=>ctx.profile(a),"text")),
      ...paused.map(p=>flowLine(full,p))));
}

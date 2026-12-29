/** Правила именно профилей Studio, а не права всех участников Офиса. */
import {api,box,button,dialogSheet,empty,face,form,h,input,label,sub,tag,toast} from "../kit.js";
import {flowLine} from "./flows.js";

const key=a=>a.agent_def_id;
const complete=p=>p&&Number.isSafeInteger(p.rev)&&typeof p.role==="string"&&typeof p.department==="string"&&
  (p.lead===null||typeof p.lead==="string")&&Array.isArray(p.sources)&&Array.isArray(p.peers)&&
  (p.limit===null||Number.isInteger(p.limit))&&typeof p.rules==="string";
const fields=p=>({rev:p.rev,role:p.role,department:p.department,lead:p.lead,sources:p.sources,peers:p.peers,limit:p.limit,rules:p.rules});
const count=a=>a.used==null?"—":String(a.used);
const quota=a=>"Запросов сегодня: "+count(a)+(a.policy.limit==null?" · без лимита":" из "+a.policy.limit);

function editPolicy(ctx,a){
  const p=a.policy;
  const rules=h("textarea",{rows:5,value:p.rules,maxLength:3000,autofocus:true});
  const limit=input("Без лимита",{type:"number",min:1,max:100,value:p.limit??""});
  dialogSheet("Правила · "+a.name,form("Сохранить",async close=>{
    const daily=limit.value===""?null:Number(limit.value);
    if(rules.value===p.rules && daily===p.limit){close();return;}
    // Только эти два поля меняются. Сервер требует полную политику с текущей ревизией.
    const update={...fields(p),limit:daily,rules:rules.value};
    const answer=await api("studio/policy/"+key(a),update);
    if(!complete(answer)||answer.rev<=p.rev||JSON.stringify({...fields(answer),rev:p.rev})!==JSON.stringify(update))
      throw Error("Сервер не подтвердил изменение. Обновите страницу.");
    if(close()){await ctx.reload();toast("Правила сохранены");}
  },label("Инструкции для модели",rules),
    label("Лимит запросов в день",limit),
    sub("После изменения пересохраните процессы с этим профилем.")));
}

function policyCard(ctx,a,data,openProfile){
  const p=a.policy;
  if(!complete(p))return h("article",{class:"tile stack","data-studio-policy":key(a)},h("h2",{},a.name),sub("Правила не получены."));
  const names=new Map(data.catalog.map(item=>[key(item),item.name]));
  return h("article",{class:"tile stack","data-studio-policy":key(a)},
    box("row wrap",face(key(a)),box("copy",h("h2",{},a.name),sub([p.role,p.department].filter(Boolean).join(" · "))),
      tag(a.active?"Включён":"Выключен",a.active?"good":"neutral")),
    h("div",{class:"row wrap"},h("b",{},quota(a))),
    h("div",{},h("b",{},"Инструкции для модели"),box("prose",p.rules||"Дополнительных инструкций нет")),
    h("div",{class:"prose"},sub("Передача результата: "+(p.peers.length?p.peers.map(id=>names.get(id)||id).join(", "):"только владельцу"))),
    box("row wrap",button("Изменить правила",()=>editPolicy(ctx,a),"primary","edit"),
      button("Настройки профиля",()=>openProfile(ctx,a,"settings"),"plain","settings")));
}

export function studioPolicies(ctx,data,openProfile){
  const saved=data.catalog.filter(a=>!ctx.agents.includes(a));
  const paused=data.allPlans.filter(p=>!data.plans.includes(p));
  const full={...ctx,agents:data.catalog,team:{...data,agents:data.catalog,plans:data.allPlans}};
  full.profile=(a,tab,beforeOpen)=>{if(!beforeOpen||beforeOpen())openProfile(full,a,tab);};
  return box("pad",h("h1",{},"Правила работы Studio"),
    sub("Инструкции и дневные лимиты профилей Studio. Не системные права Офиса."),
    !ctx.agents.length&&empty("Нет рабочих профилей Studio."),
    ...ctx.agents.map(a=>policyCard(ctx,a,data,openProfile)),
    (saved.length+paused.length)>0&&h("details",{class:"tile"},h("summary",{},"Стартовые шаблоны Studio"),
      box("stack",...saved.map(a=>button(a.name,()=>openProfile(full,a),"text")), ...paused.map(p=>flowLine(full,p)))));
}

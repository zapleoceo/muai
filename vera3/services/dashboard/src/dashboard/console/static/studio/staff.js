/** Агенты: штат, карточка сотрудника, структура, коннекторы и правила департамента. */
import {h,box,span,face,button,icon,sub,modal,form,label,input,select,toast,api,tabs,errorPanel,empty,stamp} from "./ui.js";
import {budget,control} from "./center.js";
import {roles} from "./roles.js";
import {teamMap} from "./team-map.js";
import {facts} from "../js/views/executors.js";
import {departmentView,dutyPanel,toolPanel} from "./department.js";
import {structure} from "./roster.js";
import {editAgent,run} from "./agents.js";
import {channels,inputSummary,splitAgent} from "./agent-fields.js";
import {flowView,editFlow,attemptList,flowLine} from "./flows.js";

// дневной лимит необязателен (по умолчанию выключен): без него показываем только счёт за сегодня
const quota=a=>a.policy.limit?a.used+" / "+a.policy.limit:String(a.used);
const key=a=>a.agent_def_id;
const find=(ctx,k)=>ctx.team.catalog.find(a=>key(a)===k);
const name=(ctx,k)=>find(ctx,k)?.name||k;
const badge=a=>span(a.active?"Включён":"Черновик","tag "+(a.active?"ok":""));
const heading=(a,b)=>box("row between wrap",h("h1",{},a),b);
const chips=(ctx,ids)=>box("row wrap",...ids.map(k=>button(name(ctx,k),()=>profile(ctx,find(ctx,k)),"chip")));
function choices(data,selected){
  const inputs=data.map(([id,title,hint])=>{
    const toggle=h("input",{type:"checkbox",value:id,checked:selected.includes(id)});
    return [toggle,h("label",{class:"choice"},toggle,box("copy",h("b",{},title),sub(hint)))];
  });
  return {el:box("dual",...inputs.map(i=>i[1])),values:()=>inputs.filter(i=>i[0].checked).map(i=>i[0].value)};
}
function settings(ctx,a){
  const p=a.policy;
  const role=input("Должность",{value:p.role,maxLength:80,required:true}),dept=input("Отдел",{value:p.department,maxLength:80,required:true});
  const other=ctx.team.catalog.filter(x=>key(x)!==key(a)&&
    (ctx.agents.includes(x)||p.peers.includes(key(x))||p.lead===key(x)));
  const lead=select([["","Без руководителя"],...other.map(x=>[key(x),x.name])],p.lead||"");
  const rules=h("textarea",{rows:3,value:p.rules,maxLength:3000,placeholder:"Например, указывай период и источники в каждом отчёте"});
  const sources=choices(Object.entries(channels).map(([k,v])=>[k,...v]),p.sources);
  const peers=choices(other.map(x=>[key(x),x.name,x.policy.role]),p.peers);
  return form("Сохранить правила",async close=>{
    const body={rev:p.rev,role:role.value.trim(),department:dept.value.trim(),lead:lead.value||null,sources:sources.values(),peers:peers.values(),limit:p.limit,rules:rules.value};
    await api("studio/policy/"+key(a),body);
    if(!close())return;await ctx.reload();toast("Правила сохранены. Проверьте процессы агента.");
  },box("cols",label("Должность",role),label("Отдел",dept),label("Руководитель",lead)),
    label("Правила работы для модели",rules),h("h3",{},"Коннекторы · только чтение"),sources.el,
    h("h3",{},"Кому можно передавать результат"),sub("Передача возможна только по шагам процесса. Должность и подчинение сами по себе прав не дают."),
    other.length?peers.el:sub("Сначала создайте других сотрудников."),
    box("note","Изменения действуют сразу. Процессы с этим сотрудником нужно будет проверить и пересохранить."));
}
function preview(a){
  const slot=modal("Входные данные · "+a.name,empty("Читаем источники…"));
  api("studio/preview/"+key(a)).then(v=>slot.replaceChildren(sub("Текущие данные. При запуске они будут запрошены повторно."),h("pre",{class:"note"},JSON.stringify(v,null,2))))
    .catch(err=>slot.replaceChildren(box("error",err.message)));
}
function identity(ctx,a){
  const p=a.policy;
  const incoming=ctx.team.catalog.filter(x=>x.policy.peers.includes(key(a))).map(key);
  return box("stack ag-passport",h("h3",{},"Паспорт агента"),
    facts([["Настроенная модель",a.model],["Фактически ответила","Нет данных"],
      ["Окружение","Vera Studio · AIbroker"],["Устройство или облако","Определяется при запуске"],
      ["Руководитель",p.lead?name(ctx,p.lead):"Не назначен"]]),
    box("row wrap",a.active&&button("Дать задание",()=>run(ctx,a),"primary","play"),
    button("Изменить агента",()=>editAgent(ctx,a),"plain","edit"),button("Права и связи",()=>profile(ctx,a,"settings"),"plain","settings")),
    box("dual",box("tile stack",h("h3",{},"Зона ответственности"),h("b",{},a.zone||"Не задана"),box("prose",a.persona||"Нет инструкции")),
      box("tile stack",h("h3",{},"Правила работы"),span(p.rules||"Нет дополнительных инструкций"),sub("Сегодня · "+a.used+(p.limit?" из "+p.limit:"")+" запросов"))),
    box("tile stack",box("row wrap between",h("h3",{},"Входные данные"),p.sources.length>0&&button("Посмотреть данные",()=>preview(a),"text","overview")),
      span(inputSummary(a)),h("h3",{},"Принимает от"),incoming.length?chips(ctx,incoming):sub("Только от владельца"),
      h("h3",{},"Может передать"),p.peers.length?chips(ctx,p.peers):sub("Только владельцу")),
    sub(key(a)+" · версия "+a.version+" · "+stamp(a.created_at)));
}
export function profile(ctx,a,tab="card"){
  if(!a)return;
  const pane=box("stack");
  function paint(k){
    const nav=tabs([["card","Профиль"],["budget","Бюджет"],["duties","Обязанности"],["tools","Инструменты"],["work","Контроль"]],k,paint);
    pane.replaceChildren(nav);
    if(k==="card")pane.append(identity(ctx,a));
    if(k==="settings")pane.append(settings(ctx,a));
    if(k==="budget")pane.append(budget(ctx,a));
    const section={duties:dutyPanel,tools:toolPanel,work:control}[k];
    if(section){
      const part=box("stack",empty("Загрузка…"));pane.append(part);
      section(ctx,a).then(node=>part.replaceChildren(node)).catch(err=>part.replaceChildren(errorPanel(err,()=>paint(k))));
    }
    if(k==="work"){
      pane.append(box("row wrap",button("Версии",()=>paint("history"),"plain","clock"),
        button("Создать процесс",()=>editFlow(ctx,null,key(a)),"plain","links")));
      const flows=ctx.team.plans.filter(p=>p.steps.some(s=>s.agent===key(a)));
      pane.append(h("h3",{},"Процессы"),...(flows.length?flows.map(p=>flowLine(ctx,p)):[sub("Не участвует в процессах")]),
        h("h3",{},"Последние запросы"),attemptList(ctx,ctx.team.attempts.filter(r=>r.agent===key(a))));
    }
    if(k==="history"){
      const history=box("stack",empty("Загрузка…"));pane.append(history);
      api("studio/agents/"+key(a)+"/history").then(versions=>history.replaceChildren(...versions.map(v=>h("details",{class:"tile"},h("summary",{},"Версия "+v.version+" · "+stamp(v.created_at)),sub(v.model),box("note",v.persona),button("Взять за основу",()=>editAgent(ctx,{...splitAgent(v),version:a.version}),"plain")))))
        .catch(err=>history.replaceChildren(errorPanel(err,()=>paint(k))));
    }
  }
  paint(tab);
  modal(a.name,box("stack",box("row",face(key(a)),box("copy",h("b",{},a.policy.role),sub(a.policy.department)),badge(a)),pane));
}
function access(ctx){
  return box("pad",heading("Доступ агентов",button("Источники Веры",()=>ctx.open("sources"),"plain","links")),
    !ctx.agents.length?empty("Здесь появится, какие источники Веры получает каждый профиль Vera Studio при запуске. Профили создаются в разделе «Участники»."):sub("Эти данные агент получит при запуске. Выберите агента для изменения доступа."),
    ctx.agents.length>0&&box("source-access",...Object.entries(channels).map(([k,[title,hint]])=>{
      const ids=ctx.agents.filter(a=>a.policy.sources.includes(k)).map(key);
      const assignee=select([["","Назначить сотрудника…"],...ctx.agents.filter(a=>!ids.includes(key(a))).map(a=>[key(a),a.name])],"");
      assignee.setAttribute("aria-label","Назначить сотрудника · "+title);
      assignee.onchange=()=>{const a=find(ctx,assignee.value);assignee.value="";if(a)profile(ctx,{...a,policy:{...a.policy,sources:[...a.policy.sources,k]}},"settings");};
      return box("source-row",box("copy",h("b",{},title),sub(hint)),
        ids.length>0&&box("row wrap",...ids.map(id=>button(name(ctx,id),()=>profile(ctx,find(ctx,id),"settings"),"chip"))),
        ids.length<ctx.agents.length&&assignee);
    })));
}
function policies(ctx,data){
  const saved=data.catalog.filter(a=>!ctx.agents.includes(a));
  const paused=data.allPlans.filter(p=>!data.plans.includes(p));
  const full={...ctx,agents:data.catalog,team:{...data,agents:data.catalog,plans:data.allPlans}};
  full.profile=(a,tab)=>profile(full,a,tab);
  return box("pad",h("h1",{},"Правила Studio"),
    !ctx.agents.length&&empty("Здесь появятся правила работы профилей Vera Studio: дневной лимит запросов и кому можно передавать результат. Профили создаются в разделе «Участники»."),
    ...ctx.agents.map(a=>box("tile stack",box("row",face(key(a)),box("copy",h("b",{},a.name),sub("Сегодня · "+quota(a)+" · получателей "+a.policy.peers.length)),
      button("Настроить",()=>profile(ctx,a,"settings"),"plain","settings")),span(a.policy.rules||"Дополнительных правил нет"))),
    (saved.length+paused.length)>0&&h("details",{class:"tile"},h("summary",{},"Стартовые шаблоны Studio"),
      box("stack",sub("Здесь сохранены исходные профили и выключенные процессы. После изменения или запуска они появятся в рабочих списках."),
        ...saved.map(a=>button(a.name,()=>profile(full,a),"text")), ...paused.map(p=>flowLine(full,p)))));
}

export async function teamView(ctx,section){
  if(["department","disconnected","people"].includes(section))return teamMap(ctx,section);
  if(section==="org"){
    const [queue]=await Promise.all([ctx.load("queue?tab=active"),ctx.teamData().catch(()=>null)]);
    return box("pad ag-team",h("h1",{},"Структура по проектам"),structure(ctx,queue));
  }
  if(section==="duties")return roles(ctx);
  if(["dispatch","tools","knowledge"].includes(section))return departmentView(ctx,section);
  const data=await ctx.teamData();
  return ({access,policy:policies})[section]?.(ctx,data)??flowView(ctx,section,data);
}

/** Агенты: штат, карточка сотрудника, структура, коннекторы и правила департамента. */
import {h,box,span,face,button,icon,sub,modal,form,label,input,select,toast,api,tabs,errorPanel,empty,stamp} from "./ui.js";
import {center,budget,control} from "./center.js";
import {departmentView,dutyPanel,toolPanel} from "./department.js";
import {roster,structure} from "./roster.js";
import {editAgent,run,splitAgent} from "./agents.js";
import {flowView,editFlow,attemptList,flowLine} from "./flows.js";

const channels={
  queue:["Очередь Офиса","Количество задач по статусам"],
  activity:["Поток задач","Создано и закрыто по часам"],
  sla:["Сроки Офиса","Сводка за семь дней"],
  sources:["Источники Веры","Подключения и режим обработки"],
  hub:["Хаб Веры","Состояние серверов Веры и Брокера"],
  usage:["Расходы Веры","Лимиты, операции и затраты по дням"],
  pool:["Ключи Брокера","Количество по состоянию, без значений"]
};
// дневной лимит необязателен (по умолчанию выключен): без него показываем только счёт за сегодня
const quota=a=>a.policy.limit?a.used+" / "+a.policy.limit:String(a.used);
export const titles=keys=>keys.map(k=>channels[k]?.[0]||k).join(", ");
export const inputSummary=a=>a.policy.sources.length?"В запрос войдут данные из выбранных источников — "+titles(a.policy.sources)+".":"На входе только ваше задание и инструкция агента.";
const key=a=>a.agent_def_id;
const find=(ctx,k)=>ctx.team.catalog.find(a=>key(a)===k);
const name=(ctx,k)=>find(ctx,k)?.name||k;
const badge=a=>span(a.active?"Включён":"Черновик","tag "+(a.active?"ok":""));
const heading=(a,b)=>box("row between wrap",h("h1",{},a),b);
const chips=(ctx,ids)=>box("row wrap",...ids.map(k=>button(name(ctx,k),()=>profile(ctx,find(ctx,k)),"chip")));
function profiles(ctx,data){
  const q=input("Имя, роль, зона или модель",{type:"search","aria-label":"Поиск агентов",value:ctx.query||""});
  const groups=[...new Set(ctx.agents.map(a=>a.policy.department))];
  const group=select([["","Все отделы"],...groups.map(s=>[s,s])],groups.includes(ctx.dept)?ctx.dept:"");
  const filter=select([["all","Все статусы"],["on","Включены"],["off","Черновики"]],ctx.filter||"all");
  const list=box("staff-list");
  const paint=()=>{
    ctx.query=q.value;ctx.filter=filter.value;ctx.dept=group.value;
    const visible=ctx.agents.filter(a=>(!ctx.dept||a.policy.department===ctx.dept)&&(ctx.filter==="all"||a.active===(ctx.filter==="on"))&&
      [key(a),a.name,a.zone,a.model,a.policy.role,a.policy.department].join(" ").toLowerCase().includes(q.value.trim().toLowerCase()))
      .sort((a,b)=>Number(!!a.policy.lead)-Number(!!b.policy.lead)||a.name.localeCompare(b.name,"ru"));
    list.replaceChildren(box("staff-row colhead",...["Сотрудник", "Зона ответственности", "Источники","Сегодня","Статус",""].map(s=>span(s))),
      ...visible.map(a=>h("button",{class:"staff-row",onclick:()=>profile(ctx,a)},box("row",face(key(a)),box("copy",h("b",{},a.name),sub(a.policy.role))),
      box("copy",span(a.zone||"Без зоны"),sub(a.policy.department)),span(box("row",icon("links",15),String(a.policy.sources.length)),"connect"),
      span(quota(a),"quota"),badge(a),icon("next",15))));
    if(!visible.length)list.append(empty(data.agents.length?"Нет совпадений":"Создайте своего первого агента. Доступы можно настроить после создания."));
  };
  group.onchange=filter.onchange=q.oninput=paint;paint();
  return box("stack",h("h2",{},"Профили Studio"),box("filters",box("find",icon("search",16),q),group,filter),list);
}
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
  return box("stack",box("row wrap",a.active&&button("Дать задание",()=>run(ctx,a),"primary","play"),
    button("Изменить агента",()=>editAgent(ctx,a),"plain","edit"),button("Права и связи",()=>profile(ctx,a,"settings"),"plain","settings")),
    box("dual",box("tile stack",h("h3",{},"Зона ответственности"),h("b",{},a.zone||"Не задана"),box("prose",a.persona||"Нет инструкции")),
      box("tile stack",h("h3",{},"Правила работы"),span(p.rules||"Нет дополнительных инструкций"),sub("Сегодня · "+a.used+(p.limit?" из "+p.limit:"")+" запросов"),sub("Руководитель · "+(p.lead?name(ctx,p.lead):"нет")))),
    box("tile stack",box("row wrap between",h("h3",{},"Входные данные"),p.sources.length>0&&button("Посмотреть данные",()=>preview(a),"text","overview")),
      span(inputSummary(a)),sub("Модель · "+a.model),h("h3",{},"Принимает от"),incoming.length?chips(ctx,incoming):sub("Только от владельца"),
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
function org(ctx){
  const tree=(parent,seen=[])=>ctx.agents.filter(a=>(!a.policy.lead||!ctx.agents.includes(find(ctx,a.policy.lead))?null:a.policy.lead)===parent&&!seen.includes(key(a))).map(a=>
    box("branch",h("button",{class:"record",onclick:()=>profile(ctx,a)},face(key(a)),box("copy",h("b",{},a.name+" · "+a.policy.role),sub(a.policy.department+" · "+(a.zone||"Без зоны"))),badge(a),icon("next",16)),
      ...tree(key(a),[...seen,key(a)])));
  return box("stack",h("h2",{},"Связи профилей Studio"),
    box("tree",...tree(null)),h("h3",{},"Разрешённые передачи"),...ctx.agents.map(a=>box("row wrap",button(a.name,()=>profile(ctx,a,"settings"),"text"),icon("next",15),a.policy.peers.length?chips(ctx,a.policy.peers):sub("Только владельцу"))));
}
async function access(ctx){
  const runtime=await ctx.load("studio/runtime");
  return box("pad",heading("Доступ агентов",button("Хаб Веры",()=>ctx.open("hub"),"plain","links")),
    box("row wrap",button("Коннекторы",()=>ctx.open("connectors"),"primary","links"),
      button("Все входящие",()=>ctx.open("inbox"),"plain","jobs"),
      button("Источники Веры",()=>ctx.open("sources"),"plain","links")),
    box("dual",...runtime.sources.map(s=>box("tile stack",
      box("row between",h("h3",{},s.title),span(s.broken?"Нет связи":s.connected?"Подключён":"Отключён","tag "+(s.broken?"warn":s.connected?"ok":""))),sub(s.how)))),
    h("h3",{},"Данные для агентов"),
    !ctx.agents.length?empty("Пока нет профилей Studio с настроенными подключениями."):sub("Агент получает сводку при запуске. Нажмите на имя для изменения прав. Действия агента настраиваются в разделе «Инструменты»."),
    ctx.agents.length>0&&box("dual",...Object.entries(channels).map(([k,[title,hint]])=>{
      const ids=ctx.agents.filter(a=>a.policy.sources.includes(k)).map(key);
      const assignee=select([["","Назначить сотрудника…"],...ctx.agents.filter(a=>!ids.includes(key(a))).map(a=>[key(a),a.name])],"");
      assignee.onchange=()=>{const a=find(ctx,assignee.value);assignee.value="";if(a)profile(ctx,{...a,policy:{...a.policy,sources:[...a.policy.sources,k]}},"settings");};
      return box("tile stack",box("row",icon("links",18),h("h3",{},title)),sub(hint),box("row wrap",...ids.map(id=>button(name(ctx,id),()=>profile(ctx,find(ctx,id),"settings"),"chip")),!ids.length&&sub("Нет доступа у сотрудников")),ids.length<ctx.agents.length&&assignee);
    })));
}
function policies(ctx,data){
  const saved=data.catalog.filter(a=>!ctx.agents.includes(a));
  const paused=data.allPlans.filter(p=>!data.plans.includes(p));
  const full={...ctx,agents:data.catalog,team:{...data,agents:data.catalog,plans:data.allPlans}};
  full.profile=(a,tab)=>profile(full,a,tab);
  return box("pad",h("h1",{},"Правила Studio"),
    !ctx.agents.length&&empty("Нет настроенных профилей Studio."),
    ...ctx.agents.map(a=>box("tile stack",box("row",face(key(a)),box("copy",h("b",{},a.name),sub("Сегодня · "+quota(a)+" · получателей "+a.policy.peers.length)),
      button("Настроить",()=>profile(ctx,a,"settings"),"plain","settings")),span(a.policy.rules||"Дополнительных правил нет"))),
    (saved.length+paused.length)>0&&h("details",{class:"tile"},h("summary",{},"Стартовые шаблоны Studio"),
      box("stack",sub("Здесь сохранены исходные профили и выключенные процессы. После изменения или запуска они появятся в рабочих списках."),
        ...saved.map(a=>button(a.name,()=>profile(full,a),"text")), ...paused.map(p=>flowLine(full,p)))));
}

export async function teamView(ctx,section){
  if(section==="department")return center(ctx);
  if(["duties","dispatch","tools","knowledge"].includes(section))return departmentView(ctx,section);
  if(section!=="people"&&section!=="org"){
    const data=await ctx.teamData();
    return ({access,policy:policies})[section]?.(ctx,data)??flowView(ctx,section,data);
  }
  const staff=section==="people";
  const [office,studio]=await Promise.allSettled([ctx.load(staff?"overview":"queue?tab=active"),ctx.teamData()]);
  const actions=staff&&studio.value&&box("row wrap",
    studio.value.agents.length>0&&button("Новый процесс",()=>editFlow(ctx),"plain","links"),
    button("Новый агент",()=>editAgent(ctx),"primary","plus"));
  const retry=name=>errorPanel(new Error(name+" не отвечает. Данные недоступны."),()=>ctx.reload());
  return box("pad staff",heading(staff?"Штат Офиса":"Структура по проектам",actions),
    office.value?(staff?roster:structure)(ctx,office.value):retry("Офис"),
    studio.value?studio.value.agents.length>0&&(staff?profiles:org)(ctx,studio.value):retry("Studio"));
}

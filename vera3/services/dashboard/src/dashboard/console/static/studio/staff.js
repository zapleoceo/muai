/** Агенты: штат, карточка сотрудника, структура, коннекторы и правила департамента. */
import {h,box,span,face,button,icon,sub,modal,form,label,input,select,toast,api,tabs,errorPanel,empty,stamp} from "./ui.js";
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
const find=(ctx,k)=>ctx.agents.find(a=>key(a)===k);
const name=(ctx,k)=>find(ctx,k)?.name||k;
const badge=a=>span(a.active?"Активен":"Черновик","tag "+(a.active?"ok":""));
const heading=(a,b)=>box("row between wrap",h("h1",{},a),b);
const chips=(ctx,ids)=>box("row wrap",...ids.map(k=>button(name(ctx,k),()=>profile(ctx,find(ctx,k)),"chip")));
function people(ctx,data){
  const active=ctx.agents.filter(a=>a.active).length,waiting=data.runs.filter(r=>r.state==="review").length;
  const q=input("Имя, роль, зона или модель",{type:"search","aria-label":"Поиск агентов",value:ctx.query||""});
  const groups=[...new Set(ctx.agents.map(a=>a.policy.department))];
  const group=select([["","Все отделы"],...groups.map(s=>[s,s])],groups.includes(ctx.dept)?ctx.dept:"");
  const filter=select([["all","Все статусы"],["on","Активные"],["off","Черновики"]],ctx.filter||"all");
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
  const metric=(title,n,sym,section)=>button(box("row",span(icon(sym,19),"metric-icon "+section),box("copy",sub(title),h("h2",{},n)),icon("next",14)),()=>ctx.open(section),"tile metric");
  return box("pad staff",heading("Штат агентов",box("row wrap",button("Новый процесс",()=>editFlow(ctx),"plain","links"),button("Новый агент",()=>editAgent(ctx),"primary","plus"))),
    box("metrics",metric("Активны",active+" из "+ctx.agents.length,"team","org"),metric("Процессы",data.plans.length,"zones","flows"),metric("Согласования",waiting,"check","approvals")),
    box("filters",box("find",icon("search",16),q),group,filter),list);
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
  const other=ctx.agents.filter(x=>key(x)!==key(a));
  const lead=select([["","Без руководителя"],...other.map(x=>[key(x),x.name])],p.lead||"");
  const limit=input("Без лимита",{type:"number",min:1,max:100,value:p.limit??""});
  const rules=h("textarea",{rows:3,value:p.rules,maxLength:3000,placeholder:"Например, указывай период и источники в каждом отчёте"});
  const sources=choices(Object.entries(channels).map(([k,v])=>[k,...v]),p.sources);
  const peers=choices(other.map(x=>[key(x),x.name,x.policy.role]),p.peers);
  return form("Сохранить правила",async close=>{
    const body={rev:p.rev,role:role.value.trim(),department:dept.value.trim(),lead:lead.value||null,sources:sources.values(),peers:peers.values(),limit:limit.value?Number(limit.value):null,rules:rules.value};
    await api("studio/policy/"+key(a),body);
    if(!close())return;await ctx.reload();toast("Правила сохранены. Проверьте процессы агента.");
  },box("cols",label("Должность",role),label("Отдел",dept),label("Руководитель",lead),label("Лимит запросов в сутки · UTC+7",limit,"Пусто — без лимита")),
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
  const incoming=ctx.agents.filter(x=>x.policy.peers.includes(key(a))).map(key);
  return box("stack",box("row wrap",a.active&&button("Дать задание",()=>run(ctx,a),"primary","play"),
    button("Изменить агента",()=>editAgent(ctx,a),"plain","edit"),button("Создать процесс",()=>editFlow(ctx,null,key(a)),"plain","links")),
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
    const nav=tabs([["card","Карточка"],["settings","Права и связи"],["work","Задания"],["history","Версии"]],k,paint);
    pane.replaceChildren(nav);
    if(k==="card")pane.append(identity(ctx,a));
    if(k==="settings")pane.append(settings(ctx,a));
    if(k==="work"){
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
  const tree=(parent,seen=[])=>ctx.agents.filter(a=>(!a.policy.lead||!find(ctx,a.policy.lead)?null:a.policy.lead)===parent&&!seen.includes(key(a))).map(a=>
    box("branch",h("button",{class:"record",onclick:()=>profile(ctx,a)},face(key(a)),box("copy",h("b",{},a.name+" · "+a.policy.role),sub(a.policy.department+" · "+(a.zone||"Без зоны"))),badge(a),icon("next",16)),
      ...tree(key(a),[...seen,key(a)])));
  return box("pad",heading("Структура команды",button("Новый агент",()=>editAgent(ctx),"primary","plus")),
    sub("Выберите сотрудника, чтобы назначить руководителя и настроить получателей в разделе «Права и связи»."),
    box("tree",...tree(null)),h("h3",{},"Разрешённые передачи"),...ctx.agents.map(a=>box("row wrap",button(a.name,()=>profile(ctx,a,"settings"),"text"),icon("next",15),a.policy.peers.length?chips(ctx,a.policy.peers):sub("Только владельцу"))));
}
function access(ctx){
  return box("pad",heading("Коннекторы",button("Хаб Веры",()=>ctx.open("hub"),"plain","links")),
    sub("Агент получает сводку при запуске. Нажмите на имя для изменения прав. Прямого вызова инструментов MCP у сотрудников нет."),
    box("dual",...Object.entries(channels).map(([k,[title,hint]])=>{
      const ids=ctx.agents.filter(a=>a.policy.sources.includes(k)).map(key);
      const assignee=select([["","Назначить сотрудника…"],...ctx.agents.filter(a=>!ids.includes(key(a))).map(a=>[key(a),a.name])],"");
      assignee.onchange=()=>{const a=find(ctx,assignee.value);assignee.value="";if(a)profile(ctx,{...a,policy:{...a.policy,sources:[...a.policy.sources,k]}},"settings");};
      return box("tile stack",box("row",icon("links",18),h("h3",{},title)),sub(hint),box("row wrap",...ids.map(id=>button(name(ctx,id),()=>profile(ctx,find(ctx,id),"settings"),"chip")),!ids.length&&sub("Нет доступа у сотрудников")),ids.length<ctx.agents.length&&assignee);
    })));
}
function policies(ctx){
  return box("pad",h("h1",{},"Правила департамента"),
    box("tile stack",h("h3",{},"Общие ограничения"),span("Только подключённые сводки. Для передачи результата нужны разрешение отправителя и шаг процесса. Ручная проверка включается для каждой передачи."),
      sub("Дневной лимит необязателен и задаётся в карточке сотрудника. Если он задан, учитываются все попытки, включая ошибки; сброс в полночь по UTC+7. Изменение роли, прав или модели требует повторного сохранения процесса.")),
    ...ctx.agents.map(a=>box("tile stack",box("row",face(key(a)),box("copy",h("b",{},a.name),sub("Сегодня · "+quota(a)+" · получателей "+a.policy.peers.length)),
      button("Настроить",()=>profile(ctx,a,"settings"),"plain","settings")),span(a.policy.rules||"Дополнительных правил нет"))));
}
export function teamView(ctx,section,data){
  return ({people,org,access,policy:policies})[section]?.(ctx,data)??flowView(ctx,section,data);
}

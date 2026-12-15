/** Вера: источники и загрузка истории, параметры обработки, хаб MCP, его вызовы, подключённые проекты. */
import {h,box,span,sub,button,icon,modal,api,form,toast,input,label,select,stamp,empty} from "./ui.js";

function connectionStatus(server){
  if(!server.enabled)return span("Отключён","tag");
  if(!server.health_at||!server.health||server.health==="unknown")return span("Нет проверки","tag");
  const ok=["healthy","ok"].includes(server.health);
  return span(ok?"Доступен":server.health,"tag "+(ok?"ok":"warn"));
}
function connectedProjects(ctx,endpoints){
  const projects=new Map();
  for(const server of endpoints){
    if(!projects.has(server.project))projects.set(server.project,[]);
    projects.get(server.project).push(server);
  }
  return box("pad",h("h1",{},"Подключения проектов"),
    sub("Серверы из хаба MCP. Состояние указано на момент последней проверки."),
    ...[...projects].map(([project,servers])=>box("tile stack",
      box("row between",h("h3",{},project),sub("Включено "+servers.filter(s=>s.enabled).length+" из "+servers.length)),
      ...servers.map(s=>box("row between wrap",box("copy",h("b",{},s.title||s.slug),
        sub([s.transport,stamp(s.health_at)].join(" · "))),connectionStatus(s))))),
    !projects.size&&empty("В хабе MCP нет серверов проектов."),
    button("Открыть хаб MCP",()=>ctx.open("hub"),"text","links"));
}
const hourlyLimit=n=>n==null?"Лимит неизвестен":Number(n)===0?"Без лимита":"До "+n+" в час";
const settingNames={monitor_throttle_min:"Повтор уведомлений",monitor_fail_streak:"Ошибок подряд до уведомления",
  monitor_ok_streak:"Успешных проверок до восстановления",monitor_tg_silence_h:"Допустимая тишина в Telegram",
  monitor_backlog_enabled:"Оповещения об очереди разбора",backfill_max_per_hour:"Лимит разбора событий в час",
  no_provider_cooldown_min:"Пауза при недоступности модели",budget_cap_cooldown_min:"Пауза при исчерпании бюджета"};
function change(ctx,s){
  const bool=s.kind==="bool";
  const field=bool?select([["0","Выключены"],["1","Включены"]],s.value):input("",{type:"number",min:0,max:1000000,step:1,value:s.value,required:true});
  modal("Настройка Веры",form("Применить",async close=>{
    await api("studio/settings/"+s.key,{value:Number(field.value)});if(!close())return;ctx.reload();toast("Настройка изменена");
  },label(settingNames[s.key]||s.label,field,bool?null:"Единица · "+s.unit+" · По умолчанию "+s.default),
    box("note",s.key==="backfill_max_per_hour"?"0 снимает ограничение запросов. Значение влияет на нагрузку Брокера.":"Изменение действует для работающей Веры.")));
}
async function processing(ctx){
  const options=await ctx.load("studio/settings");
  return box("pad",h("h1",{},"Параметры обработки"),...options.map(s=>h("button",{class:"record",onclick:()=>change(ctx,s)},
    box("copy",h("b",{},settingNames[s.key]||s.label)),span(s.key==="backfill_max_per_hour"?hourlyLimit(s.value):s.kind==="bool"?(s.value==="1"?"Вкл":"Выкл"):s.value+" "+s.unit,"tag"),icon("next",16))),
    !options.length&&empty("Нет доступных параметров обработки."));
}
function backfill(ctx,data){
  const action=data.paused?"Возобновить":"Приостановить";
  modal(action+" загрузку истории?",form(action,async close=>{
    await api("studio/backfill",{paused:!data.paused});if(!close())return;ctx.reload();toast("Режим обновлён");
  },box("note","Меняется режим фоновой обработки старых материалов Веры. "+hourlyLimit(data.hourly))));
}
export async function veraView(ctx,section){
  if(section==="processing")return processing(ctx);
  if(section==="sources"){
    const data=await ctx.load("studio/runtime");
    return box("pad",box("row between wrap",h("h1",{},"Источники Веры"),button("Параметры обработки",()=>ctx.open("processing"),"plain","settings")),
      box("tile row wrap",span(icon("clock",22),"app-symbol vera"),box("copy",h("b",{},"Загрузка истории"),sub((data.paused?"На паузе":"Включена")+" · "+hourlyLimit(data.hourly))),
        button(data.paused?"Возобновить":"Приостановить",()=>backfill(ctx,data),"plain",data.paused?"play":"pause")),
      box("dual",...data.sources.map(s=>box("tile stack",box("row between",h("h3",{},s.title),span(s.broken?"Сбой":s.connected?"Подключён":"Отключён","tag "+(s.broken?"warn":s.connected?"ok":""))),sub(s.how)))),
      !data.sources.length&&empty("В реестре нет источников с проверкой состояния."),
      button("Коннекторы",()=>ctx.open("connectors"),"primary","links"),
      button("Все входящие",()=>ctx.open("inbox"),"plain","jobs"),
      button("Открыть хаб MCP",()=>ctx.open("hub"),"text","links"));
  }
  const {endpoints,members,events}=await ctx.load("studio/hub");
  if(section==="connected")return connectedProjects(ctx,endpoints);
  const log=section==="hublog",q=input(log?"Клиент, метод, инструмент":"Проект, сервер или протокол",{type:"search"}),list=box("stack");
  function paint(){
    const rows=(log?events:endpoints).filter(x=>JSON.stringify(x).toLowerCase().includes(q.value.trim().toLowerCase()));
    list.replaceChildren(...rows.map(x=>log?box("record",box("copy",h("b",{},[x.agent,x.tool||x.method].join(" → ")),sub([stamp(x.created_at),x.project,x.upstream].filter(Boolean).join(" · "))),span(x.status,"tag"),sub((x.duration_ms??"—")+" мс")):
      box("record",icon("links"),box("copy",h("b",{},x.title||x.slug),sub(x.project+"/"+x.slug+" · "+x.transport+" · "+(x.tool_count??"—")+" инстр.")),sub(stamp(x.health_at)),connectionStatus(x))));
    if(!rows.length)list.append(empty("Нет записей"));
  }
  q.oninput=paint;paint();
  return box("pad",h("h1",{},log?"Вызовы хаба":"Хаб MCP"),
    !log&&box("metrics",...[["Серверы",endpoints.length],["Включены",endpoints.filter(x=>x.enabled).length],["Клиенты",members.length]].map(([n,v])=>box("tile",sub(n),h("h2",{},v)))),
    !log&&h("details",{class:"tile"},h("summary",{},"Клиенты и разрешённые подключения"),...members.map(m=>box("record",box("copy",h("b",{},m.name),sub((m.allow||[]).join?.(", ")||"Нет подключений"),sub(stamp(m.last_seen_at))),span(m.enabled?"Включён":"Выключен","tag")))),
    sub(log?"Последние 150 вызовов без аргументов и ответов":"Инвентаризация хаба Веры. У сотрудников департамента отдельные настройки доступа."),q,list);
}

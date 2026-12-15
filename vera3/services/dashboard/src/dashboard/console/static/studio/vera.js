/** Вера: источники и загрузка истории, параметры обработки, хаб MCP, его вызовы, подключённые проекты. */
import {h,box,span,sub,button,icon,modal,api,form,toast,input,label,select,stamp,empty} from "./ui.js";

function connectionStatus(server){
  if(!server.enabled)return span("Отключён","tag");
  if(!server.health_at||!server.health||server.health==="unknown")return span("Нет проверки","tag");
  const ok=["healthy","ok"].includes(server.health);
  return span(ok?"Доступен":server.health,"tag "+(ok?"ok":"warn"));
}
function connectedProjects(endpoints){
  const projects=new Map();
  for(const server of endpoints){
    if(!projects.has(server.project))projects.set(server.project,[]);
    projects.get(server.project).push(server);
  }
  return box("pad",h("h1",{},"Подключения проектов"),
    sub("Серверы из хаба MCP. Состояние указано на момент последней проверки."),
    projects.size>0&&box("source-grid",...[...projects].map(([project,servers])=>box("tile stack",
      box("row between",h("h3",{},project),sub("Включено "+servers.filter(s=>s.enabled).length+" из "+servers.length)),
      ...servers.map(s=>box("row between wrap",box("copy",h("b",{},s.title||s.slug),
        sub([s.transport,stamp(s.health_at)].join(" · "))),connectionStatus(s)))))),
    !projects.size&&empty("В хабе MCP нет серверов проектов."));
}
const hourlyLimit=n=>n==null?"Лимит неизвестен":Number(n)===0?"Без лимита":"До "+n+" в час";
const controls = {
  monitor_throttle_min: ["Напомнить о сбое", "Как часто повторять предупреждение, пока проблема остаётся."],
  monitor_fail_streak: ["Сообщить о сбое", "После скольких неудачных проверок отправить предупреждение."],
  monitor_ok_streak: ["Сообщить о восстановлении", "Сколько успешных проверок нужно для отбоя тревоги."],
  monitor_tg_silence_h: ["Проверить приём Telegram", "Если за это время нет ни одного события Telegram, Вера проверит связь. На скорость разбора этот срок не влияет."],
  monitor_backlog_enabled: ["Очередь растёт", "Уведомлять, если Вера не успевает разбирать входящие."],
  backfill_max_per_hour: ["Лимит разбора", "Сколько запросов к моделям можно делать за час. За один запрос Вера может разобрать несколько сообщений. Ноль снимает лимит."],
  no_provider_cooldown_min: ["Нет доступной модели", "Через сколько повторить запрос, если все провайдеры недоступны."],
  budget_cap_cooldown_min: ["Достигнут лимит расходов", "Через сколько снова проверить доступность операции у Брокера."],
};
const titleOf = s => controls[s.key]?.[0] || s.label;
const explain = s => controls[s.key]?.[1] || s.description || "";
function settingValue(s) {
  if (s.key === "backfill_max_per_hour") return hourlyLimit(s.value);
  if (s.kind === "bool") return Number(s.value) ? "Вкл" : "Выкл";
  if (s.key.endsWith("_streak")) return s.value + " подряд";
  const n = Number(s.value);
  return s.key.endsWith("_min") && n && !(n % 60) ? n / 60 + " ч" : s.value + " " + s.unit;
}
function change(ctx,s){
  const bool=s.kind==="bool";
  const field=bool?select([["0","Выключены"],["1","Включены"]],s.value):input("",{type:"number",min:0,max:1000000,step:1,value:s.value,required:true});
  modal(titleOf(s),form("Применить",async close=>{
    await api("studio/settings/"+s.key,{value:Number(field.value)});if(!close())return;ctx.reload();toast("Настройка изменена");
  },label(bool?"Уведомления":"Значение · "+s.unit,field,bool?null:"По умолчанию "+s.default),
    box("note",explain(s))));
}
async function processing(ctx){
  const options=await ctx.load("studio/settings");
  function group(title,sym,rows) {
    return rows.length > 0 && box("control-group",h("h2",{},icon(sym,18),title),
      ...rows.map(s=>h("button",{class:"control-row",onclick:()=>change(ctx,s)},
        box("copy",h("b",{},titleOf(s)),sub(explain(s))),span(settingValue(s),"tag"),icon("next",15))));
  }
  const alert = s => s.key.startsWith("monitor_");
  return box("pad control-page",h("h1",{},"Правила работы Веры"),
    box("control-grid",group("Когда предупредить","broker",options.filter(alert)),
      group("Обработка и повторы","clock",options.filter(s=>!alert(s)))),
    !options.length&&empty("Нет доступных настроек."));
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
    return box("pad",h("h1",{},"Источники Веры"),
      box("tile row wrap",span(icon("clock",22),"app-symbol vera"),box("copy",h("b",{},"Загрузка истории"),sub((data.paused?"На паузе":"Включена")+" · "+hourlyLimit(data.hourly))),
        button(data.paused?"Возобновить":"Приостановить",()=>backfill(ctx,data),"plain",data.paused?"play":"pause")),
      data.sources.length>0&&box("source-grid",...data.sources.map(s=>box("tile stack",box("row between",h("h3",{},s.title),span(s.broken?"Сбой":s.connected?"Подключён":"Отключён","tag "+(s.broken?"warn":s.connected?"ok":""))),sub(s.how)))),
      !data.sources.length&&empty("В реестре нет источников с проверкой состояния."),
      button("Коннекторы",()=>ctx.open("connectors"),"primary","links"),
      button("Все входящие",()=>ctx.open("inbox"),"plain","jobs"),
      button("Открыть хаб MCP",()=>ctx.open("hub"),"text","links"));
  }
  const {endpoints,members,events}=await ctx.load("studio/hub");
  if(section==="connected")return connectedProjects(endpoints);
  const log=section==="hublog",q=input(log?"Клиент, метод, инструмент":"Проект, сервер или протокол",{type:"search"}),list=box("stack");
  function paint(){
    const rows=(log?events:endpoints).filter(x=>JSON.stringify(x).toLowerCase().includes(q.value.trim().toLowerCase()));
    list.replaceChildren(...rows.map(x=>log?box("record",box("copy",h("b",{},[x.agent,x.tool||x.method].join(" → ")),sub([stamp(x.created_at),x.project,x.upstream].filter(Boolean).join(" · "))),span(x.status,"tag"),sub((x.duration_ms??"—")+" мс")):
      box("record",icon("links"),box("copy",h("b",{},x.title||x.slug),sub(x.project+"/"+x.slug+" · "+x.transport+" · "+(x.tool_count??"—")+" инстр.")),sub(stamp(x.health_at)),connectionStatus(x))));
    if(!rows.length)list.append(empty("Нет записей"));
  }
  q.oninput=paint;paint();
  return box("pad",h("h1",{},log?"Вызовы хаба":"Хаб MCP"),
    !log&&sub("Серверов включено · "+endpoints.filter(x=>x.enabled).length+" из "+endpoints.length+" · Клиентов · "+members.length),
    !log&&h("details",{class:"tile"},h("summary",{},"Клиенты и разрешённые подключения"),...members.map(m=>box("record",box("copy",h("b",{},m.name),sub((m.allow||[]).join?.(", ")||"Нет подключений"),sub(stamp(m.last_seen_at))),span(m.enabled?"Включён":"Выключен","tag")))),
    sub(log?"Последние 150 вызовов без аргументов и ответов":"Инвентаризация хаба Веры. У сотрудников департамента отдельные настройки доступа."),q,list);
}

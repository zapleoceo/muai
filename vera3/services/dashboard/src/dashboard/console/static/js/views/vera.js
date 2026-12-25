/** Вера: источники и загрузка истории, параметры обработки, хаб MCP, его вызовы, подключённые проекты. */
import {h,box,span,sub,button,icon,modal,api,form,toast,input,label,select,stamp,empty} from "../kit.js";
import {style} from "../apps.js";
import {patchChildren} from "../patch.js";
import {hubData,invalidate} from "../store.js";
import {connectorLabel,connectorTone} from "../connector-states.js";
import {callStatus,lastCallNote,serverStatus as connectionStatus} from "./hub-status.js";
import {addCategory,addConnector,hubConnectionStatus,hubNeedsSetup,hubSwitch,openHubConnector} from "./vera-hub-edit.js";

function connectedProjects(endpoints){
  const projects=new Map();
  for(const server of endpoints){
    if(!projects.has(server.project))projects.set(server.project,[]);
    projects.get(server.project).push(server);
  }
  return box("pad vera-page",h("h1",{},"Подключения проектов"),
    sub("Серверы из хаба MCP. Состояние указано на момент последней проверки."),
    projects.size>0&&box("source-grid",...[...projects].map(([project,servers])=>box("tile stack",
      box("row between wrap",h("h3",{},project),sub("Включено "+servers.filter(s=>s.enabled).length+" из "+servers.length)),
      ...servers.map(s=>box("row between wrap",box("copy",h("b",{},s.title||s.slug),
        sub([s.transport,stamp(s.health_at)].join(" · "))),connectionStatus(s)))))),
    !projects.size&&empty("В хабе MCP нет серверов проектов."));
}
const hourlyLimit=n=>n==null?"Лимит неизвестен":Number(n)===0?"Без лимита":"До "+n+" в час";
const controls = {
  office_waiting_signal: ["Задачи без исполнителя", "Писать в Telegram, когда задачи Офиса долго никто не берёт."],
  registration_archive: ["Архив неактивных регистраций", "Сначала одна проверочная пачка до 50 записей, после сверки по пачке в час. Без проверочной пачки архив раз в час не начнётся. Ничего не удаляется."],
  monitor_throttle_min: ["Напомнить о сбое", "Как часто повторять предупреждение, пока проблема остаётся."],
  monitor_fail_streak: ["Сообщить о сбое", "После скольких неудачных проверок отправить предупреждение."],
  monitor_ok_streak: ["Сообщить о восстановлении", "Сколько успешных проверок нужно для отбоя тревоги."],
  monitor_tg_silence_h: ["Проверить приём Telegram", "Если за это время нет ни одного события Telegram, Вера проверит связь. На скорость разбора этот срок не влияет."],
  monitor_backlog_enabled: ["Очередь растёт", "Уведомлять, если Вера не успевает разбирать входящие."],
  backfill_max_per_hour: ["Лимит разбора", "Запросов к модели за час. Один запрос может охватить несколько сообщений. Ноль снимает лимит."],
  no_provider_cooldown_min: ["Нет доступной модели", "Через сколько повторить запрос, если все провайдеры недоступны."],
  budget_cap_cooldown_min: ["Достигнут лимит расходов", "Через сколько снова проверить доступность операции у Брокера."],
};
const choices = { registration_archive: [["0", "Выключен"], ["1", "Одна проверочная пачка"], ["2", "Раз в час"]] };
const titleOf = s => controls[s.key]?.[0] || s.label;
const explain = s => controls[s.key]?.[1] || s.description || "";
function settingValue(s) {
  if (s.key === "backfill_max_per_hour") return hourlyLimit(s.value);
  if (choices[s.key]) return choices[s.key].find(([value]) => value === String(s.value))?.[1] || "Неизвестно";
  if (s.kind === "bool") return Number(s.value) ? "Вкл" : "Выкл";
  if (s.key.endsWith("_streak")) return s.value + " подряд";
  const n = Number(s.value);
  return s.key.endsWith("_min") && n && !(n % 60) ? n / 60 + " ч" : s.value + " " + s.unit;
}
function change(ctx,s){
  const bool=s.kind==="bool";
  const options=choices[s.key]||(bool&&[["0","Выключены"],["1","Включены"]]);
  const field=options?select(options,s.value):input("",{type:"number",min:0,max:1000000,step:1,value:s.value,required:true});
  modal(titleOf(s),form("Применить",async close=>{
    await api("studio/settings/"+s.key,{value:Number(field.value)});if(!close())return;ctx.reload();toast("Настройка изменена");
  },label(bool?"Уведомления":options?"Режим":"Значение · "+s.unit,field,options?null:"По умолчанию "+s.default),
    box("note",explain(s))));
}
async function processing(ctx){
  const [options,deployed]=await Promise.all([ctx.load("studio/settings"),ctx.load("vera/deploy-params")]);
  function group(title,sym,rows) {
    return rows.length > 0 && box("control-group",h("h2",{},icon(sym,18),title),
      ...rows.map(s=>h("button",{class:"control-row",onclick:()=>change(ctx,s)},
        box("copy",h("b",{},titleOf(s)),sub(explain(s))),span(settingValue(s),"tag"),icon("next",15))));
  }
  const alert = s => s.key.startsWith("monitor_");
  return box("pad vera-page control-page",h("h1",{},"Правила работы Веры"),
    box("control-grid",group("Когда предупредить","broker",options.filter(alert)),
      group("Обработка и повторы","clock",options.filter(s=>!alert(s))),
      box("control-group",h("h2",{},icon("settings",18),"Параметры развёртывания"),
        ...deployed.map(p=>h("div",{class:"control-row",title:p.name},box("copy",h("b",{},p.title)),
          span(p.value==null?"Не задано":[p.value,p.unit].filter(Boolean).join(" "),"tag"))),
        box("note","Только просмотр: меняются на сервере."),
        h("details",{},h("summary",{},"Служебное"),...deployed.map(p=>sub(`${p.title}: ${p.name}`))))),
    !options.length&&empty("Нет доступных настроек."));
}
function backfill(ctx,data){
  const action=data.paused?"Возобновить":"Приостановить";
  modal(action+" загрузку истории?",form(action,async close=>{
    await api("studio/backfill",{paused:!data.paused});if(!close())return;ctx.reload();toast("Режим обновлён");
  },box("note","Меняется режим фоновой обработки старых материалов Веры. "+hourlyLimit(data.hourly))));
}
export async function veraView(ctx,section){
  await style("vera");
  if(section==="processing")return processing(ctx);
  if(section==="sources"){
    const data=await ctx.load("studio/runtime");
    return box("pad vera-page",h("h1",{},"Источники Веры"),
      box("tile row wrap vera-history",span(icon("clock",22),"app-symbol vera"),box("copy",h("b",{},"Загрузка истории"),sub((data.paused?"На паузе":"Включена")+" · "+hourlyLimit(data.hourly))),
        button(data.paused?"Возобновить":"Приостановить",()=>backfill(ctx,data),"plain",data.paused?"play":"pause")),
      data.sources.length>0&&box("source-grid",...data.sources.map(s=>box("tile stack",box("row between wrap",h("h3",{},s.title),span(connectorLabel(s.state),"tag "+connectorTone(s.state))),sub([s.how,s.last_seen&&"Сигнал · "+stamp(s.last_seen)].filter(Boolean).join(" · "))))),
      !data.sources.length&&empty("Нет коннекторов."),
      box("toolbar vera-links",button("Коннекторы",()=>ctx.open("connectors"),"primary","links"),
      button("Все входящие",()=>ctx.open("inbox"),"plain","jobs"),
      button("Открыть хаб MCP",()=>ctx.open("hub"),"text","links")));
  }
  const [studio,status]=await Promise.all([
    ctx.load("studio/hub"),
    ["connected","hublog"].includes(section) ? null : hubData(),
  ]);
  const {endpoints,members,events}=studio;
  if(section==="connected")return connectedProjects(endpoints);
  const log=section==="hublog",q=input(log?"Клиент, метод, инструмент":"Проект, сервер или протокол",{type:"search"}),list=box("stack");
  const flatten=data=>(data?.categories || []).flatMap(group=>group.connectors.map(row=>{
    const [project,slug]=row.id.split("/");
    return {...row,project,slug,category:group.title};
  }));
  let personal=flatten(status),version=0;
  async function refresh(live=false){
    const current=++version;
    if (!live) invalidate();
    const data=await hubData();
    if (current!==version) return;
    personal=flatten(data);
    paint();
  }
  function checkButton(x){
    if (!x.enabled || hubNeedsSetup(x)) return null;
    const check=button("Проверить сейчас",async()=>{
      check.disabled=true;
      try {
        await api("hub/check",{project:x.project,slug:x.slug});
        await refresh();
      } catch(error){toast(error.message);}
      finally{check.disabled=false;}
    },"plain");
    return check;
  }
  function logRow(x){
    return box("record vera-call",box("copy",h("b",{},[x.agent,x.tool||x.method].join(" → ")),
      sub([stamp(x.created_at),x.project,x.upstream].filter(Boolean).join(" · "))),callStatus(x.status),
      sub((x.duration_ms??"—")+" мс"));
  }
  function connectorRows(title,rows){
    return rows.length && h("section",{class:"stack","data-key":title},h("h2",{},title),...rows.map(x=>
      h("div",{class:"record vera-endpoint","data-key":x.id},icon("links"),box("copy",h("b",{},x.title||x.slug),
        sub([x.category,x.id,x.checked_at&&"Проверка "+stamp(x.checked_at)].filter(Boolean).join(" · ")),
        sub([x.last_ok_at&&"Последний успех "+stamp(x.last_ok_at),x.tools!=null&&"Инструментов "+x.tools,
          x.error].filter(Boolean).join(" · "))),
      hubConnectionStatus(x),box("toolbar",checkButton(x),button("Подключить",()=>openHubConnector(x,refresh),"plain"),hubSwitch(x,refresh)))));
  }
  function paint(){
    const rows=(log?events:personal).filter(x=>JSON.stringify(x).toLowerCase().includes(q.value.trim().toLowerCase()));
    if (!rows.length){list.replaceChildren(empty(q.value.trim()?"Совпадений нет":"Нет записей"));return;}
    if(log){list.replaceChildren(...rows.map(logRow));return;}
    patchChildren(list,[
      connectorRows("Включённые",rows.filter(x=>x.enabled && !hubNeedsSetup(x))),
      connectorRows("Требуют настройки",rows.filter(hubNeedsSetup)),
      connectorRows("Выключенные",rows.filter(x=>!x.enabled)),
    ].filter(Boolean),true);
  }
  if (!log) {
    list.dataset.hubLive="";
    list.addEventListener("hubchange",()=>refresh(true).catch(error=>toast(error.message)));
  }
  q.setAttribute("aria-label",log?"Поиск по вызовам":"Поиск подключений");
  q.oninput=paint;paint();
  return box("pad vera-page",h("h1",{},log?"Вызовы хаба":"Хаб MCP"),
    !log&&box("toolbar",button("Добавить коннектор",()=>addConnector(refresh),"primary"),
      button("Добавить категорию",()=>addCategory(refresh),"plain")),
    !log&&h("details",{class:"tile"},h("summary",{},"Клиенты и разрешённые подключения"),...members.map(m=>box("record",box("copy",h("b",{},m.name),sub((m.allow||[]).join?.(", ")||"Нет подключений"),sub(stamp(m.last_seen_at))),span(m.enabled?"Включён":"Выключен","tag")))),
    log&&box("note",lastCallNote(events,members,stamp)),
    log&&sub("Последние 150 вызовов без аргументов и ответов"),q,list);
}

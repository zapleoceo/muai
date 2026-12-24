/** Точки событий за час и отдельная отметка последнего сигнала регистрации. */
import { h, icon } from "../kit.js";
import { parseUtc } from "../format.js";
import { patchChildren } from "../patch.js";
import { presenceWord } from "../views/agent-presence.js";
import { confirmedExecutors, connectedSession, linkedExecutors } from "./accounts.js";

const HOUR = 3600000;
const clock = new Intl.DateTimeFormat("ru-RU",{hour:"2-digit",minute:"2-digit"});
const precise = new Intl.DateTimeFormat("ru-RU",{hour:"2-digit",minute:"2-digit",second:"2-digit"});
const legend = [["activity","Событие"],["done","Готово"],["blocked","Проблема"],["pulse","Пульс"]];

function dots(record, end) {
  const events = (record.activity || []).map(e=>({...e,stamp:+parseUtc(e.at),
    tone:e.kind==="done" ? "done" : ["blocked","error"].includes(e.kind) ? "blocked" : "activity"}));
  if (record.last_seen_at) events.push({stamp:+parseUtc(record.last_seen_at),tone:"pulse",label:"Последний пульс"});
  return events.filter(e=>e.stamp >= end-HOUR && e.stamp <= end).sort((a,b)=>b.stamp-a.stamp);
}

function detail(ctx, event) {
  const caption = [event.label,event.title].filter(Boolean).join(" · ");
  const linked = event.room && event.task_id;
  return h("li",{},
    h("time",{dateTime:new Date(event.stamp).toISOString()},precise.format(event.stamp)),
    h("i",{"data-tone":event.tone}),
    linked ? h("button",{type:"button",onclick:()=>ctx.task(event.room,event.task_id)}, caption) : h("span",{},caption));
}

function track(ctx, {record,marks,tasks,key,broker}, end, expanded, toggle) {
  const activity = marks.filter(e=>e.tone!=="pulse");
  const latest = activity[0];
  const name = record.label || record.principal || "Исполнитель";
  const work = tasks.map(task=>task.title || task.task_id).join(" · ");
  const description = latest ? latest.label : record.activity ? "Нет событий" : "Нет данных";
  const line = h("button",{class:"tl-track",type:"button","aria-expanded":String(expanded),
    "aria-label":"События · "+name+" · "+activity.length, onclick:toggle},
    h("span",{class:"tl-axis","data-key":JSON.stringify([end,marks.map(e=>e.stamp)])}, ...marks.map(e=>{
      const dot = h("i",{"data-tone":e.tone, title:[precise.format(e.stamp),e.label,e.title].filter(Boolean).join(" · ")});
      dot.style.left = (100*(e.stamp-end+HOUR)/HOUR)+"%";
      return dot;
    })),
    h("span",{class:"tl-last"},h("b",{},latest && clock.format(latest.stamp)),description),
    icon("down",13));
  return h("li",{"data-key":key,class:"tl-row"},
    h("button",{type:"button",class:"tl-person",title:[name,work].filter(Boolean).join(" · "),
      onclick:()=>broker ? ctx.open("team","agents-live",{agent:record.role,routeKey:"agents-live"}) : ctx.openExecutor(record)},
      h("strong",{},name),
      h("small",{},broker ? "Брокер" : work || (record.status==="quota" ? "Пауза по квоте" : presenceWord(record)))),
    line,
    expanded && h("div",{class:"tl-detail"},
      ...tasks.map(task=>h("button",{type:"button",class:"tl-task", onclick:()=>ctx.task(task.room,task.task_id)},
        "В работе · "+(task.title || task.task_id))),
      h("ol",{class:"bare"},...marks.map(e=>detail(ctx,e))),
      (!latest || activity.length >= 40) && h("small",{},latest ? "Последние 40 событий за час" : description+" за час")));
}

export function timeline(ctx) {
  const root = h("section",{class:"desk-timeline-panel","aria-label":"Активность агентов"});
  const rows = h("ul",{class:"tl-rows bare"});
  const scale = h("div",{class:"tl-scale","aria-hidden":"true"});
  const axis = h("div",{class:"tl-axis"});
  scale.append(h("span",{},"Агент"),axis,h("span",{},"Последнее событие"));
  root.append(h("header",{},h("h2",{},"Активность агентов"),h("small",{},"За час"),
    h("div",{class:"tl-key"},...legend.map(([tone,label])=>h("span",{},h("i",{"data-tone":tone}),label)))),
    scale,rows);
  let selected = null;
  function draw(data) {
    const end = +parseUtc(data?.generated_at);
    const linked = linkedExecutors(confirmedExecutors(data?.executors || []));
    const tracks = new Map();
    for (const record of (data?.registrations || []).filter(connectedSession)) {
      const key = "live:"+record.reference;
      const tasks = linked.get(record.reference)?.tasks || [];
      tracks.set(key,{key,record,marks:dots(record,end),tasks});
    }
    for (const record of data?.role_activity || []) {
      const marks = dots({activity:record.activity},end).map(e=>({...e,room:null,task_id:null}));
      if (!record.role || !marks.length) continue;
      const key = "broker:"+record.role;
      tracks.set(key,{key,record,marks,broker:true,tasks:[]});
    }
    if (!tracks.has(selected)) selected = null;
    const available = Number.isFinite(end);
    scale.hidden = !available || !tracks.size;
    if (available) patchChildren(axis, Array.from({length:7},(_,i)=>
      h("span",{},clock.format(end-HOUR+i*HOUR/6))));
    const nodes = available ? [...tracks.values()].map(row=>{
      const {key} = row;
      return track(ctx,row,end,selected===key,()=>{
        selected = selected===key ? null : key;
        draw(data);
        const node = [...rows.children].find(row=>row.dataset.key===key);
        if (selected && node) rows.scrollTop += node.getBoundingClientRect().top - rows.getBoundingClientRect().top;
      });
    }) : [];
    patchChildren(rows, nodes.length ? nodes : [h("li",{class:"tl-empty",role:"status"},
      data===undefined ? "Загрузка…" : available ? "Нет подключений и событий за час" : "Сводка недоступна")],true);
  }
  root.update = draw;
  draw();
  return root;
}

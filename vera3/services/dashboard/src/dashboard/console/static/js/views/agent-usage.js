/** Только агрегаты. Выбор срезов и показателей не вызывает новых запросов. */
import { api, box, button, h, number } from "../kit.js";

const dimensions = { agent: "Агенты", task: "Карточки", operation: "Операции" };
const measures = { tokens: "Токены", work_ms: "Работа", latency_ms: "Время запросов", usd: "Расход", calls: "Вызовы", repeats: "Повторы" };
const operations = { "office-work": "Работа в Офисе", "office-run": "Запуск исполнителя", "server-dispatcher": "Разбор D1",
  "vera-studio": "Запуск Studio", "inbox-dispatch": "Разбор входящих", triage: "Сортировка", embed: "Индексация",
  search: "Поиск", agent_loop: "Цикл агента", media_vision: "Распознавание", voice_session: "Голосовая сессия",
  rel_verify: "Проверка связей", rel_extract: "Извлечение связей", identity: "Сопоставление", unknown: "Без операции" };
const routine = new Set(["triage", "embed", "inbox-dispatch", "server-dispatcher"]);
const label = (field, key) => field === "operation" && Object.hasOwn(operations,key) ? operations[key] : key || "Без карточки";
const money = value => value > 0 && value < 0.000001 ? "<0,000001 $" :
  value.toLocaleString("ru", {minimumFractionDigits:2, maximumFractionDigits:6}) + " $";
function duration(ms) {
  if (ms < 1000) return number(ms) + " мс";
  if (ms < 60000) return number(Math.round(ms / 100) / 10) + " с";
  const min = Math.floor(ms / 60000);
  return min < 60 ? min + " мин " + Math.floor(ms%60000/1000) + " с" : number(Math.floor(min / 60)) + " ч " + min % 60 + " мин";
}
const counters = ["calls","measured","timed","priced","cached","repeats","repeat_tokens","repeat_usd",
  "repeat_priced","input","output","cache","usd","work_ms","latency_ms","failed"];
function sum(rows) {
  const total = Object.fromEntries(counters.map(k => [k,0]));
  for (const row of rows) for (const k of counters) total[k] += row[k];
  total.tokens = total.input + total.output;
  return total;
}
function format(total, metric) {
  if (!total) return "—";
  if (metric === "work_ms") return total.work_ms ? duration(total.work_ms) : "—";
  if (!total.calls) return "—";
  if (metric === "calls" || metric === "repeats") return number(total[metric]);
  const count = total[{tokens:"measured",usd:"priced",latency_ms:"timed"}[metric]];
  if (!count && !total[metric]) return "—";
  const value = metric === "tokens" ? number(total.tokens) : metric === "usd" ? money(total.usd) : duration(total.latency_ms);
  return value + (count < total.calls ? "*" : "");
}
function groups(rows, field, metric) {
  const by = new Map();
  for (const row of rows) {
    if (!by.has(row[field])) by.set(row[field], []);
    by.get(row[field]).push(row);
  }
  return [...by].map(([key,items]) => ({ key, ...sum(items) })).sort((a,b) => b[metric]-a[metric] || b.tokens-a.tokens);
}
function select(title, entries, current, change) {
  const node = h("select", { "aria-label":title, onchange:e => change(e.target.value) },
    ...entries.map(([value, name]) => h("option", {value}, name)));
  node.value = current;
  return node;
}
function timeline(rows, days, metric) {
  const by = new Map(groups(rows,"day",metric).map(r => [r.key,r]));
  const max = Math.max(0,...[...by.values()].map(r => r[metric]));
  const note = h("strong");
  const bars = box("au-bars");
  function show(day, bar) {
    for (const child of bars.children) child.classList.toggle("au-active",child === bar);
    note.textContent = day.split("-").reverse().join(".") + " · " + format(by.get(day),metric);
  }
  days.forEach((day,i) => {
    const row = by.get(day);
    const height = max && row?.[metric] ? Math.max(2,100 * row[metric] / max) : 0;
    const text = day + " · " + format(row,metric);
    const bar = h("button",{type:"button", title:text, "aria-label":text, onclick:() => show(day,bar),
      onfocus:() => show(day,bar), onmouseenter:() => show(day,bar)},
      box("au-track",h("i",{style:"height:"+height+"%"})),
      h("small",{}, days.length <= 7 || i % 5 === 0 || i === days.length-1 ? day.slice(-2) : ""));
    bars.append(bar);
    if (i === days.length-1) show(day, bar);
  });
  return box("au-chart", box("au-line",h("h3",{},measures[metric]+" по дням"),note),bars);
}
function reviews(rows) {
  const blocks = [];
  for (const field of ["task","operation"]) {
    const ranked = groups(rows.filter(r => r[field] && r.calls),field,"usd").filter(r => r.usd > 0).slice(0,5);
    blocks.push(box("au-review", h("h4",{},dimensions[field]+" с наибольшим расходом"),
      ...(ranked.length ? ranked.map(r => box("au-line",label(field,r.key),h("b",{},format(r,"usd")))) :
        [h("small",{},"Нет подтверждённых положительных сумм")])));
  }
  const repeats = rows.filter(r => r.repeats);
  const repeat = sum(repeats);
  blocks.push(box("au-review",h("h4",{},"Повторные обращения · "+number(repeat.repeats)),
    h("small",{},"Та же операция для одного события. Возможны штатные повторы."),
    ...groups(repeats,"operation","repeat_tokens").slice(0,5).map(r => box("au-line",label("operation",r.key),
      h("b",{},number(r.repeats)+" · "+number(r.repeat_tokens)+" ток."))),
    repeat.repeat_priced > 0 && h("small",{},"По известным ценам "+money(repeat.repeat_usd))));
  const costly = [];
  for (const op of routine) {
    const samples = groups(rows.filter(r => r.operation===op && r.model && r.priced===r.calls &&
      r.measured===r.calls && r.calls), "model","usd").filter(r => r.calls>=3 && r.tokens && r.usd>0);
    if (samples.length<2) continue;
    const low = Math.min(...samples.map(r=>r.usd/r.tokens));
    for (const r of samples) if (r.usd/r.tokens >= 2*low) {
      costly.push(box("au-line",label("operation",op)+" · "+r.key,h("b",{},money(r.usd*1000/r.tokens)+" / тыс.")));
    }
  }
  blocks.push(box("au-review",h("h4",{},"Дорогие модели на рутине"),
    h("small",{},"Индексация, сортировка и разбор. Расход на 1000 токенов вдвое выше минимума той же операции. От 3 вызовов на модель."),
    ...(costly.length ? costly : [h("p",{},"Нет сопоставимых превышений")])));
  return box("au-reviews",...blocks);
}

export function agentUsage(root) {
  let data, days="7", metric="tokens", field="agent", selected={}, limit=12, version=0, updated=0, pending=false;
  const status=h("small",{role:"status"});
  const content=box("au-content");
  const period=select("Период",[["1","Сегодня"],["7","7 дней"],["30","30 дней"]],days,value=>{
    days=value; selected={}; content.replaceChildren(); void load();
  });
  root.replaceChildren(box("au-screen",box("au-line",h("h2",{},"Расходы агентов"),
    box("au-controls",period,button("Обновить",()=>load(),"au-refresh","refresh"))),status,content));
  function render() {
    const rows=data.rows.filter(r=>Object.entries(selected).every(([k,v])=>r[k]===v));
    const total=sum(rows);
    const filters=box("au-filters",...Object.entries(dimensions).map(([k,title])=>{
      const options=groups(data.rows,k,"calls").map(r=>[r.key,label(k,r.key)]);
      return select(title,[["*",title+" · все"],...options],selected[k]??"*",v=>{
        if(v==="*") delete selected[k]; else selected[k]=v;
        limit=12;render();
      });
    }),button("Сбросить",()=>{selected={};render();},"au-link"));
    const metrics=box("au-tiles",...Object.entries(measures).map(([k,title])=>h("button",{
      type:"button","aria-pressed":k===metric,onclick:()=>{metric=k;render();}},
      h("small",{},title),h("strong",{},format(total,k)))));
    const group=groups(rows,field,metric);
    const tabs=box("au-controls",...Object.entries(dimensions).map(([k,title])=>
      h("button",{type:"button","aria-pressed":field===k,onclick:()=>{field=k;limit=12;render();}},title)));
    const ranked=box("au-ranks",...group.slice(0,limit).map(r=>{
      const width=group[0][metric] ? 100*r[metric]/group[0][metric] : 0;
      return h("button",{type:"button",onclick:()=>{selected[field]=r.key;render();}},
        box("au-line",h("b",{},label(field,r.key)),h("strong",{},format(r,metric))),
        box("au-scale",h("i",{style:"width:"+width+"%"})),
        h("small",{},[format(r,"tokens")+" ток.",format(r,"work_ms")+" работы",format(r,"latency_ms")+" запросов",
          format(r,"usd"),number(r.calls)+" выз."].join(" · ")));
    }));
    content.replaceChildren(filters,metrics,
      !rows.length ? h("p",{},"Нет данных для выбранных условий") : box("au-stack",
        h("small",{}, "Вход "+number(total.input)+" · выход "+number(total.output)+" · из кеша "+
          (total.cached?number(total.cache):"—")+" · цена известна у "+number(total.priced)+" из "+number(total.calls)),
        timeline(rows,data.days,metric),tabs,ranked,
        limit < group.length && button("Показать ещё",()=>{limit+=20;render();},"au-link"),
        h("h3",{},"Где проверить расходы"),reviews(rows)),
      h("small",{},"* Частичные данные. Прочерк означает отсутствие измерения. Кеш входит во входные токены. "+
        "Работа учитывает интервалы Офиса без пауз и ожиданий. Время запросов показано отдельно. "+
        "Без точной связи с карточкой вызов остаётся в общей статистике. Для сеансов без квитанций токены неизвестны."));
  }
  async function load() {
    const current=++version;
    pending=true;
    status.textContent="Собираем данные…";
    try {
      const fresh=await api("agent-usage?days="+days+"&offset_minutes="+(-new Date().getTimezoneOffset()));
      if (current!==version) return;
      data=fresh;
      render();
      updated=Date.now();
      status.textContent="По местному времени · обновлено "+new Date(data.as_of).toLocaleString("ru");
    } catch (e) {
      if (current===version) status.textContent="Не удалось обновить данные. Повторите запрос.";
    } finally { if(current===version) pending=false; }
  }
  void load();
  return {refresh:()=>{if (!pending && Date.now()-updated>60000 && !content.querySelector(":focus")) return load();}};
}

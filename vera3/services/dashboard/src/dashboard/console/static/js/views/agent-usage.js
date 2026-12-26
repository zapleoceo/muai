/** Только агрегаты. Выбор срезов и показателей не вызывает новых запросов. */
import { api, box, button, h, number, tool } from "../kit.js";
import { staleText } from "../stale.js";
import { agentName } from "../ui.js";
import { atLeast } from "./accounting-parts.js";

const dimensions = { agent: "Агенты", task: "Карточки", operation: "Операции" };
const tiles = { usd:"Списано", paid:"Платные токены", free:"Бесплатные токены",
  subscription:"По подписке", unknown:"Тариф неизвестен", calls:"Запросы" };
const measures = { ...tiles, subscription:"Токены по подписке", unknown:"Токены без тарифа",
  cache:"Токены из кэша", tokens:"Все токены", work_ms:"Подтверждённая работа", held_ms:"Владение карточками", latency_ms:"Время запросов", repeats:"Повторы" };
const tariffs = ["paid","free","subscription","unknown"];
const operations = {
  "office.draft":"Подготовка текста", "office.translate":"Перевод", "office.tool-choice":"Выбор инструмента", "office-work": "Владение карточками", "office-run": "Запуск исполнителя", "office-session": "Сессия в приложении", "server-dispatcher": "Разбор D1",
  "vera-studio": "Запуск Studio", "inbox-dispatch": "Разбор входящих", triage: "Разбор событий Веры",
  embed: "Индексация для поиска по смыслу · Embedding", embedding: "Индексация для поиска по смыслу · Embedding",
  search: "Поиск", agent_loop: "Цикл агента", media_vision: "Распознавание", voice_session: "Голосовая сессия",
  rel_verify: "Проверка связей", rel_extract: "Извлечение связей", identity: "Сопоставление", unknown: "Без операции" };
const legacyAgents = { "Сортировка":"Разбор событий Веры", "Индексация":"Поисковый индекс Веры",
  Embedding:"Поисковый индекс Веры · Embedding", embedding:"Поисковый индекс Веры · Embedding",
  triage:"Разбор событий Веры", "triage-batch":"Групповой разбор событий Веры", pm:"Менеджер проекта",
  otk:"ОТК", finance:"Финансист", dispatcher:"Диспетчер", "legacy-dispatcher":"Резервный диспетчер" };
function label(field,key) {
  if (field === "operation" && Object.hasOwn(operations,key)) return operations[key];
  if (field === "agent" && Object.hasOwn(legacyAgents,key)) return legacyAgents[key];
  if (field === "agent") return agentName(key);
  return key || "Без карточки";
}
const money = value => value > 0 && value < 0.000001 ? "<0,000001 $" :
  value.toLocaleString("ru", {minimumFractionDigits:2, maximumFractionDigits:6}) + " $";
function duration(ms) {
  if (ms < 1000) return number(ms) + " мс";
  if (ms < 60000) return number(Math.round(ms / 100) / 10) + " с";
  const min = Math.floor(ms / 60000);
  return min < 60 ? min + " мин " + Math.floor(ms%60000/1000) + " с" : number(Math.floor(min / 60)) + " ч " + min % 60 + " мин";
}
const counters = ["cache_hits","cache_input","cache_matched","calls","measured","timed","priced","cached","repeats","repeat_tokens","repeat_usd",
  "repeat_priced","repeat_short","short","input","output","cache","usd","work_ms","held_ms","unknown_ms","latency_ms","failed"];
// Older responses can include estimates. Accept amounts only for confirmed paid calls.
function receipt(row) {
  const billing = tariffs.includes(row.billing) ? row.billing : "unknown";
  if (billing === "paid" && row.priced > 0) return {...row,billing,
    repeat_usd:row.repeat_priced ? row.repeat_usd : 0};
  return {...row,billing, priced:0, usd:0, repeat_priced:0, repeat_usd:0};
}
function sum(rows) {
  const total = Object.fromEntries(counters.map(k => [k,0]));
  for (const t of tariffs) total[t] = total[t+"Calls"] = total[t+"Measured"] = total[t+"Short"] = 0;
  for (const row of rows) {
    for (const k of counters) total[k] += row[k] ?? 0;
    total[row.billing] += row.input + row.output;
    total[row.billing+"Calls"] += row.calls;
    total[row.billing+"Measured"] += row.measured;
    total[row.billing+"Short"] += row.short ?? 0;
  }
  total.tokens = total.input + total.output;
  return total;
}
function format(total, metric) {
  if (!total) return "—";
  if (metric === "held_ms") return total.held_ms ? duration(total.held_ms) + (total.unknown_ms ? "*" : "") : "—";
  // Without recorded runs the work is unknown, and a part of the holding without them makes it a lower bound.
  if (metric === "work_ms") return total.work_ms ? duration(total.work_ms) + (total.work_ms < total.held_ms + total.unknown_ms ? "*" : "") : "—";
  if (!total.calls) return "—";
  if (metric === "usd") {
    if (!total.priced) return "—";
    return money(total.usd) + (total.priced < total.paidCalls || total.unknownCalls ? "*" : "");
  }
  if (tariffs.includes(metric)) {
    const calls = total[metric+"Calls"], measured = total[metric+"Measured"];
    if (calls && !measured && !total[metric]) return "—";
    return atLeast(total[metric], measured < calls || total[metric+"Short"]);
  }
  if (metric === "calls" || metric === "repeats") return number(total[metric]);
  if (metric === "cache") return total.cached ? atLeast(total.cache, total.cached < total.calls) : "—";
  const count = total[{tokens:"measured",latency_ms:"timed"}[metric]];
  if (!count && !total[metric]) return "—";
  if (metric === "tokens") return atLeast(total.tokens, count < total.calls || total.short);
  return duration(total.latency_ms) + (count < total.calls ? "*" : "");
}
function cacheSummary(total) {
  if (!total.cached) return "Нет данных о чтении из кэша";
  const share = total.cache_input ? " · доля от измеренного входа " +
    (total.cache_matched / total.cache_input).toLocaleString("ru",{style:"percent",maximumFractionDigits:1}) : "";
  return "Кэш измерен для " + number(total.cached) + " из " + number(total.calls) +
    " запросов · с чтением " + number(total.cache_hits) + share;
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
      h("b",{},number(r.repeats)+" · "+atLeast(r.repeat_tokens, r.repeat_short)+" ток."))),
    repeat.repeat_priced > 0 && h("small",{},"Списано по квитанциям "+money(repeat.repeat_usd))));
  const models = groups(rows.filter(r=>r.model && r.priced),"model","usd").filter(r=>r.usd>0).slice(0,5);
  blocks.push(box("au-review",h("h4",{},"Списания по моделям"),
    ...(models.length ? models.map(r=>box("au-line",r.key,h("b",{},money(r.usd)))) :
      [h("small",{},"Нет подтверждённых списаний с указанием модели")])));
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
    box("au-controls",period,tool("Обновить","refresh",()=>load()))),status,content));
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
    const metrics=box("au-tiles",...Object.entries(tiles).map(([k,title])=>h("button",{
      type:"button","aria-pressed":k===metric,onclick:()=>{metric=k;render();}},
      h("small",{},title),h("strong",{},format(total,k)),
      tariffs.includes(k) && h("small",{},"токенов · "+number(total[k+"Calls"])+" запр."),
      k==="usd" && h("small",{},total.priced ? "по квитанциям" : "нет суммы"),
      k==="calls" && h("small",{},"повторов · "+number(total.repeats)))));
    const group=groups(rows,field,metric);
    const tabs=box("au-controls",...Object.entries(dimensions).map(([k,title])=>
      h("button",{type:"button","aria-pressed":field===k,onclick:()=>{field=k;limit=12;render();}},title)));
    const ranked=box("au-ranks",...group.slice(0,limit).map(r=>{
      const width=group[0][metric] ? 100*r[metric]/group[0][metric] : 0;
      return h("button",{type:"button",onclick:()=>{selected[field]=r.key;render();}},
        box("au-line",h("b",{},label(field,r.key)),h("strong",{},format(r,metric))),
        box("au-scale",h("i",{style:"width:"+width+"%"})),
        h("small",{},[format(r,"tokens")+" ток.",format(r,"work_ms")+" работы",format(r,"held_ms")+" владения",format(r,"latency_ms")+" запросов",
          format(r,"usd"),number(r.calls)+" выз."].join(" · ")));
    }));
    const coverage = [];
    if (total.unknown_ms) coverage.push("Неизвестно, чем были заняты карточки: исполнитель молчал · "+duration(total.unknown_ms));
    if (total.paidCalls > total.priced) coverage.push("Платных запросов без суммы · "+number(total.paidCalls-total.priced));
    if (total.unknownCalls) coverage.push("Без подтверждения тарифа · "+number(total.unknownCalls));
    if (total.measured < total.calls) coverage.push("Без полного счёта токенов · "+number(total.calls-total.measured));
    content.replaceChildren(filters,metrics,
      !rows.length ? h("p",{},"Нет данных для выбранных условий") : box("au-stack",
        h("small",{class:"au-coverage"},coverage.length ? coverage.join(". ")+". Суммы не оцениваем." :
          "Показаны только подтверждённые списания. Абонентская плата не учитывается."),
        h("small",{}, "Вход "+atLeast(total.input, total.measured < total.calls || total.short)+
          " · выход "+atLeast(total.output, total.measured < total.calls)+" · из кэша "+
          format(total,"cache")),
        total.calls > 0 && h("small",{},cacheSummary(total)),
        box("au-line", h("h3",{},"Динамика и разбивка"),select("Показатель",Object.entries(measures),
          metric,value=>{metric=value;render();})),
        timeline(rows,data.days,metric),tabs,ranked,
        h("small",{},"Разбор событий Веры определяет тип и важность входящих сообщений. "+
          "Индексация создаёт векторы для поиска по смыслу."),
        limit < group.length && button("Показать ещё",()=>{limit+=20;render();},"au-link"),
        h("h3",{},"Где проверить расходы"),reviews(rows)),
      h("small",{},"* Частичные данные. Прочерк означает отсутствие измерения. Кэш входит во входные токены. Доля учитывает только запросы с полными счётчиками вне сборных запусков Офиса. "+
        "Подтверждённая работа: от отмеченного начала до отмеченного конца прогона. Владение: начатая карточка у исполнителя без пауз и ожиданий, это не доказанная работа. Время запросов показано отдельно. "+
        "Без точной связи с карточкой вызов остаётся в общей статистике. Для сеансов без квитанций токены неизвестны."));
  }
  async function load() {
    const current=++version;
    pending=true;
    status.textContent="Собираем данные…";
    try {
      const fresh=await api("agent-usage?days="+days+"&offset_minutes="+(-new Date().getTimezoneOffset()));
      if (current!==version) return;
      data={...fresh, rows:fresh.rows.map(receipt)};
      render();
      updated=Date.now();
      status.textContent="По местному времени · обновлено "+new Date(data.as_of).toLocaleString("ru");
    } catch (e) {
      if (current===version) status.textContent=(updated ? staleText(updated)+" " : "")+"Не удалось обновить данные. Повторите запрос.";
    } finally { if(current===version) pending=false; }
  }
  void load();
  return {refresh:()=>{if (!pending && Date.now()-updated>60000 && !content.querySelector(":focus")) return load();}};
}

/** Project usage. AIbroker reports calendar days in UTC and excludes the end date. */
import {h, sub, box, span, button, number, usd, input, label, tabs, modal, form} from "./ui.js";

const DAY = 86400000;
const iso = t => new Date(t).toISOString().slice(0, 10);
const short = day => new Date(day).toLocaleString("ru", {day:"numeric", month:"short", timeZone:"UTC"});
const percent = n => n == null ? "—" : number(Math.round(n * 1000) / 10) + "%";
const periods = [["month","Месяц"], ["7","7 дней"], ["30","30 дней"], ["custom","Даты"]];
const groups = [["capability","Операции"], ["workflow","Сценарии"], ["day","Дни"]];
const metrics = [["cost_usd","Расходы",usd], ["calls","Попытки",number],
  ["tokens_in","Вход",number], ["tokens_out","Выход",number]];
let range = "month", custom, metric = "cost_usd", group = "capability";

function usagePath() {
  if (range === "month") return "studio/usage";
  const today = Date.parse(iso(Date.now()));
  const [start, end] = range === "custom" ? custom : [iso(today - (Number(range)-1)*DAY), iso(today+DAY)];
  return "studio/usage?start=" + start + "&end=" + end;
}

function dates(data, refresh) {
  const start = input("", {type:"date", required:true, value:data.from});
  const end = input("", {type:"date", required:true, value:iso(Date.parse(data.to)-DAY)});
  modal("Период расходов", form("Применить", async close => {
    if (!(end.valueAsNumber >= start.valueAsNumber && end.valueAsNumber-start.valueAsNumber < 366*DAY))
      throw Error("Выберите от 1 до 366 дней.");
    custom = [start.value, iso(end.valueAsNumber + DAY)];
    range = "custom";
    if (close()) refresh();
  }, box("cols",label("С", start), label("По", end)), sub("Обе даты включены. Дни считаются по UTC.")));
}

function daysFor(data) {
  const rows = data.by_day, map = new Map(rows.map(r => [r.day, r]));
  const from = Date.parse(data.from), to = Date.parse(data.to);
  if (!(from < to && to-from <= DAY*366) || map.size !== rows.length ||
    rows.some(r => !(Date.parse(r.day) >= from && Date.parse(r.day) < to && Number.isFinite(r.calls))) ||
    rows.reduce((sum,r) => sum+r.calls, 0) !== data.total.calls) return [];
  const days = [];
  for (let t=from; t<to; t+=DAY) {
    const day = iso(t);
    days.push(map.get(day) ?? {day, calls:0, cost_usd:0, tokens_in:0, tokens_out:0, cache_read_tokens:0});
  }
  return days;
}

function limit(name, amount, cap) {
  const ratio = cap > 0 && amount != null ? amount / cap : null;
  return box("br-limit", box("row between", h("b",{},name), sub(cap == null ? "Без лимита" :
    cap === 0 ? "Только бесплатно" : percent(ratio))),
    h("progress",{max:1,value:ratio ?? 0, class:ratio >= 1 ? "br-over" : ""}),
    sub(usd(amount) + (cap > 0 ? " из " + usd(cap) : "")));
}

function details(title, r, openModels) {
  const row = (label, val) => box("row between", sub(label), h("b",{},val));
  modal(title, box("stack", row("Расходы", usd(r.cost_usd)), row("Попытки у провайдеров", number(r.calls)),
    row("Входящие токены", number(r.tokens_in)), row("Исходящие токены", number(r.tokens_out)),
    row("Из кэша", number(r.cache_read_tokens)), row("Доля кэша на входе", percent(r.cache_hit_ratio)),
    r.capability && box("tile stack",sub("Одна операция может использоваться в разных сценариях Веры. Каталог показывает поддержку операции. Фактический маршрут виден в цепочке попыток."),
      button("Модели для "+r.capability,()=>openModels(r.capability),"plain","zones"))));
}

function exportDays(days) {
  // Only ISO days and numeric cells. Never export labels, prompts or response bodies.
  const fields = ["calls","cost_usd","tokens_in","tokens_out","cache_read_tokens","cache_hit_ratio"];
  const csv = [["day_utc", "provider_attempts", ...fields.slice(1)], ...days.map(r => [iso(r.day),
    ...fields.map(k => Number.isFinite(r[k]) ? r[k] : "")])].map(r => r.join(",")).join("\r\n");
  const url = URL.createObjectURL(new Blob([csv],{type:"text/csv;charset=utf-8"}));
  h("a",{download:"vera-"+days[0].day+"-"+days.at(-1).day+".csv",href:url}).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function usageView(ctx, chart, openModels) {
  const data = await ctx.load(usagePath());
  const {total:t, limits:l} = data, days = daysFor(data);
  const root = box("pad br", box("row between wrap", h("h1",{},"Расходы Веры"),
    tabs(periods,range,key => {
      const refresh = () => ctx.refresh("broker");
      if (key === "custom") dates(data,refresh);
      else { range = key; refresh(); }
    })));
  const stats = box("br-stats"), plot = box("br-plot"), breakdown = box("stack");
  function draw() {
    const [,title,fmt] = metrics.find(([k]) => k === metric);
    stats.replaceChildren(...metrics.map(([k,name,format]) => h("button",{type:"button",
      "aria-pressed":String(k === metric), onclick:() => {metric=k; draw();}},
      sub(name), h("strong",{},format(t[k])))));
    const points = days.map(r => r[metric]);
    const available = days.length && points.every(Number.isFinite);
    const dates = short(data.from) + " – " + short(Date.parse(data.to)-DAY) + " · UTC";
    plot.replaceChildren(box("row between wrap",h("h3",{},title+" по дням"),sub(dates)));
    if (available && t.calls > 0 && days.length > 1) {
      const peak = Math.max(...points), best = days[points.indexOf(peak)];
      plot.append(chart(points,"var(--br-color)"),
        box("row between",sub("Пик · "+ short(best.day)), h("b",{},fmt(peak))));
    } else plot.append(sub(!available ? "Нет полной разбивки по дням" :
      t.calls ? fmt(points[0]) : "За период попыток не было"));
    const rows = group === "day" ? [...days].reverse() :
      [...(data["by_"+group] || [])].sort((a,b) => b[metric]-a[metric] || b.calls-a.calls);
    const list = box("");
    for (const row of rows) {
      const name = group === "day" ? row.day : row[group] || "Без сценария";
      const detail = metric === "calls" ? usd(row.cost_usd) : "Попытки · "+number(row.calls);
      list.append(h("button",{class:"record",type:"button",onclick:() => details(name,row,openModels)},
        box("copy", h("b",{title:name},name),sub(detail)),
        box("br-amount", h("b",{},fmt(row[metric])),
          h("progress",{max:t[metric] || 1,value:row[metric] ?? 0,"aria-label":title}))));
    }
    if (!rows.length) list.append(sub(group === "capability" ? "Нет разбивки по операциям" :
      group === "day" ? "Нет данных по дням" : "Нет данных по сценариям"));
    breakdown.replaceChildren(tabs(groups,group,k => {group=k; draw();}),list);
  }
  draw();
  root.append(sub("Только проект Веры. Попытки у провайдеров включают повторы. Запуски по подписке учитываются отдельно."),
    stats, box("dual", box("stack",box("tile stack",plot,
    box("row between wrap",sub("Из кэша · "+number(t.cache_read_tokens)+" токенов"),span(percent(t.cache_hit_ratio),"tag"))),
    box("tile stack",h("h3",{},"Текущие лимиты"),limit("Сегодня",l.today_usd,l.daily_cap_usd),
      limit("Этот месяц",l.month_usd,l.monthly_cap_usd)),
    box("row between wrap",button("Нагрузка Веры",()=>ctx.open("vera","processing"),"text","settings"),
      days.length > 0 && button("Дни в CSV",()=>exportDays(days),"text"))),
    box("tile",breakdown)));
  return root;
}

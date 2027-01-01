import { h } from "../dom.js";
import { day, money, moneyTickLabels, niceTicks, shortDay, svg } from "./finance-chart-kit.js";
import { btn } from "./finance-ui.js";

const W = 1000, H = 180, PAD = 12;
const periods = [7, 14, 30];
const value = (amount, unit) => amount == null ? "Неизвестно" : money.format(Number(amount))+" "+unit;

const trust = {low:"низкая",medium:"средняя",high:"высокая"};

function eventText(item) {
  const sum = item.amount == null ? "" : ` · ${item.direction === "in" ? "+" : "−"}${value(item.amount,item.currency)}`;
  const range = item.min != null && item.max != null && Number(item.min) !== Number(item.max)
    ? ` · диапазон ${money.format(Number(item.min))} — ${value(item.max,item.currency)}` : "";
  return (item.estimate ? "Оценка · " : "")+`${item.kind} · ${item.title}`+sum+range+
    (trust[item.confidence] ? ` · уверенность ${trust[item.confidence]}` : "");
}

function segments(points, isKnown) {
  const result = [];
  points.forEach((point, index) => {
    if (!isKnown(point)) return;
    if (index === 0 || !isKnown(points[index-1])) result.push([]);
    result.at(-1).push([index, point]);
  });
  return result;
}

const path = points => points.map(([x,y], i) => `${i ? "L" : "M"}${x.toFixed(2)} ${y.toFixed(2)}`).join(" ");

function plotted(data, index, move) {
  const {dates, radius} = data;
  const series = data.partial ? [[data.partial, " fin-centered-partial"], [data, ""]] : [[data, ""]];
  const amounts = series.flatMap(([s]) => [...s.actual, ...s.forecast.flatMap(p => [p.low, p.high, p.plan])])
    .filter(v => v != null).map(Number);
  let low = amounts.length ? Math.min(...amounts) : 0, high = amounts.length ? Math.max(...amounts) : 0;
  if (low === high) { const margin = Math.abs(low)*.1 || 1; low -= margin; high += margin; }
  const ticks = niceTicks(low, high);
  const y = v => PAD+(H-2*PAD)*(ticks.at(-1)-Number(v))/(ticks.at(-1)-ticks[0]);
  const x = i => i*W/(dates.length-1);
  const graph = svg("svg", {viewBox:`0 0 ${W} ${H}`, preserveAspectRatio:"none", "aria-hidden":"true"});
  for (const tick of ticks) graph.append(svg("line", {x1:0,x2:W,y1:y(tick),y2:y(tick),class:tick===0?"zero":"grid"}));
  graph.append(svg("line", {x1:x(radius),x2:x(radius),y1:0,y2:H,class:"fin-centered-today"}));
  for (const [{actual, forecast}, variant] of series) {
    const anchor = actual.at(-1);
    const predicted = [{center:anchor, low:anchor, high:anchor}, ...forecast];
    for (const s of segments(actual, point => point != null)) {
      if (s.length === 1) graph.append(svg("circle", {cx:x(s[0][0]),cy:y(s[0][1]),r:2.8,class:"fin-centered-point"+variant}));
      else graph.append(svg("path", {d:path(s.map(([i,v]) => [x(i),y(v)])),class:"fin-centered-actual"+variant}));
    }
    if (forecast.some(p => p.center != null)) for (const s of segments(predicted, point => point.center != null)) {
      const upper = s.map(([i,p]) => [x(radius+i),y(p.high)]);
      const lower = s.slice().reverse().map(([i,p]) => [x(radius+i),y(p.low)]);
      graph.append(svg("path", {d:path([...upper,...lower])+" Z",class:"fin-centered-band"+variant}));
      graph.append(svg("path", {d:path(s.map(([i,p]) => [x(radius+i),y(p.center)])),class:"fin-centered-future"+variant}));
    }
    const plans = [{plan:anchor}, ...forecast];
    if (forecast.some(p => p.plan != null)) for (const s of segments(plans, point => point.plan != null))
      graph.append(svg("path", {d:path(s.map(([i,p]) => [x(radius+i),y(p.plan)])),class:"fin-centered-plan"+variant}));
  }
  const cursor = svg("line", {x1:x(index),x2:x(index),y1:0,y2:H,class:"cursor"});
  graph.append(cursor);
  const plot = h("div", {class:"fin-lines-plot", "aria-hidden":"true"}, graph);
  const point = e => {
    if (e.type === "pointermove" && e.pointerType === "touch") return;
    const box = plot.getBoundingClientRect();
    if (box.width) move(Math.max(0, Math.min(dates.length-1, Math.round((e.clientX-box.left)/box.width*(dates.length-1)))));
  };
  plot.onpointermove = point;
  plot.onpointerdown = point;
  const scale = h("div", {class:"fin-lines-scale fin-money-scale", "aria-hidden":"true"});
  moneyTickLabels(ticks).forEach((label, i) => {
    const tick = h("small", {}, label);
    tick.style.top = y(ticks[i])/H*100+"%";
    scale.append(tick);
  });
  const axis = h("div", {class:"fin-centered-axis", "aria-hidden":"true"},
    h("span", {}, shortDay(dates[0])), h("strong", {}, "Сегодня"), h("span", {}, shortDay(dates.at(-1))));
  return {node:h("div", {class:"fin-centered-graph"}, scale, plot, axis), cursor:i => {
    cursor.setAttribute("x1", x(i));
    cursor.setAttribute("x2", x(i));
  }};
}

function choices(title, key, options, selected, empty = "все") {
  return h("details", {class:"fin-centered-choice"}, h("summary", {}, title+(selected.length ? ` · ${selected.length}` : " · "+empty)),
    h("fieldset", {"aria-label":title}, ...options.map(([id,text]) => h("label", {},
      h("input", {type:"checkbox",name:key,value:id,checked:selected.includes(id)}), text))));
}

/** One chart and one filter state for Balance and Calendar, not two background reads. */
export function centeredBalance(state, finance) {
  return state.centered ??= financeCentered(finance);
}

/** Balance timeline beside the existing calendar and journal. */
export function financeCentered(finance) {
  const root = h("section", {class:"fin-card fin-centered", "aria-label":"История и прогноз баланса"});
  const filters = h("div", {class:"fin-centered-filters"}), content = h("div", {});
  const status = h("p", {class:"fin-note", role:"status"});
  root.append(h("h2", {}, "Баланс до и после сегодня"), filters, status, content);
  let selected = {days:14,currency:"ALL",source:[],account:[]};
  let request = 0, previousDay = "", revisions = {}, exclusions = {};

  function controls(accounts) {
    const sources = [...new Set(accounts.map(a => a.source))].sort();
    const codes = [...new Set(accounts.map(a => a.currency))].sort();
    const option = (val,label) => h("option", {value:val,selected:selected.currency===val}, label);
    const form = h("form", {class:"fin-centered-form"},
      h("label", {}, "Период",h("select", {name:"days"}, ...periods.map(days =>
        h("option", {value:days,selected:selected.days===days}, `± ${days} дней`)))),
      h("label", {}, "Валюта",h("select", {name:"currency"},option("ALL","Все в USD"), ...codes.map(code => option(code,code)))),
      choices("Источники","source",sources.map(s=>[s,s]),selected.source),
      choices("Счета","account",accounts.map(a=>[a.id,`${a.name} · ${a.currency} · ${a.source}`]),accounts.filter(a=>!a.excluded).map(a=>a.id),"не выбраны"),
      btn("Применить", null, "", {type:"submit"}));
    form.onsubmit = async e => {
      e.preventDefault();
      const data = new FormData(form);
      const included = new Set(data.getAll("account"));
      const controls = form.querySelectorAll("input,select,button");
      controls.forEach(node => { node.disabled = true; });
      try {
        for (const code of [...new Set(accounts.map(a=>a.currency))]) {
          const group = accounts.filter(a=>a.currency===code);
          if (!group.some(a=>included.has(a.id)===a.excluded)) continue;
          const visible = new Set(group.map(a=>a.id));
          const excluded = [...new Set([...(exclusions[code] || []).filter(id=>!visible.has(id)),
            ...group.filter(a=>!included.has(a.id)).map(a=>a.id)])].sort();
          await finance("/balances/selection", {month:new Date().toISOString().slice(0,7),currency:code,
            rev:revisions[code] || 0,excluded});
        }
        selected = {days:Number(data.get("days")),currency:data.get("currency"),source:data.getAll("source"),account:[]};
        await load();
      } catch (error) {
        status.textContent = error.message || "Не удалось сохранить выбор счетов. Обновите график.";
      } finally {
        controls.forEach(node => { node.disabled = false; });
      }
    };
    filters.replaceChildren(form);
  }

  function draw(data) {
    const unit = selected.currency === "ALL" ? "USD" : selected.currency;
    let index = data.dates.indexOf(previousDay);
    if (index < 0) index = data.radius;
    const detail = h("p", {class:"fin-centered-detail", id:"fin-centered-detail", role:"status"});
    const events = h("ul", {class:"fin-centered-events", "aria-label":"Позиции прогноза на день"});
    const dateControl = h("input", {type:"range",min:0,max:data.dates.length-1,value:index,
      "aria-label":"День графика", "aria-describedby":"fin-centered-detail"});
    const chart = plotted(data,index,move);
    function move(i) {
      previousDay = data.dates[i];
      dateControl.value = i;
      chart.cursor(i);
      const forecastIndex = i-data.radius-1;
      const full = data.forecast[forecastIndex];
      const part = data.partial;
      const partial = full
        ? full.center == null && part?.forecast[forecastIndex].center != null
        : data.actual[i] == null && part?.actual[i] != null;
      const p = partial && full ? part.forecast[forecastIndex] : full;
      const amount = partial ? part.actual[i] : data.actual[i];
      const now = i === data.radius ? " · сегодня" : "";
      const text = p ? (p.center == null ? "Прогноз недоступен" :
        value(p.center,unit)+(Number(p.low)===Number(p.high) ? "" : ` · диапазон ${value(p.low,unit)} — ${value(p.high,unit)}`)) : value(amount,unit);
      const coverage = partial
        ? `Известная часть · ${part.count} из ${data.coverage.selected} счетов · `
        : "";
      const covered = p ? data.coverage.anchored : data.actual_coverage[i];
      detail.textContent = day(previousDay)+now+" · "+coverage+(p ? "Прогноз · " : "Факт · ")+text+
        (partial ? "" : ` · известен баланс ${covered} из ${data.coverage.selected} счетов`);
      events.replaceChildren(...(p?.items || []).map(item => h("li",{},eventText(item))),
        ...(p?.item_count > p?.items.length ? [h("li",{},`Ещё ${p.item_count-p.items.length}`)] : []));
      events.hidden = !p?.item_count;
      dateControl.setAttribute("aria-valuetext", detail.textContent);
    }
    dateControl.oninput = () => move(Number(dateControl.value));
    const c = data.coverage;
    const coverage = [
      `Баланс на сегодня известен для ${c.anchored} из ${c.selected} счетов`,
      `в расчёте ${c.planned} планов и ${c.estimated} оценок`,
      c.planned+c.estimated ? "" : "данных для прогноза мало, показан последний остаток без будущих трат",
      data.estimates_saved_on ? "дневные оценки сохранены "+shortDay(data.estimates_saved_on) : "",
      data.partial?.without_balance ? `учтены движения по счетам без известного остатка: ${data.partial.without_balance}` : "",
      c.unmodelled ? `пропущено неподтверждённых или без суммы и срока: ${c.unmodelled}` : "",
      c.unassigned ? `без однозначной привязки к счёту: ${c.unassigned}` : "",
      c.ambiguous ? `совпадающие названия, баланс не распределён: ${c.ambiguous}` : "",
      c.missing_rates.length ? "нет курса: "+c.missing_rates.join(", ") : "",
      c.approximate_rates?.length ? "не использовано неподтверждённое приближение курса: "+c.approximate_rates.join(", ") : "",
      c.stale_rates?.length ? "использован устаревший курс: "+c.stale_rates.map(q =>
        q.currency+(q.quoted_at ? " от "+shortDay(q.quoted_at.slice(0,10)) : "")).join(", ") : "",
    ].filter(Boolean).join(" · ");
    content.replaceChildren(chart.node,dateControl,detail,events,
      h("div", {class:"fin-centered-key"},h("span",{},"Факт"),
        [data, data.partial].some(s => s?.forecast.some(p => p.plan != null)) ? h("span",{class:"plan"},"Только планы") : null,
        h("span",{class:"forecast"},"Планы и оценки, с диапазоном"),
        data.partial ? h("span",{class:"partial"},`Известная часть · ${data.partial.count} из ${c.selected} счетов`) : null),
      h("p",{class:"fin-note"},coverage+"."),
      h("p",{class:"fin-note"},
        (selected.currency==="ALL" ? "Общий график пересчитан по последним сохранённым курсам. " : "")+
        "Прогноз учитывает известные планы и оценки. Ориентировочная сумма, заданная вами без диапазона, показана одной линией. Пробелы баланса и курсов оставлены на графике."));
    move(index);
  }

  async function load() {
    const seq = ++request;
    status.textContent = "Загружается баланс…";
    content.hidden = true;
    const params = new URLSearchParams({days:selected.days,currency:selected.currency});
    for (const key of ["source","account"]) for (const id of selected[key]) params.append(key,id);
    try {
      const data = await finance("/balance/centered?"+params);
      if (seq !== request) return;
      revisions = data.selection_revisions || {};
      exclusions = data.selection_excluded || {};
      controls(data.accounts);
      draw(data);
      root.accountRoster = data.accounts;
      root.onAccounts?.(data.accounts);
      status.textContent = "";
      content.hidden = false;
    } catch {
      if (seq !== request) return;
      status.replaceChildren("Не удалось загрузить график. ",btn("Повторить",load));
    }
  }
  root.reload = load;
  controls([]);
  void load();
  return root;
}

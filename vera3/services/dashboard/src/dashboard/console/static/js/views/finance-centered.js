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
    (trust[item.confidence] ? ` · уверенность ${trust[item.confidence]}` : "")+
    (item.due_start && item.due_end ? ` · окно срока ${shortDay(item.due_start)} — ${shortDay(item.due_end)}` : "")+
    (item.basis ? " · "+item.basis : "");
}

function segments(points, isKnown, sameScope = () => true) {
  const result = [];
  points.forEach((point, index) => {
    if (!isKnown(point)) return;
    if (index === 0 || !isKnown(points[index-1]) || !sameScope(points[index-1], point)) result.push([]);
    result.at(-1).push([index, point]);
  });
  return result;
}

const path = points => points.map(([x,y], i) => `${i ? "L" : "M"}${x.toFixed(2)} ${y.toFixed(2)}`).join(" ");

function plotted(data, index, move) {
  const {dates, radius} = data;
  const series = data.partial ? [[data.partial, " fin-centered-partial"], [data, ""]] : [[data, ""]];
  const shownForecast = variant => !data.forecast_scope ||
    data.forecast_scope === (variant ? "partial" : "full");
  const historical = data.actual.some(v => v == null) ? data.history_as_of || [] : [];
  const amounts = [...historical.map(p => p.amount), ...series.flatMap(([s,v]) => [...s.actual, ...(shownForecast(v) ?
    [s.anchor, ...s.forecast.flatMap(p => [p.low, p.high, p.plan])] : [])])]
    .filter(v => v != null).map(Number);
  let low = amounts.length ? Math.min(...amounts) : 0, high = amounts.length ? Math.max(...amounts) : 0;
  if (low === high) { const margin = Math.abs(low)*.1 || 1; low -= margin; high += margin; }
  const ticks = niceTicks(low, high);
  const y = v => PAD+(H-2*PAD)*(ticks.at(-1)-Number(v))/(ticks.at(-1)-ticks[0]);
  const x = i => i*W/(dates.length-1);
  const graph = svg("svg", {viewBox:`0 0 ${W} ${H}`, preserveAspectRatio:"none", "aria-hidden":"true"});
  for (const tick of ticks) graph.append(svg("line", {x1:0,x2:W,y1:y(tick),y2:y(tick),class:tick===0?"zero":"grid"}));
  graph.append(svg("line", {x1:x(radius),x2:x(radius),y1:0,y2:H,class:"fin-centered-today"}));
  // Separate historic as-of estimate, not a connecting line across a change of coverage.
  for (const s of segments(historical, p => p.amount != null, (a,b) => a.count === b.count)) {
    if (s.length === 1) graph.append(svg("circle", {cx:x(s[0][0]),cy:y(s[0][1].amount),r:2.8,class:"fin-centered-history-point"}));
    else graph.append(svg("path", {d:path(s.map(([i,p]) => [x(i),y(p.amount)])),class:"fin-centered-history"}));
  }
  for (const [{actual, forecast, anchor:projectedAnchor}, variant] of series) {
    const anchor = projectedAnchor ?? actual.at(-1);
    const predicted = [{center:anchor, low:anchor, high:anchor}, ...forecast];
    for (const s of segments(actual, point => point != null)) {
      if (s.length === 1) graph.append(svg("circle", {cx:x(s[0][0]),cy:y(s[0][1]),r:2.8,class:"fin-centered-point"+variant}));
      else graph.append(svg("path", {d:path(s.map(([i,v]) => [x(i),y(v)])),class:"fin-centered-actual"+variant}));
    }
    if (shownForecast(variant) && forecast.some(p => p.center != null)) for (const s of segments(predicted, point => point.center != null)) {
      const upper = s.map(([i,p]) => [x(radius+i),y(p.high)]);
      const lower = s.slice().reverse().map(([i,p]) => [x(radius+i),y(p.low)]);
      graph.append(svg("path", {d:path([...upper,...lower])+" Z",class:"fin-centered-band"+variant}));
      graph.append(svg("path", {d:path(s.map(([i,p]) => [x(radius+i),y(p.center)])),class:"fin-centered-future"+variant}));
    }
    const plans = [{plan:anchor}, ...forecast];
    if (shownForecast(variant) && forecast.some(p => p.plan != null)) for (const s of segments(plans, point => point.plan != null))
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
  let request = 0, previousDay = "", revisions = {}, exclusions = {}, selectionMonth = "";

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
        let changed = false;
        for (const code of [...new Set(accounts.map(a=>a.currency))]) {
          const group = accounts.filter(a=>a.currency===code);
          if (!group.some(a=>included.has(a.id)===a.excluded)) continue;
          const visible = new Set(group.map(a=>a.id));
          const excluded = [...new Set([...(exclusions[code] || []).filter(id=>!visible.has(id)),
            ...group.filter(a=>!included.has(a.id)).map(a=>a.id)])].sort();
          await finance("/balances/selection", {month:selectionMonth,currency:code,
            rev:revisions[code] || 0,excluded});
          changed = true;
        }
        selected = {days:Number(data.get("days")),currency:data.get("currency"),source:data.getAll("source"),account:[]};
        await load();
        if (changed) await root.onSelection?.();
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
      const asOf = i === data.radius && data.actual[i] == null && data.forecast_scope === "partial" && part?.carried && part?.anchor != null;
      const partial = full
        ? (data.forecast_scope ? data.forecast_scope === "partial" : full.center == null && part?.forecast[forecastIndex].center != null)
        : asOf || data.actual[i] == null && part?.actual[i] != null;
      const p = partial && full ? part.forecast[forecastIndex] : full;
      const history = i < data.radius && data.actual[i] == null ? data.history_as_of?.[i] : null;
      if (history?.amount != null) {
        detail.textContent = day(previousDay)+` · Известная часть · ${history.count} из ${data.coverage.selected} счетов · `+
          (history.carried ? "Оценка прошлого по данным на тот день · " : "Факт · ")+value(history.amount,unit)+
          (history.carried ? ` · перенесено остатков: ${history.carried} (старейший от ${shortDay(history.oldest_carried)})` : "");
        events.replaceChildren(); events.hidden = true;
        dateControl.setAttribute("aria-valuetext", detail.textContent);
        return;
      }
      const amount = asOf ? part.anchor : partial ? part.actual[i] : data.actual[i];
      const now = i === data.radius ? " · сегодня" : "";
      const text = p ? (p.center == null ? "Прогноз недоступен" :
        value(p.center,unit)+(Number(p.low)===Number(p.high) ? "" : ` · диапазон ${value(p.low,unit)} — ${value(p.high,unit)}`)) : value(amount,unit);
      const coverage = partial
        ? `Известная часть · ${part.count} из ${data.coverage.selected} счетов · `
        : "";
      const covered = p ? data.coverage.anchored : data.actual_coverage[i];
      detail.textContent = day(previousDay)+now+" · "+coverage+(p ? "Прогноз · " : asOf ? "Оценка остатка по последним данным · " : "Факт · ")+text+
        (partial ? "" : ` · известен баланс ${covered} из ${data.coverage.selected} счетов`);
      const shown = p?.center != null ? p : null;
      events.replaceChildren(...(shown?.items || []).map(item => h("li",{},eventText(item))),
        ...(shown?.item_count > shown?.items.length ? [h("li",{},`Ещё ${shown.item_count-shown.items.length}`)] : []));
      events.hidden = !shown?.item_count;
      dateControl.setAttribute("aria-valuetext", detail.textContent);
    }
    dateControl.oninput = () => move(Number(dateControl.value));
    const c = data.coverage;
    const coverage = [
      `Баланс на сегодня известен для ${c.anchored} из ${c.selected} счетов`,
      data.forecast_scope === "none" ? "прогноз недоступен: нет подтверждённой точки отсчёта и курса" :
        `в расчёте ${c.planned} планов и ${c.estimated} оценок`,
      data.forecast_scope === "partial" && data.partial?.carried ?
        `оценка на сегодня включает последние известные остатки ${data.partial.carried} счетов (старейший от ${shortDay(data.partial.oldest_carried)})` : "",
      c.incoming === 0 ? "подтверждённых будущих поступлений в расчёте нет" : "",
      data.income_evidence?.unverified_dividends ?
        `выплаты кафе без подтверждения назначения (все счета): ${data.income_evidence.unverified_dividends}` : "",
      data.income_evidence?.unscheduled_receivables ?
        `действующие требования без открытого срока в плане (все счета): ${data.income_evidence.unscheduled_receivables}, не предсказаны` : "",
      c.loose_counted ? `в оценке включено движений без привязки к счёту: ${c.loose_counted}` : "",
      c.planned+c.estimated || data.forecast_scope === "none" ? "" : "данных для прогноза мало, показан последний остаток без будущих трат",
      data.estimates_saved_on ? "дневные оценки сохранены "+shortDay(data.estimates_saved_on) : "",
      data.forecast_scope !== "full" && data.partial?.without_balance ? `учтены движения по счетам без известного остатка: ${data.partial.without_balance}` : "",
      c.unmodelled ? `не вошло в показанный прогноз: ${c.unmodelled} движений (нет остатка, курса, подтверждения, суммы или срока)` : "",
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
        data.actual.some(v => v == null) && data.history_as_of?.some(p => p.amount != null) ?
          h("span",{class:"history"},"История: известная часть по данным на каждый день") : null,
        data.partial ? h("span",{class:"partial"},`${data.partial.carried ? "Оценка по известным остаткам" : "Известная часть"} · ${data.partial.count} из ${c.selected} счетов`) : null),
      h("p",{class:"fin-note"},coverage+"."),
      h("p",{class:"fin-note"},
        (selected.currency==="ALL" ? "Общий график пересчитан по последним сохранённым курсам. " : "")+
        "Прогноз учитывает известные планы и оценки. Ориентировочная сумма, заданная вами без диапазона, показана одной линией. Оценка прошлого использует только остатки, известные на выбранную дату; при изменении состава счетов линия прерывается. Пробелы фактов и курсов сохранены."));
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
      selectionMonth = data.today.slice(0,7);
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

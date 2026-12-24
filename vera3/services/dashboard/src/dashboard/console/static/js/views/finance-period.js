/** Период графика остатков: готовые варианты, свой промежуток и его границы на оси. */
import { h } from "../dom.js";
import { getStored, remember } from "../kit.js";

const STORE = "finance.chartPeriod";
const PERIODS = [["day","День","За день"], ["week","Нед","За неделю"], ["month","Мес","За месяц"], ["quarter","3 мес","За 3 месяца"],
  ["year","Год","За год"], ["all","Всё","За всё время"], ["custom","Свой","Свой период"]];
const MONTHS = {month:1, quarter:3, year:12};
const ISO = /^\d{4}-\d{2}-\d{2}$/;

function daysBack(iso, n) {
  const d = new Date(iso+"T12:00:00Z");
  d.setUTCDate(d.getUTCDate()-n);
  return d.toISOString().slice(0, 10);
}
/** 31 марта минус месяц — последний день февраля, а не 3 марта. */
function monthsBack(iso, n) {
  const [y, m, d] = iso.split("-").map(Number);
  const last = new Date(Date.UTC(y, m-n, 0)).getUTCDate();
  return new Date(Date.UTC(y, m-1-n, Math.min(d, last))).toISOString().slice(0, 10);
}

/** Запрошенные границы, включительно; пустая строка — без границы. */
export function bounds(period, today) {
  if (period.id === "custom") return [period.from, period.to];
  if (period.id === "all") return ["", today];
  return [period.id === "day" ? daysBack(today, 1) : period.id === "week" ? daysBack(today, 7) : monthsBack(today, MONTHS[period.id]), today];
}

/**
 * Дни оси: запрошенный период, обрезанный до первого и последнего дня с остатком.
 * `runs` — отрезки всех линий. null — в периоде нет ни одного остатка; `short` — данных меньше, чем просили.
 */
export function visible(period, days, runs) {
  if (!runs.length) return null;
  const first = Math.min(...runs.map(r => r.start)), last = Math.max(...runs.map(r => r.start + r.values.length - 1));
  const [from, to] = bounds(period, days.at(-1));
  let a = first, b = last;
  while (a <= b && days[a] < from) a++;
  while (b >= a && days[b] > to) b--;
  return a > b ? null : {a, b, late:Boolean(from) && from < days[first], early:to < days.at(-1) ? to > days[last] : last < days.length-1};
}

function read() {
  const saved = getStored(STORE, null);
  const known = PERIODS.some(([id]) => id === saved?.id);
  if (!known || (saved.id === "custom" && !(ISO.test(saved.from) && ISO.test(saved.to) && saved.from <= saved.to))) return {id:"month"};
  return saved;
}

/** Кнопки периода и поля «С» и «По». `onChange` зовётся только с пригодным периодом. */
export function periodBar(today, onChange) {
  let period = read();
  const [start] = bounds(period, today);
  const error = h("p", {class:"fin-warning", role:"alert"});
  const from = h("input", {type:"date", "aria-label":"Начало периода", max:today, value:start || monthsBack(today, 1)});
  const to = h("input", {type:"date", "aria-label":"Конец периода", max:today, value:period.id === "custom" ? period.to : today});
  const range = h("div", {class:"fin-period-range"}, h("label", {}, "С", from), h("label", {}, "По", to), error);
  const group = h("div", {class:"fin-lines-codes fin-period", role:"group", "aria-label":"Период графика"});
  const sync = () => {
    for (const b of group.children) b.setAttribute("aria-pressed", String(b.dataset.key === period.id));
    range.hidden = period.id !== "custom";
    error.hidden = !error.textContent;
  };
  const pick = next => { period = next; error.textContent = ""; remember(STORE, period); sync(); onChange(period); };
  const custom = () => {
    if (!from.value || !to.value) return;  // дату ещё набирают
    if (from.value > to.value) { error.textContent = "Начало периода позже конца."; sync(); return; }
    pick({id:"custom", from:from.value, to:to.value});
  };
  from.onchange = to.onchange = custom;
  group.append(...PERIODS.map(([id, text, title]) => h("button", {type:"button", "data-key":id, "aria-label":title, title,
    onclick:() => {
      if (id !== "custom") { pick({id}); return; }
      const [a, b] = bounds(period, today);
      from.value = a || from.value; to.value = b;
      custom();
    }}, text)));
  sync();
  return {group, range, period:() => period};
}

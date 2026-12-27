/** Общие детали графиков остатков: деления осей, метки рядов, чтение и обрезка отрезков. */
import { h } from "../dom.js";

export const SLOTS = 8;
/** Поле кода валюты: три буквы или USDT, как `ledger.Currency`. */
export const CURRENCY_FIELD = {maxLength:4, pattern:"[A-Za-z]{3}|[Uu][Ss][Dd][Tt]"};
export const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:2});
export const compact = new Intl.NumberFormat("ru-RU", {notation:"compact", maximumFractionDigits:1});
const utc = (iso, format) => new Date(iso+"T12:00:00Z").toLocaleDateString("ru-RU", {...format, timeZone:"UTC"});
export const day = iso => utc(iso, {day:"numeric", month:"short", year:"numeric"});
export const shortDay = iso => utc(iso, {day:"numeric", month:"short"}).replace(".", "");
const monthName = (iso, year) => utc(iso, {month:"short", ...(year ? {year:"2-digit"} : {})}).replace(/\.| г\./g, "");

/**
 * Имя счёта без служебного хвоста: «mono · Мои · 1234 · a1b2c3» → «mono · Мои · 1234». Хвост остаётся, если без него
 * два счёта назывались бы одинаково. Это только подпись: адресует счёт по-прежнему полное имя.
 */
const TAIL = / · [0-9a-f]{6}$/;
let shared = new Set();
export function nameAccounts(names) {
  const seen = new Set();
  shared = new Set();
  for (const name of new Set(names.filter(Boolean))) {
    const plain = name.replace(TAIL, "");
    if (seen.has(plain)) shared.add(plain);
    seen.add(plain);
  }
}
export const accountName = name => {
  const plain = name?.replace(TAIL, "");
  return shared.has(plain) ? name : plain;
};

export function svg(tag, props) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(props)) el.setAttribute(k, String(v));
  return el;
}

/** Метка ряда: цвет и форма, чтобы линии различались и без цвета. */
export const mark = (slot, color) => {
  const el = h("i", {class:"fin-lines-mark", "data-slot":slot < 0 ? "total" : String(slot % SLOTS),
    "data-shape":slot < 0 ? "line" : String(slot % SLOTS), "aria-hidden":"true"});
  if (color) el.style.setProperty("--c", color);
  return el;
};

export function niceTicks(lo, hi) {
  if (lo === hi) return [lo];
  const raw = (hi - lo) / 4, power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(f => f*power).find(s => s >= raw);
  const out = [];
  for (let v = Math.floor(lo/step)*step; v < hi + step*(1-1e-9); v += step) out.push(Math.abs(v) < step*1e-9 ? 0 : v);
  return out;
}

/** Денежные деления: столько знаков компактной подписи, сколько нужно для шага шкалы. */
export function moneyTickLabels(ticks) {
  if (ticks.length < 2) return ticks.map(v => compact.format(v));
  const step = Math.abs(ticks.at(-1)-ticks[0])/(ticks.length-1);
  if (!step || !Number.isFinite(step)) return ticks.map(v => compact.format(v));
  const largest = Math.max(1, ...ticks.map(Math.abs));
  const scalePower = Math.min(12, 3*Math.floor(Math.log10(largest)/3));
  const stepPower = Math.floor(Math.log10(step)+1e-9);
  const mantissa = step/10**stepPower;
  // niceTicks also uses 2.5 as a step: it needs one more significant decimal.
  const fraction = Math.abs(mantissa-Math.round(mantissa)) > 1e-7 ? 1 : 0;
  const digits = Math.min(20, Math.max(1, scalePower-stepPower+fraction));
  const format = digits === 1 ? compact : new Intl.NumberFormat("ru-RU", {notation:"compact", maximumFractionDigits:digits});
  return ticks.map(v => format.format(v));
}

function tickDays(days) {
  const n = days.length;
  if (n <= 120) {
    const every = Math.max(1, Math.ceil((n-1)/5));
    return days.map((iso, i) => [i, shortDay(iso)]).filter(([i]) => i % every === 0);
  }
  const starts = days.map((iso, i) => [i, iso]).filter(([i, iso]) => i === 0 || iso.endsWith("-01"));
  const every = Math.max(1, Math.ceil(starts.length/6));
  const kept = starts.filter((_, k) => k % every === 0);
  if (kept.length > 1 && kept[1][0] < n*.07) kept.splice(1, 1);
  return kept.map(([i, iso], k) => [i, monthName(iso, k === 0 || iso.slice(5, 7) === "01")]);
}

/** Подписи дат; `at` переводит номер дня в долю ширины. Крайние подписи не выходят за график. */
export const dateTicks = (days, at) => h("div", {class:"fin-lines-ticks", "aria-hidden":"true"},
  ...tickDays(days).map(([i, text], k, all) => {
    const edge = days.length > 1 && at(i) > .96 ? "end" : days.length > 1 && i === 0 ? "start" : "";
    const t = h("small", {class:[edge, all.length > 3 && k % 2 ? "minor" : ""].filter(Boolean).join(" ")}, text);
    t.style.left = at(i)*100+"%";
    return t;
  }));

/** Значение дня: [число, оценка] или null, если остаток неизвестен. */
export function valueAt(runs, d) {
  for (const r of runs) if (d >= r.start && d < r.start + r.values.length) return [Number(r.values[d-r.start]), Boolean(r.estimated)];
  return null;
}

/** Отрезки внутри дней `from…to` включительно; номера дней отсчитываются от `from`. */
export const clipRuns = (runs, from, to) => runs.flatMap(r => {
  const a = Math.max(r.start, from), b = Math.min(r.start + r.values.length - 1, to);
  return a > b ? [] : [{...r, start:a-from, values:r.values.slice(a-r.start, b-r.start+1)}];
});

/** Путь одного отрезка; отрезок, продолжающий предыдущий, присоединяется к нему, одиночный день виден точкой. */
export function runPath(run, previous, x, y) {
  const pts = run.values.map((v, k) => [x(run.start+k), y(Number(v))]);
  if (previous && previous.start + previous.values.length === run.start)
    pts.unshift([x(run.start-1), y(Number(previous.values.at(-1)))]);
  return pts.map(([px, py], k) => (k ? "L" : "M")+px.toFixed(2)+" "+py.toFixed(2)).join(" ")+(pts.length === 1 ? " h.1" : "");
}

/** Accounts that entered this day's total without an actual balance: the last confirmed one, or zero when there never was any. */
export const carriedOn = (missing, iso) => missing.filter(m => !m.last_known || m.last_known < iso);
export const carriedText = (items, withCode) => items.length ? "≈ "+items.map(m => (withCode ? m.currency+" " : "")+"«"+m.account+"» — "+
  (m.last_known ? "остаток от "+day(m.last_known) : "данных нет, считается 0")).join("; ") : "";

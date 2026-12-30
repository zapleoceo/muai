/** Presentation only. Chart visibility never changes which balances are included. */
import { h } from "../dom.js";
import { latest } from "./finance-accounts.js";
import { accountName, mark, money, shortDay, SLOTS, svg } from "./finance-chart-kit.js";
import { bounds } from "./finance-period.js";

const shown = new Set();
const signed = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:2, signDisplay:"exceptZero"});

function movement({days, usd}, period) {
  const [from, to] = bounds(period, days.at(-1));
  const a = days.findIndex(v => v >= from), b = days.findLastIndex(v => v <= to);
  const totals = usd?.totals || [];
  const box = h("div", {class:"fin-change"});
  if (a < 0 || b <= a) return box;
  const delta = i => totals[i] == null || totals[i-1] == null ? null : Number(totals[i])-Number(totals[i-1]);
  const change = totals[a] == null || totals[b] == null ? "—" : "≈ "+signed.format(totals[b]-totals[a])+" USD";
  const values = days.slice(a+1,b+1).map((_,i) => delta(a+i+1));
  const peak = Math.max(...values.map(v => Math.abs(v || 0)), 0.01);
  if (!values.some(v => v != null)) return box;
  const bars = svg("svg", {viewBox:"0 0 "+values.length+" 48", preserveAspectRatio:"none", role:"img",
    "aria-label":"Изменение остатка по дням в USD"});
  bars.append(svg("line", {x1:0, x2:values.length, y1:24, y2:24, stroke:"var(--separator)"}));
  values.forEach((v,i) => {
    if (v == null || !v) return;
    const height = Math.max(1, Math.abs(v)*23/peak);
    const rect = svg("rect", {x:i+.13, y:v>0 ? 24-height : 24, width:.74, height, class:v>0?"gain":"loss"});
    const tip = svg("title", {});
    tip.textContent = shortDay(days[a+i+1])+" · ≈ "+signed.format(v)+" USD";
    rect.append(tip);
    bars.append(rect);
  });
  box.append(h("div", {}, h("span", {}, "Изменение за период"), h("strong", {}, change)),
    h("small", {}, shortDay(days[a])+" — "+shortDay(days[b])), bars);
  return box;
}

export function portfolio(report, redraw) {
  const {days, currencies, usd} = report.balances;
  const list = h("section", {class:"fin-wallet", "aria-label":"Все счета"});
  const entries = new Map();
  for (const source of report.connections || []) entries.set(JSON.stringify([source.currency,source.account]), source);
  for (const [currency, group] of Object.entries(currencies)) for (const {account} of group.accounts || []) {
    const id = JSON.stringify([currency,account]);
    if (!entries.has(id)) entries.set(id,{currency,account});
  }
  const buttons = [], lines = [];
  const clear = h("button", {type:"button", class:"plain", onclick:() => {
    shown.clear();
    for (const button of buttons) button.setAttribute("aria-pressed","false");
    clear.disabled = true;
    redraw();
  }}, "Только итог");
  list.append(h("header", {}, h("h2", {}, "Счета"), clear));
  const rows = h("div", {class:"fin-wallet-list"});
  for (const [id, source] of entries) {
    const {account, currency} = source, group = currencies[currency];
    const data = group?.accounts.find(a => a.account === account);
    const point = data && latest(data, days);
    const line = group?.lines?.accounts.find(a => a.account === account);
    const quote = usd?.rates?.[currency];
    const rate = currency === "USD" ? 1 : !quote?.gap && Number(quote?.rate);
    const available = rate > 0 && Boolean(line?.runs.length);
    const label = accountName(account)+" · "+currency;
    const slot = buttons.length % SLOTS;
    const color = line?.color || "var(--fin-s"+slot+")";
    const note = [source.error ? "Ошибка обновления" : "", data?.excluded ? "Вне итога" : "",
      !point ? "Нет остатка" : point.day !== days.at(-1) ? shortDay(point.day) : "",
      point && !rate ? "Нет курса" : ""].filter(Boolean).join(" · ");
    const button = h("button", {type:"button", class:"fin-wallet-row", disabled:!available,
      "aria-pressed":String(available && shown.has(id)), title:"Линия на графике · "+label,
      onclick:() => {
        if (shown.has(id)) shown.delete(id); else shown.add(id);
        button.setAttribute("aria-pressed",String(shown.has(id)));
        clear.disabled = !lines.some(l => shown.has(l.id));
        redraw();
      }}, mark(slot,color), h("span", {}, accountName(account), note ? h("small", {}, note) : null),
      h("strong", {}, point ? (point.estimated?"≈ ":"")+money.format(point.value)+" "+currency : "— "+currency));
    buttons.push(button);
    rows.append(button);
    if (available) lines.push({id, line:{...line,color}, label, slot, rate});
  }
  clear.disabled = !lines.some(l => shown.has(l.id));
  list.append(rows);
  return {list, movement:period => movement(report.balances,period),
    selected:() => lines.filter(l => shown.has(l.id)).map(({line,label,slot,rate}) => ({...line,label,slot,
      runs:line.runs.map(run => ({...run, values:run.values.map(v => Number(v)*rate)}))}))};
}

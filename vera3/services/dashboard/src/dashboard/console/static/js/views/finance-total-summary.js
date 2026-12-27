/** Абсолютный общий баланс: отрисовка готовых серверных сумм, не новый расчёт. */
import { h } from "../dom.js";
import { clipRuns } from "./finance-chart-kit.js";
import { visible } from "./finance-period.js";
import { totalNotes } from "./finance-totals.js";

/** Только готовые точки общего итога: null разрывает линию, 0 остаётся точкой. */
function sumRuns(totals, carried = []) {
  const runs = [];
  for (const [start, value] of totals.entries()) {
    if (value == null) continue;
    const estimated = Boolean(carried[start]), last = runs.at(-1);
    if (last && last.estimated === estimated && last.start+last.values.length === start) last.values.push(value);
    else runs.push({start, estimated, values:[value]});
  }
  return runs;
}

export function usdBalanceChart(report, period, chart) {
  const {days, usd} = report.balances;
  const runs = sumRuns(usd?.totals || [], usd?.carried || []);
  const view = visible(period, days, runs);
  const box = h("div", {class:"fin-usd-total"});
  if (!view) {
    box.append(h("p", {class:"fin-note", role:"status"}, "За этот период общего остатка в USD нет."),
      ...totalNotes(usd, days.length-1, days).map(t => h("p", {class:"fin-note"},t)));
    return box;
  }
  const total = clipRuns(runs, view.a, view.b);
  if (total.reduce((n,r) => n+r.values.length, 0) < 2) {
    box.append(h("p", {class:"fin-note", role:"status"}, "График появится, когда общий остаток будет хотя бы за два дня."));
    return box;
  }
  box.append(h("p", {class:"fin-note"}, "Общий остаток в USD по последнему курсу; пропуски не дорисованы."),
    chart("USD", days.slice(view.a,view.b+1), {lines:{accounts:[], total}}, {
      aggregate:true, missing:usd?.missing || [], notes:d => totalNotes(usd,view.a+d,days)
    }));
  return box;
}

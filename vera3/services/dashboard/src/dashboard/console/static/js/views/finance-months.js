/** Столбцы обзора: движение по дням месяца и доходы с расходами за полгода. */
import { h } from "../dom.js";
import { daysIn, height, peak } from "./finance-figures.js";
import { card, div, note, pair, title } from "./finance-ui.js";
import { date, money, monthShort } from "./finance-words.js";

export function trend(summary, code, month) {
  const graph = div("bars");
  const rows = summary.days;
  const max = peak(rows);
  const count = daysIn(month);
  for (let i=1; i<=count; i++) {
    const row = rows.find(x=>Number(x.day.slice(-2))===i);
    const hint = row ? date(row.day)+" · Доход "+money(row.income, code)+" · Расход "+money(row.expense,code) : "";
    const bars = div("bar",...["income","expense"].map(k=>{
      const el = h("i",{class:"fin-"+k});
      if (row && Number(row[k])) el.style.height = height(row[k],max,4);
      return el;
    }));
    bars.title = hint;
    graph.append(bars);
  }
  return card(pair(title("Движение за месяц"),div("legend",h("span",{},"Доход"),h("span",{},"Расход"))),
    rows.length ? graph : note("Подтверждённых доходов и расходов пока нет."),
    rows.length > 0 && div("axis",...[1,8,15,22,count].map(d=>h("span",{},String(d)))),
    rows.length > 0 && h("details",{},h("summary",{},"По дням"),
      ...rows.map(r=>pair(date(r.day),money(r.income,code)+" / "+money(r.expense,code)))));
}

/** `jump(month)` открывает журнал выбранного месяца. */
export function monthly(summary, code, jump) {
  const months=summary.months;
  const max=peak(months);
  const chart=div("months",...months.map(row=>{
    const stamp=monthShort(row.month);
    const label=row.month+" · доход "+money(row.income,code)+" · расходы "+money(row.expense,code);
    const bars=div("bar",...["income","expense"].map(k=>{
      const el=h("i",{class:"fin-"+k});
      if (Number(row[k])) el.style.height=height(row[k],max,3);
      if (Number(row[k])<0) el.classList.add("negative");
      return el;
    }));
    return h("button",{type:"button",class:"fin-month-col",title:label,"aria-label":label,onclick:()=>jump(row.month)},bars,h("small",{},stamp));
  }));
  return card(pair(title("За полгода"),div("legend",h("span",{},"Доход"),h("span",{},"Расход"))),chart,
    months.some(r=>Number(r.expense)<0) && note("Штриховка — возвраты превысили расходы."),
    h("details",{},h("summary",{},"Суммы по месяцам"),...months.map(r=>pair(r.month,money(r.income,code)+" / "+money(r.expense,code)))));
}

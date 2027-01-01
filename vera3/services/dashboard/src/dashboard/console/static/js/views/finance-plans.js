/** Вкладка «Календарь»: сетка месяца с планами и раскрываемые «Долги и обязательства». Строится один раз. */
import { h } from "../dom.js";
import { financeCalendar } from "./finance-calendar.js";
import { centeredBalance } from "./finance-centered.js";
import { obligationsPanel } from "./finance-obligations.js";
import { finance } from "./finance-request.js";
import { div } from "./finance-ui.js";

export function calendarPage(s, act){
  if(s.calendar)return [s.calendar.centered,s.calendar.view,s.calendar.debts];
  const centered=centeredBalance(s,finance);
  centered.onSelection=()=>act.reload({skipCentered:true});
  s.calendar={centered,view:financeCalendar({finance,today:s.data.today,rowActions:act.rowActions,edit:row=>act.edit(row),add:act.add,
    plan:e=>act.edit({id:crypto.randomUUID(),kind:"bill",repeat:"monthly",day:e.day,title:e.title,account:e.account,
      amount:e.amount,currency:e.currency})}),debts:debtsPanel(s)};
  const reload=s.calendar.view.reload;
  s.calendar.view.reload=()=>Promise.all([reload(),centered.reload()]);
  return [centered,s.calendar.view,s.calendar.debts];
}

/** Долги и обязательства с правкой читаются, когда их открыли. */
function debtsPanel(s){
  const body=div("block"), panel=h("details",{class:"fin-card fin-debts"},h("summary",{},h("h2",{},"Долги и обязательства")),body);
  panel.ontoggle=()=>{if(panel.open&&!body.childElementCount)body.append(obligationsPanel({finance,accounts:s.unified?.account_options||[],onSaved:()=>s.calendar?.view.reload()}));};
  return panel;
}

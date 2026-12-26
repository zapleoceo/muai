/** Вкладка «Баланс»: график остатков, текущий баланс, счета, история транзакций с предложениями и источники. */
import { preserve } from "../preserve.js";
import { accountsPanel } from "./finance-accounts.js";
import { withCandidates } from "./finance-figures.js";
import { balanceLines } from "./finance-lines.js";
import { finance } from "./finance-request.js";
import { narrowed, unifiedHistory } from "./finance-unified.js";

export function firstPage(s, act){
  const combined=withCandidates(s.unified,s.drafts,s.attached);
  if(s.unified.next&&narrowed(s.filters)&&!s.filters.failed) loadRest(s,act);
  const [now,accounts,links]=accountsPanel(s.unified,{finance,state:s.accountState,redraw:()=>preserve(s.page,act.draw),
    reload:act.reload,refresh:act.refresh,month:s.month,today:s.data.today,bybit:s.data.bybit,coverage:s.data.coverage,
    sourceError:s.sourceError,setMonth:value=>{s.month=value;act.refresh();}});
  return [balanceLines(s.unified,{finance,reload:act.reload}),now,accounts,unifiedHistory(combined,s.filters,act.rowActions),links];
}

/** Отбор и поиск смотрят во все операции: остальные страницы дочитываются сами, по разу на ответ обзора. */
function loadRest(s, act){
  if(s.restRun===s.unified) return;
  s.restRun=s.unified;
  act.rowActions.loadOlder();
}

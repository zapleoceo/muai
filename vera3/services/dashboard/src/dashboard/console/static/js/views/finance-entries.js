/** Строки записей ручного журнала: название, пояснение, сумма и переход к правке. */
import { h } from "../dom.js";
import { bold, btn, div, note } from "./finance-ui.js";
import { lineFacts, money } from "./finance-words.js";

/** Строка записи; `s` — состояние экрана (сегодня), `act.edit` открывает правку. */
export function line(s, act, r, draft=false) {
  const {late, detail} = lineFacts(r, s.data.today, draft);
  const label=div("line",div("label",bold(r.title),h("small",{},detail)),
    div("value",money(r.amount,r.currency),r.target_amount && h("small",{},"→ "+r.target+" · "+money(r.target_amount,r.target_currency))));
  return btn(label,()=>act.edit(r,draft),"fin-entry"+(late?" fin-late":""),{"data-kind":r.kind,"data-key":r.id==null?null:String(r.id)});
}

export const list = (s, act, items, empty) => items.length ? div("entries",...items.map(r=>line(s,act,r))) : note(empty);

/** «История транзакций»: поиск, отборы и дни. Саму строку рисует `finance-row.js`. */
import { h } from "../dom.js";
import { accountName } from "./finance-chart-kit.js";
import { STATUS, hasStatus, spoken } from "./finance-feed.js";
import { direction, historyRow, settled, words } from "./finance-row.js";

const dateHeading = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", year:"numeric", timeZone:"UTC"});
const note = text => h("p", {class:"fin-note"}, text);
const accountOf = (row, id) => !id || [row.account_id, row.target_id, row.counterpart_id].includes(id);
function select(label, choices, value, onChange) {
  return h("select", {"aria-label":label, "data-live-input":label, onchange:event=>onChange(event.target.value)},
    ...choices.map(([key,title])=>h("option",{value:key,selected:key===value},title)));
}

function accountChoices(accounts) {
  const counts = new Map();
  for (const a of accounts) counts.set(accountName(a.name), (counts.get(accountName(a.name)) || 0) + 1);
  const labels = new Map();
  return accounts.map(a => {
    const name = accountName(a.name);
    const label = counts.get(name)===1 ? name :
      [name, a.currency, a.source, a.owner==="other" ? "другой владелец" : ""].filter(Boolean).join(" · ");
    const ordinal=(labels.get(label)||0)+1;
    labels.set(label,ordinal);
    return [a.id, ordinal===1 ? label : `${label} · ${ordinal}`];
  });
}

/** Есть ли отбор, который должен смотреть во все операции, а не только в загруженные. */
export const narrowed=state=>Boolean(state.search||state.account||state.direction||state.status);

export function unifiedHistory(report, state, actions) {
  const {redraw, loadOlder}=actions;
  const body=h("div",{class:"fin-results"});
  const items=report.items;
  const pick=(name,value)=>{state[name]=value;state.visible=50;redraw();};
  const accounts=select("Счёт", [["","Все счета"],...accountChoices(report.account_options||[])],state.account,value=>pick("account",value));
  const movement=select("Направление",[["","Все операции"],["income","Доход"],["expense","Расход"],
    ["transfer","Перевод"],["unknown","Не подтверждено"],["settled","Отказы и предложения"]],
    state.direction,value=>pick("direction",value));
  const explained=!state.unresolved&&state.feed ? select("Разбор",Object.entries(STATUS),state.status,value=>pick("status",value)) : null;
  const quick=explained&&(state.waiting||state.status==="unknown") ? h("button",{type:"button",class:"plain fin-quick","aria-pressed":String(state.status==="unknown"),
    onclick:()=>pick("status",state.status==="unknown"?"":"unknown")},"Неизвестные"+(state.waiting?" · "+state.waiting:"")) : null;
  let typing;
  const search=h("input",{type:"search",value:state.search,placeholder:"Название, счёт, категория, сумма","aria-label":"Поиск по операциям",
    "data-live-input":"Поиск по операциям",oninput:event=>{
      clearTimeout(typing);
      const value=event.target.value;
      typing=setTimeout(()=>pick("search",value),250);
    }});
  const sought=state.search.trim().toLocaleLowerCase("ru-RU");
  // What waits for the owner is decided by the server (review_queue.waiting): the menu shows the same number.
  const rows=items.filter(row=>accountOf(row,state.account)&&(state.direction==="settled" ? settled(row) :
    (state.unresolved ? row.open : row.classification!=="offer")&&(!state.direction || direction(row)===state.direction))
    &&(!explained||hasStatus(row,state.status))&&(!sought||words(row,spoken(row)).includes(sought)));
  const quiet=state.unresolved&&!state.direction ? items.filter(row=>!row.open&&accountOf(row,state.account)).length : 0;
  let group, lastDay;
  for (const row of rows.slice(0,state.visible)) {
    if (row.movement_day !== lastDay || !group) {
      lastDay = row.movement_day;
      const stamp = new Date(lastDay+"T12:00:00Z");
      group = h("div", {class:"fin-ledger-day", "data-key":"date:"+lastDay},
        h("h3", {}, h("time", {dateTime:lastDay}, Number.isNaN(stamp.valueOf()) ? lastDay : dateHeading.format(stamp))));
      body.append(group);
    }
    group.append(...historyRow(row,actions,state));
  }
  if (quiet) body.append(note("Отказы и предложения решения не требуют · "+quiet+". Они в отборе «Отказы и предложения»."));
  const searching=report.next!=null&&narrowed(state)&&!state.failed;
  if (searching) body.append(h("p",{class:"fin-note",role:"status"},"Ищем и в более ранних операциях…"));
  else if (!rows.length) body.append(note("Нет записей по этому отбору. Это не подтверждает отсутствие операций в банке."));
  if (rows.length>state.visible) body.append(h("button",{type:"button",class:"ghost",onclick:()=>{state.visible+=50;redraw();}},"Показать ещё"));
  if (report.next!=null&&!searching&&(state.failed||rows.length<=state.visible)) body.append(
    note(state.failed ? "Более ранние операции не загрузились. Повторите попытку." : "Показан загруженный диапазон. Для более ранних записей продолжите загрузку."),
    h("button",{type:"button",class:"ghost",onclick:loadOlder},"Загрузить более ранние операции"));
  return h("section",{class:"fin-card fin-ledger","aria-label":"История транзакций"},
    h("header",{class:"fin-panel-header"},h("h2",{},state.unresolved?"Неразобранные":"История транзакций"),quick),
    h("div",{class:"fin-history-tools","data-key":"history-tools"},search,accounts,movement,explained),body);
}

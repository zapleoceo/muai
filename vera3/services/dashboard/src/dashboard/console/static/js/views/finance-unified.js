import { h } from "../dom.js";

const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const dateHeading = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", year:"numeric", timeZone:"UTC"});
const note = text => h("p", {class:"fin-note"}, text);
const direction = row => row.status==="hold"||row.status==="transfer_hint"?"transfer": ["income","refund","receivable"].includes(row.kind) ? "income" :
  ["expense","bill","payable"].includes(row.kind) ? "expense" : "transfer";
const accountOf = (row, name) => !name || row.account === name || row.target === name;
function select(label, choices, value, onChange) {
  return h("select", {"aria-label":label, "data-live-input":label, onchange:event=>onChange(event.target.value)},
    ...choices.map(([key,title])=>h("option",{value:key,selected:key===value},title)));
}

function missingFields(row) {
  if (row.origin==="statement") return [];
  const missing=[];
  if (!row.kind || row.kind==="unknown" || row.origin!=="ledger" && row.classification==="unverified") missing.push("направление");
  if (!row.amount) missing.push("сумма");
  if (!row.currency) missing.push("валюта");
  if (!row.account) missing.push("счёт");
  if (row.origin==="candidate" && row.payer!=="self") missing.push("плательщик");
  if (row.origin==="candidate" && row.account_owner!=="self") missing.push("владелец счёта");
  if (!row.category && row.origin==="candidate") missing.push("категория");
  if (row.possible_duplicate) missing.push("проверка повтора");
  return missing;
}

export function unifiedHistory(report, state, {edit, review, redraw, loadOlder}) {
  const body=h("div",{class:"fin-results"});
  const items=report.items;
  const names=[...new Set([...(report.accounts||[]),...items.flatMap(row=>[row.account,row.target]).filter(Boolean)])].sort();
  const accounts=select("Счёт", [["","Все счета"],...names.map(n=>[n,n])],state.account,
    value=>{state.account=value;state.visible=50;redraw();});
  const movement=select("Направление",[["","Все операции"],["income","Доход"],["expense","Расход"]],
    state.direction,value=>{state.direction=value;state.visible=50;redraw();});
  const rows=items.filter(row=>(!state.unresolved || missingFields(row).length || row.origin==="candidate")&&accountOf(row,state.account)&&(!state.direction || direction(row)===state.direction));
  let group, lastDay;
  for (const row of rows.slice(0,state.visible)) {
    if (row.movement_day !== lastDay || !group) {
      lastDay = row.movement_day;
      const stamp = new Date(lastDay+"T12:00:00Z");
      group = h("div", {class:"fin-ledger-day", "data-key":"date:"+lastDay},
        h("h3", {}, h("time", {dateTime:lastDay}, Number.isNaN(stamp.valueOf()) ? lastDay : dateHeading.format(stamp))));
      body.append(group);
    }
    const type=direction(row);
    const sign=type==="income" ? "+ " : type==="expense" ? "− " : "";
    const status=row.origin==="statement" ? (row.status==="hold"?"Удержание · не в журнале":
      "Выписка · может совпадать с журналом") : row.origin==="candidate" ? "Требует подтверждения" : row.statement_verified?"В журнале · сверено с выпиской":"В журнале";
    const missing=missingFields(row);
    const account=[row.account,row.target].filter(Boolean).join(" → ");
    const label=h("div",{class:"fin-line"},
      h("div",{class:"fin-label"},h("strong",{},row.title),
        h("small",{},[account,status,row.outside_owner?"Другой владелец · вне личного баланса":""].filter(Boolean).join(" · ")),
        missing.length>0?h("small",{class:"fin-row-warning"},"Уточнить: "+missing.join(", ")):null),
      h("div",{class:"fin-value"},row.amount&&row.currency?sign+money.format(row.amount)+" "+row.currency:"—"));
    const props={class:"fin-entry","data-key":row.id,"data-direction":type};
    if (row.origin==="statement") group.append(h("div",props,label));
    else group.append(h("button",{...props,type:"button",onclick:()=>row.origin==="ledger"?edit(row):review(row)},label));
  }
  if (!rows.length) body.append(note("Нет записей по этому отбору. Это не подтверждает отсутствие операций в банке."));
  if (rows.length>state.visible) body.append(h("button",{type:"button",class:"ghost",onclick:()=>{state.visible+=50;redraw();}},"Показать ещё"));
  if (report.next!=null) body.append(note("Показан загруженный диапазон. Для более ранних записей продолжите загрузку."),
    h("button",{type:"button",class:"ghost",onclick:loadOlder},"Загрузить более ранние операции"));
  return h("section",{class:"fin-card fin-ledger","aria-label":"История транзакций"},
    h("header",{class:"fin-panel-header"},h("h2",{},state.unresolved?"Неразобранные":"История транзакций"),
      h("div",{class:"fin-filters"},accounts,movement)),body, coverage(report.coverage));
}

const coverage = rows => rows.length ? h("details",{class:"fin-coverage"},h("summary",{},"Покрытие источников"),
  ...rows.map(c=>note(c.source+" · "+c.status))) : null;

export function unifiedSources(report) {
  const {days,currencies}=report.balances;
  const time=value=>{
    if(!value)return "не подтверждена";
    const date=new Date(typeof value==="number"?value*1000:value);
    return Number.isNaN(date.valueOf())?"не подтверждена":date.toLocaleString("ru-RU",{timeZone:"Asia/Ho_Chi_Minh"});
  };
  const rows=report.connections.map(source=>{
    const a=currencies[source.currency]?.accounts.find(x=>x.account===source.account);
    const point=a?.values.findLastIndex((value,i)=>value!=null&&!a.estimated?.[i]&&a.anchors.includes(days[i])) ?? -1;
    const connected=Boolean(source.connection);
    return h("li",{class:"fin-source-row"},
      h("div",{class:"fin-source-account"},h("strong",{},source.account),
        note(connected?"Прямое подключение · "+source.connection:"По выпискам / Нет подключения")),
      h("div",{class:"fin-source-balance"},
        h("strong",{},point<0?"— "+source.currency:money.format(a.values[point])+" "+source.currency),
        note("Дата баланса: "+(point<0?"не подтверждена":days[point]))),
      note((connected?"Последняя успешная связь: ":"Получение данных: ")+time(source.contact)));
  });
  return h("section",{class:"fin-card fin-ledger","aria-label":"Источники счетов"},
    h("header",{class:"fin-panel-header"},h("h2",{},"Источники счетов")),
    rows.length?h("ul",{class:"fin-source-list bare"},...rows):note("Подтверждённых счетов пока нет."),
    coverage(report.coverage));
}

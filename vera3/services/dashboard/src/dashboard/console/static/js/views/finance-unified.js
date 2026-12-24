import { h } from "../dom.js";
import { getStored, remember } from "../kit.js";

const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const dateHeading = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", year:"numeric", timeZone:"UTC"});
const note = text => h("p", {class:"fin-note"}, text);
const POSTER = {deposit_charge:"deposit", deposit_topup:"deposit", cafe_order:"expense", dividend:"income"};
const nonMovement = row => row.origin==="candidate" && ["declined","hold","bill"].includes(row.classification);
const direction = row => nonMovement(row) ? "unknown" : row.review==="pending" || row.origin==="deposit" && row.status==="unknown" ? "unknown" : POSTER[row.kind] ? POSTER[row.kind] : row.origin!=="ledger" && row.classification==="unverified" ? "unknown" :
  ["income","refund","receivable"].includes(row.kind) ? "income" :
  ["expense","bill","payable"].includes(row.kind) ? "expense" : row.kind==="transfer" ? "transfer" : "unknown";
// What the owner can answer: a question, a correction of the rule, or taking that correction back.
const CHOICES = {pending:[["Моя операция",true],["Не моя",false]], auto:[["Не моя",false]], rejected:[["Всё-таки моя",null]]};
const accountOf = (row, id) => !id || row.account_id === id || row.target_id === id;
const unknown = value => !value || value==="unknown";
function select(label, choices, value, onChange) {
  return h("select", {"aria-label":label, "data-live-input":label, onchange:event=>onChange(event.target.value)},
    ...choices.map(([key,title])=>h("option",{value:key,selected:key===value},title)));
}

function missingFields(row) {
  if (["statement","deposit"].includes(row.origin) || nonMovement(row)) return [];
  const missing=[];
  if (direction(row)==="unknown") missing.push("направление");
  if (!row.amount) missing.push("сумма");
  if (!row.currency) missing.push("валюта");
  if (!row.account) missing.push("счёт");
  if ((row.origin==="candidate" && unknown(row.payer)) || row.origin==="ledger" && row.payer==="unknown") missing.push("плательщик");
  if ((row.origin==="candidate" && unknown(row.account_owner)) || row.origin==="ledger" && row.account_owner==="unknown") missing.push("владелец счёта");
  return missing;
}

function accountChoices(accounts) {
  const counts = new Map();
  for (const a of accounts) counts.set(a.name, (counts.get(a.name) || 0) + 1);
  const labels = new Map();
  return accounts.map(a => {
    const label = counts.get(a.name)===1 ? a.name :
      [a.name, a.currency, a.source, a.owner==="other" ? "другой владелец" : ""].filter(Boolean).join(" · ");
    const ordinal=(labels.get(label)||0)+1;
    labels.set(label,ordinal);
    return [a.id, ordinal===1 ? label : `${label} · ${ordinal}`];
  });
}

function evidenceLabel(row) {
  if(row.origin==="deposit") return row.note;
  if(row.origin==="statement") {
    if(row.status==="hold") return "Удержание из выписки";
    if(row.status==="transfer_hint") return "Выписка · возможный перевод";
    return "Только выписка";
  }
  if(nonMovement(row)) return {declined:"Отклонено · деньги не списаны",hold:"Удержание · списание не подтверждено",bill:"Счёт к оплате · не расход"}[row.classification];
  if(row.possible_duplicate) return "Возможный повтор";
  if(direction(row)==="unknown") return "Направление не подтверждено";
  if(row.origin==="candidate") return "Требует подтверждения";
  return row.statement_verified ? "В журнале · сверено с выпиской" : "В журнале";
}

const needsReview = row => missingFields(row).length>0 || row.origin==="candidate" || row.review==="pending";
const STATUS = {ledger:row=>row.origin==="ledger" && !needsReview(row), review:needsReview,
  statement:row=>row.origin==="statement", deposit:row=>row.origin==="deposit"};
/** Text the owner can find a row by: names, accounts, sources, date and the amount as shown. */
const haystack = row => [row.title,row.account,row.target,row.account_source,row.source,row.category,row.movement_day,
  row.amount,row.amount&&money.format(row.amount),row.currency,evidenceLabel(row)].filter(Boolean).join(" ").toLocaleLowerCase();

export function unifiedHistory(report, state, {edit, review, loadOlder, decide, switcher}) {
  const verdict=(row,label,mine)=>h("button",{type:"button",class:"plain",onclick:async event=>{
    event.target.disabled=true;
    try { await decide(row,mine); }
    catch(err) { event.target.disabled=false;event.target.parentElement.append(h("small",{class:"fin-row-warning"},err.message)); }
  }},label);
  const body=h("div",{class:"fin-results"});
  const items=report.items;
  // Filters re-render only the list: typing in the search keeps focus and the chart above stays put.
  const refilter=()=>{state.visible=50;fill();};
  const accounts=select("Счёт", [["","Все счета"],...accountChoices(report.account_options||[])],state.account,
    value=>{state.account=value;refilter();});
  const movement=select("Направление",[["","Все операции"],["income","Доход"],["expense","Расход"],
    ["transfer","Перевод"],["deposit","С депозита"],["unknown","Не подтверждено"]],
    state.direction,value=>{state.direction=value;refilter();});
  const status=state.unresolved ? null : select("Статус",[["","Любой статус"],["ledger","В журнале"],
    ["review","Требует разбора"],["statement","Только выписка"],["deposit","Депозит Poster"]],
    state.status||"",value=>{state.status=value;refilter();});
  const search=h("input",{type:"search",value:state.query||"",placeholder:"Название, счёт, сумма",
    "aria-label":"Найти операцию",enterKeyHint:"search",oninput:event=>{state.query=event.target.value;refilter();}});
  function line(row) {
    const type=direction(row);
    const sign=row.origin==="deposit" ? row.sign&&row.sign+" " : type==="income" ? "+ " : type==="expense" ? "− " : "";
    const missing=missingFields(row);
    const account=[row.account,row.target].filter(Boolean).join(" → ");
    const amount=row.amount&&row.currency ? sign+money.format(row.amount)+" "+row.currency : "Сумма не указана";
    const label=h("div",{class:"fin-line"},
      h("div",{class:"fin-label"},h("strong",{},row.title),h("small",{},[row.movement_day,account,row.account_source||row.source].filter(Boolean).join(" · ")),
        h("small",{},evidenceLabel(row)+(row.outside_owner||row.account_owner==="other" ? " · Другой владелец" : "")),
        missing.length>0?h("small",{class:"fin-row-warning"},"Уточнить: "+missing.join(", ")):null),
      h("div",{class:"fin-value"},amount));
    const props={class:"fin-entry","data-key":row.id,"data-kind":type,"data-direction":type};
    if (row.origin==="statement") return h("details",props,h("summary",{},label),
      note(`Источник: выписка ${row.account_source || "банка"}. ${account}, ${row.movement_day}, ${amount}.`));
    if (row.origin==="deposit") return h("div",props,label,
      CHOICES[row.review] ? h("div",{class:"fin-feed-choose"},...CHOICES[row.review].map(([label,mine])=>verdict(row,label,mine))) :
      row.review==="decided" ? h("div",{class:"fin-feed-choose"},verdict(row,"Вернуть на проверку",null)) : null);
    return h("button",{...props,type:"button",onclick:()=>row.origin==="ledger"?edit(row):review(row)},label);
  }
  function fill() {
    body.replaceChildren();
    const query=(state.query||"").toLocaleLowerCase().trim();
    const rows=items.filter(row=>(!state.unresolved || needsReview(row))&&accountOf(row,state.account)&&
      (!state.direction || direction(row)===state.direction)&&(state.unresolved || !state.status || STATUS[state.status]?.(row))&&
      (!query || haystack(row).includes(query)));
    let group, lastDay;
    for (const row of rows.slice(0,state.visible)) {
      if (row.movement_day !== lastDay || !group) {
        lastDay = row.movement_day;
        const stamp = new Date(lastDay+"T12:00:00Z");
        group = h("div", {class:"fin-ledger-day", "data-key":"date:"+lastDay},
          h("h3", {}, h("time", {dateTime:lastDay}, Number.isNaN(stamp.valueOf()) ? lastDay : dateHeading.format(stamp))));
        body.append(group);
      }
      group.append(line(row));
    }
    if (!rows.length) body.append(note(query ? "По запросу ничего не найдено в загруженном диапазоне." :
      "Нет записей по этому отбору. Это не подтверждает отсутствие операций в банке."));
    if (rows.length>state.visible) body.append(h("button",{type:"button",class:"ghost",onclick:()=>{state.visible+=50;fill();}},"Показать ещё"));
    if (report.next!=null) body.append(note("Показан загруженный диапазон. Для более ранних записей продолжите загрузку."),
      h("button",{type:"button",class:"ghost",onclick:loadOlder},"Загрузить более ранние операции"));
  }
  fill();
  return h("section",{class:"fin-card fin-ledger","aria-label":"История транзакций","data-key":"finance-history"},
    h("header",{class:"fin-panel-header"},h("h2",{},state.unresolved?"Неразобранные":"История транзакций"),switcher||null),
    h("div",{class:"fin-history-tools"},search,h("div",{class:"fin-filters"},accounts,movement,status)),
    body, coverage(report.coverage));
}

const coverage = rows => rows.length ? h("details",{class:"fin-coverage"},h("summary",{},"Покрытие источников"),
  ...rows.map(c=>note(c.source+" · "+c.status))) : null;

const ZERO="finance.zeroBalances";
const LINK_AGE=3*3600e3; // a direct source is read every hour
const moment=value=>new Date(typeof value==="number"?value*1000:value).valueOf();

/** Only a zero read today through a working source may be hidden. Unknown, failed and outdated ones stay. */
function confirmedZero(value,day,source) {
  const now=Date.now();
  if(value==null||Number(value)!==0||day!==new Date(now).toLocaleDateString("en-CA",{timeZone:"Asia/Ho_Chi_Minh"})) return false;
  return !source.connection||Boolean(source.contact)&&now-moment(source.contact)<LINK_AGE;
}

/** Latest known value of a run list: [value, iso day, estimated] or null. */
function latest(runs, days) {
  const run=runs?.at(-1);
  if(!run?.values.length) return null;
  return [run.values.at(-1), days[run.start+run.values.length-1], run.estimated];
}

/** «Текущий баланс»: the personal total per currency and the USD view, each with its own date. */
function currentBalance(report) {
  const {days=[],currencies={},usd}=report.balances||{};
  const tiles=Object.entries(currencies).flatMap(([code,group])=>{
    const point=latest(group.lines?.total,days);
    return point ? [[code,point]] : [];
  });
  const usdIndex=usd?.totals?.findLastIndex(v=>v!=null) ?? -1;
  if(usdIndex>=0) tiles.push(["USD · общий",[usd.totals[usdIndex],days[usdIndex],true]]);
  if(!tiles.length) return note("Текущий баланс пока не посчитан: нет подтверждённых остатков.");
  return h("div",{class:"fin-now",role:"list","aria-label":"Текущий баланс"},...tiles.map(([code,[value,day,estimated]])=>
    h("div",{class:"fin-now-tile",role:"listitem"},h("small",{},code),
      h("strong",{},(estimated?"≈ ":"")+money.format(value)),h("small",{},"на "+(day?day.split("-").reverse().join("."):"—")))));
}

const PROVIDERS={Mono:"mono",Bybit:"bybit"};

/** Accounts of the first tab: balance, source, last update and error side by side; setup beneath. */
export function accountsPanel(report,{redraw,stale,setup=[]}) {
  const {days,currencies}=report.balances;
  const time=value=>{
    if(!value)return "не подтверждена";
    const date=new Date(moment(value));
    return Number.isNaN(date.valueOf())?"не подтверждена":date.toLocaleString("ru-RU",{timeZone:"Asia/Ho_Chi_Minh"});
  };
  const showZero=getStored(ZERO,true);
  const panels=h("div",{class:"fin-setup","data-key":"finance-setup"},...setup);
  const configure=provider=>{
    const panel=panels.querySelector(".fin-"+provider);
    if(!panel)return;
    const wrap=panel.closest("details.fin-setup-wrap");
    if(wrap)wrap.open=true;
    panel.open=true;  // the panel loads its accounts on the native toggle event
    panel.scrollIntoView({block:"nearest",behavior:"smooth"});
    panel.querySelector("summary")?.focus({preventScroll:true});
  };
  let zeros=0;
  const rows=report.connections.flatMap(source=>{
    const a=currencies[source.currency]?.accounts.find(x=>x.account===source.account);
    const point=a?.values.findLastIndex((value,i)=>value!=null&&!a.estimated?.[i]&&a.anchors.includes(days[i])) ?? -1;
    const connected=Boolean(source.connection);
    if(!stale&&confirmedZero(a?.values[point],days[point],source)) {
      zeros+=1;
      if(!showZero) return [];
    }
    const old=connected&&source.contact&&Date.now()-moment(source.contact)>=LINK_AGE;
    const covered=(report.coverage||[]).find(c=>c.source===source.account);
    const provider=PROVIDERS[source.connection];
    return h("li",{class:"fin-source-row","data-key":"account:"+source.currency+":"+source.account},
      h("div",{class:"fin-source-account"},h("strong",{},source.account),
        note(connected?"Прямое подключение · "+source.connection:"По выпискам / Нет подключения")),
      h("div",{class:"fin-source-balance"},
        h("strong",{},point<0?"— "+source.currency:money.format(a.values[point])+" "+source.currency),
        note("Дата баланса: "+(point<0?"не подтверждена":days[point]))),
      note((connected?"Последняя успешная связь: ":"Получение данных: ")+time(source.contact)),
      source.error?h("div",{class:"fin-warning",role:"alert"},source.error):
        old?h("div",{class:"fin-warning"},"Данные не обновлялись больше трёх часов."):null,
      covered?h("small",{class:"fin-source-cover"},covered.status):null,
      provider&&setup.length?h("button",{type:"button",class:"ghost fin-source-setup",
        onclick:()=>configure(provider)},"Настроить "+source.connection):null);
  });
  return h("section",{class:"fin-card fin-ledger fin-accounts","aria-label":"Счета","data-key":"finance-accounts"},
    h("header",{class:"fin-panel-header"},h("h2",{},"Текущий баланс и счета"),
      h("label",{class:"fin-zero-toggle"},h("input",{type:"checkbox",checked:showZero,
        onchange:event=>{remember(ZERO,event.target.checked);redraw();}}),"Показывать нулевые балансы")),
    currentBalance(report),
    rows.length?h("ul",{class:"fin-source-list bare"},...rows):zeros?null:note("Подтверждённых счетов пока нет."),
    !showZero&&zeros?note("Скрыто счетов с нулём: "+zeros+". Общий итог не меняется."):null,
    setup.length?h("details",{class:"fin-setup-wrap","data-key":"finance-setup-wrap"},
      h("summary",{},"Подключить счёт или изменить настройку"),panels):null,
    coverage(report.coverage));
}

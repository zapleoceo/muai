import { h } from "../dom.js";
import { getStored, remember } from "../kit.js";

const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const dateHeading = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", year:"numeric", timeZone:"UTC"});
const note = text => h("p", {class:"fin-note"}, text);
const POSTER = {deposit_charge:"deposit", deposit_topup:"deposit", cafe_order:"expense", dividend:"income"};
const nonMovement = row => row.origin==="candidate" && ["declined","hold","bill","offer"].includes(row.classification);
// The server says which proposals need no decision: a refusal or an advert moved no money.
const settled = row => row.origin==="candidate" && row.needs_review===false && !row.confirmed;
// Confirmed by the owner is not the same as complete: a missing field is a note, not one more question.
const confirmed = row => row.origin==="ledger" ? !unknown(row.payer||"self") && !unknown(row.account_owner||"self") : Boolean(row.confirmed);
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
  if(nonMovement(row)) return {declined:"Отклонено · деньги не списаны",hold:"Удержание · списание не подтверждено",bill:"Счёт к оплате · не расход",offer:"Предложение или условие · не операция"}[row.classification];
  if(row.possible_duplicate) return "Возможный повтор";
  if(row.origin==="candidate"&&row.preview?.startsWith("Из цитаты")) return "Из цитаты · требует подтверждения";
  if(direction(row)==="unknown") return "Направление не подтверждено";
  if(row.confirmed) return ["Подтверждено вами",row.explanation].filter(Boolean).join(" · ");
  if(row.origin==="candidate") return "Требует подтверждения";
  return row.statement_verified ? "В журнале · сверено с выпиской" : "В журнале";
}

/** Every other amount of the same letter: nothing is dropped, any of them can become its own operation. */
export function nested(row, open) {
  const same=r=>r.currency===row.currency&&Number(r.amount)===Number(row.amount)&&r.id!==row.id;
  const list=(title,rows)=>rows.length>0&&h("details",{class:"fin-nested","data-key":title+row.id},
    h("summary",{},title+" · "+rows.length),
    ...rows.map(r=>h("button",{type:"button",class:"plain","data-key":"nested:"+r.id,
      "aria-label":"Отдельной операцией · "+money.format(r.amount)+" "+r.currency,onclick:()=>open(r)},
      h("span",{},money.format(r.amount)+" "+r.currency+(r.day!==row.day?" · "+r.day:"")),h("small",{},"Отдельной операцией ›"))));
  const others=row.others||[];
  return [list("Другие суммы в письме",others.filter(r=>!same(r))),list("Копии",others.filter(same))].filter(Boolean);
}

export function unifiedHistory(report, state, {edit, review, redraw, loadOlder, decide}) {
  const verdict=(row,label,mine)=>h("button",{type:"button",class:"plain",onclick:async event=>{
    event.target.disabled=true;
    try { await decide(row,mine); }
    catch(err) { event.target.disabled=false;event.target.parentElement.append(h("small",{class:"fin-row-warning"},err.message)); }
  }},label);
  const body=h("div",{class:"fin-results"});
  const items=report.items;
  const accounts=select("Счёт", [["","Все счета"],...accountChoices(report.account_options||[])],state.account,
    value=>{state.account=value;state.visible=50;redraw();});
  const movement=select("Направление",[["","Все операции"],["income","Доход"],["expense","Расход"],
    ["transfer","Перевод"],["deposit","С депозита"],["unknown","Не подтверждено"],["settled","Отказы и предложения"]],
    state.direction,value=>{state.direction=value;state.visible=50;redraw();});
  const rows=items.filter(row=>accountOf(row,state.account)&&(state.direction==="settled" ? settled(row) :
    (!state.unresolved || !settled(row)&&!confirmed(row)&&(missingFields(row).length || row.origin==="candidate" || row.review==="pending"))
    &&row.classification!=="offer"&&(!state.direction || direction(row)===state.direction)));
  const quiet=state.unresolved&&!state.direction ? items.filter(row=>settled(row)&&accountOf(row,state.account)).length : 0;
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
    const sign=row.origin==="deposit" ? row.sign&&row.sign+" " : type==="income" ? "+ " : type==="expense" ? "− " : "";
    const missing=missingFields(row);
    const account=[row.account,row.target].filter(Boolean).join(" → ");
    const amount=row.amount&&row.currency ? sign+money.format(row.amount)+" "+row.currency : "Сумма не указана";
    const label=h("div",{class:"fin-line"},
      h("div",{class:"fin-label"},h("strong",{},row.title),h("small",{},[row.movement_day,account,row.account_source||row.source].filter(Boolean).join(" · ")),
        h("small",{},evidenceLabel(row)+(row.outside_owner||row.account_owner==="other" ? " · Другой владелец" : "")),
        row.evidence?.length>1?h("small",{},"Подтверждений · "+row.evidence.length):null,
        missing.length>0?confirmed(row)?h("small",{},"Назначение неполное: "+missing.join(", ")):
          h("small",{class:"fin-row-warning"},"Уточнить: "+missing.join(", ")):null),
      h("div",{class:"fin-value"},amount));
    const props={class:"fin-entry","data-key":row.id,"data-kind":type,"data-direction":type};
    if (row.origin==="statement") group.append(h("details",props,h("summary",{},label),
      note(`Источник: выписка ${row.account_source || "банка"}. ${account}, ${row.movement_day}, ${amount}.`)));
    else if (row.origin==="deposit") group.append(h("div",props,label,
      CHOICES[row.review] ? h("div",{class:"fin-feed-choose"},...CHOICES[row.review].map(([label,mine])=>verdict(row,label,mine))) :
      row.review==="decided" ? h("div",{class:"fin-feed-choose"},verdict(row,"Вернуть на проверку",null)) : null));
    else group.append(h("button",{...props,type:"button",onclick:()=>row.origin==="ledger"?edit(row):review(row)},label),...nested(row,review));
  }
  if (quiet) body.append(note("Отказы и предложения решения не требуют · "+quiet+". Они в отборе «Отказы и предложения»."));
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

const ZERO="finance.zeroBalances";
const LINK_AGE=3*3600e3; // a direct source is read every hour
const moment=value=>new Date(typeof value==="number"?value*1000:value).valueOf();

/** Only a zero read today through a working source may be hidden. Unknown, failed and outdated ones stay. */
function confirmedZero(value,day,source) {
  const now=Date.now();
  if(value==null||Number(value)!==0||day!==new Date(now).toLocaleDateString("en-CA",{timeZone:"Asia/Ho_Chi_Minh"})) return false;
  return !source.connection||Boolean(source.contact)&&now-moment(source.contact)<LINK_AGE;
}

export function unifiedSources(report,{redraw,stale}) {
  const {days,currencies}=report.balances;
  const time=value=>{
    if(!value)return "не подтверждена";
    const date=new Date(moment(value));
    return Number.isNaN(date.valueOf())?"не подтверждена":date.toLocaleString("ru-RU",{timeZone:"Asia/Ho_Chi_Minh"});
  };
  const showZero=getStored(ZERO,true);
  let zeros=0;
  const rows=report.connections.flatMap(source=>{
    const a=currencies[source.currency]?.accounts.find(x=>x.account===source.account);
    const point=a?.values.findLastIndex((value,i)=>value!=null&&!a.estimated?.[i]&&a.anchors.includes(days[i])) ?? -1;
    const connected=Boolean(source.connection);
    if(!stale&&confirmedZero(a?.values[point],days[point],source)) {
      zeros+=1;
      if(!showZero) return [];
    }
    return h("li",{class:"fin-source-row"},
      h("div",{class:"fin-source-account"},h("strong",{},source.account),
        note(connected?"Прямое подключение · "+source.connection:"По выпискам / Нет подключения")),
      h("div",{class:"fin-source-balance"},
        h("strong",{},point<0?"— "+source.currency:money.format(a.values[point])+" "+source.currency),
        note("Дата баланса: "+(point<0?"не подтверждена":days[point]))),
      note((connected?"Последняя успешная связь: ":"Получение данных: ")+time(source.contact)));
  });
  return h("section",{class:"fin-card fin-ledger","aria-label":"Источники счетов"},
    h("header",{class:"fin-panel-header"},h("h2",{},"Источники счетов"),
      h("label",{class:"fin-zero-toggle"},h("input",{type:"checkbox",checked:showZero,
        onchange:event=>{remember(ZERO,event.target.checked);redraw();}}),"Показывать нулевые балансы")),
    rows.length?h("ul",{class:"fin-source-list bare"},...rows):zeros?null:note("Подтверждённых счетов пока нет."),
    !showZero&&zeros?note("Скрыто счетов с нулём: "+zeros+". Общий итог не меняется."):null,
    coverage(report.coverage));
}

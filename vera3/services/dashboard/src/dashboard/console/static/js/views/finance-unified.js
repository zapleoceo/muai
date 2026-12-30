import { h } from "../dom.js";
import { accountName } from "./finance-chart-kit.js";
import { STATUS, answerable, autoPanel, chooser, hasStatus, spoken, txNotes, unclear } from "./finance-feed.js";

const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const dateHeading = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", year:"numeric", timeZone:"UTC"});
const note = text => h("p", {class:"fin-note"}, text);
const nonMovement = row => row.origin==="candidate" && ["declined","hold","bill","offer"].includes(row.classification);
// The server says which proposals need no decision: a refusal or an advert moved no money.
const settled = row => row.origin==="candidate" && row.needs_review===false && !row.confirmed && row.explained_by!=="owner_rule";
// Confirmed by the owner is not the same as complete: a missing field is a note, not one more question.
const confirmed = row => row.origin==="ledger" ? !unknown(row.payer||"self") && !unknown(row.account_owner||"self") : Boolean(row.confirmed);
const direction = row => nonMovement(row) ? "unknown" : row.origin==="deposit" ? row.poster_direction || "unknown" : row.review==="pending" ? "unknown" : row.origin!=="ledger" && row.classification==="unverified" ? "unknown" :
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
  if (["statement","deposit","feed"].includes(row.origin) || nonMovement(row)) return [];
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

const linkedLabel = pair => pair.counted ? "одна покупка с другой строкой, посчитана один раз" : "уже посчитана в другой строке, в суммы не входит";
const shortDay = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", timeZone:"UTC"});
const other = side => money.format(side.amount)+" "+side.currency+", "+shortDay.format(new Date(side.day+"T12:00:00Z"));

/** Похожие строки с ответом «одна покупка или разные» либо записанная связь, которую можно снять. */
function twinPanel(row, state, {pair, redraw}) {
  const options=row.twins||[], links=row.pair?.links||[];
  if(!links.length&&!options.length) return null;
  const key="pair:"+row.ref, open=state.open===key;
  const error=h("small",{class:"fin-row-warning",role:"alert"});
  const act=(label,two,same,about)=>h("button",{type:"button",class:"plain fin-chip","aria-label":label+": "+about,onclick:async event=>{
    const buttons=event.target.closest(".fin-twins").querySelectorAll("button");
    error.textContent="";buttons.forEach(b=>b.disabled=true);
    try { await pair(row,two,same); }
    catch(err) { buttons.forEach(b=>b.disabled=false);error.textContent=err.message; }
  }},label);
  const line=(side,...buttons)=>h("div",{class:"fin-twin"},h("div",{class:"fin-label"},h("strong",{},other(side)),
    h("small",{},[side.title,side.account&&accountName(side.account),side.source].filter(Boolean).join(" · "))),
    h("div",{class:"fin-feed-choose"},...buttons));
  const who=link=>link.by==="owner"?"Подтвердили вы":link.by==="bank"?link.basis:"Подтвердил агент: "+link.basis;
  const ask=options.length>1?"Та же покупка? Вариантов: "+options.length:"Та же покупка?";
  return h("div",{class:"fin-explain"},
    h("button",{type:"button",class:"ghost","aria-expanded":String(open),"data-key":key,onclick:()=>{state.open=open?"":key;redraw();}},
      !links.length?ask:options.length?"Связано · похожа ещё одна строка":links.length>1?"Связанные строки: "+links.length:"Связанная строка"),
    open?h("div",{class:"fin-twins"},...links.flatMap(link=>[note(who(link)+"."),line(link,act("Снять связь",link.ref,link.by==="bank"?false:null,other(link)))]),
      options.length>1?note("Подходит несколько операций. Выберите ту же покупку или отметьте разные."):null,
      ...options.map(side=>line(side,act("Это одна покупка",side.ref,true,other(side)),act("Это разные покупки",side.ref,false,other(side)))),error):null);
}

function evidenceLabel(row) {
  if(row.origin==="deposit") return row.note;
  if(row.origin==="feed") return "Операция по счёту, в журнале её нет";
  if(row.origin==="statement") {
    if(row.status==="hold") return "Удержание из выписки";
    if(row.status==="transfer_hint") return "Выписка · возможный перевод";
    if(row.pair) return "Выписка · "+linkedLabel(row.pair);
    if(row.conflict) return "Выписка · связанная запись журнала расходится с ней, сверьте";
    return row.twin==="maybe" ? "Выписка · возможно, те же деньги, что в журнале, посчитаны обе строки" : "Только выписка";
  }
  if(nonMovement(row)) return {declined:"Отклонено · деньги не списаны",hold:"Удержание · списание не подтверждено",bill:"Счёт к оплате · не расход",offer:"Предложение или условие · не операция"}[row.classification];
  if(row.possible_duplicate) return "Возможный повтор";
  if(row.origin==="candidate"&&row.preview?.startsWith("Из цитаты")) return "Из цитаты · требует подтверждения";
  if(direction(row)==="unknown") return "Направление не подтверждено";
  if(row.explained_by==="owner_rule") return ["Разобрано по правилу",row.explanation].filter(Boolean).join(" · ");
  if(row.confirmed) return ["Подтверждено вами",row.explanation].filter(Boolean).join(" · ");
  if(row.origin==="candidate") return "Требует подтверждения";
  if(row.pair) return "В журнале · "+linkedLabel(row.pair);
  if(row.conflict) return "В журнале · связана с операцией банка, но данные расходятся, сверьте";
  if(row.copy) return "В журнале · ещё одна запись той же операции банка, в суммы не входит";
  if(row.twin==="maybe") return "В журнале · возможно, та же покупка записана ещё раз, посчитаны обе строки";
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

/** Строка истории. Та же строка стоит в очереди «На разбор» и в дне календаря, с теми же действиями. */
export function historyRow(row, actions, state) {
  const {edit, review, redraw, decide, classify, auto}=actions;
  const verdict=(label,mine)=>h("button",{type:"button",class:"plain",onclick:async event=>{
    event.target.disabled=true;
    try { await decide(row,mine); }
    catch(err) { event.target.disabled=false;event.target.parentElement.append(h("small",{class:"fin-row-warning"},err.message)); }
  }},label);
  const type=direction(row);
  const sign=row.origin==="deposit" ? row.sign&&row.sign+" " : type==="income" ? "+ " : type==="expense" ? "− " : "";
  const missing=missingFields(row);
  const account=[row.account,row.target].filter(Boolean).map(accountName).join(" → ");
  const amount=row.amount&&row.currency ? sign+money.format(row.amount)+" "+row.currency : "Сумма не указана";
  const label=h("div",{class:"fin-line"},
    h("div",{class:"fin-label"},h("strong",{},row.title),h("small",{},[row.category,account,row.account_source||row.source].filter(Boolean).join(" · ")),
      h("small",{},evidenceLabel(row)+(row.outside_owner||row.account_owner==="other" ? " · Другой владелец" : "")),
      row.evidence?.length>1?h("small",{},"Подтверждений · "+row.evidence.length):null,...txNotes(row),
      missing.length>0?confirmed(row)?h("small",{},"Назначение неполное: "+missing.join(", ")):
        h("small",{class:"fin-row-warning"},"Уточнить: "+missing.join(", ")):null),
    h("div",{class:"fin-value"},amount));
  const props={class:"fin-entry","data-key":row.id,"data-kind":type,"data-direction":type,"data-linked":row.pair&&!row.pair.counted?"":null};
  const twins=twinPanel(row,state,actions);
  const key=row.id+"/"+row.movement_day, open=state.open===key;
  const explain=answerable(row) ? h("div",{class:"fin-explain"},
    h("button",{type:"button",class:"ghost","aria-expanded":String(open),"data-key":"explain:"+key,
      onclick:()=>{state.open=open?"":key;redraw();}},unclear(row)?"Разобрать":"Объяснить"),
    open?chooser((text,future)=>classify(row,text,future),row):null) : null;
  const undo=autoPanel(row,auto);
  if (["statement","feed"].includes(row.origin)) return [h("details",props,h("summary",{},label),
    note(row.origin==="feed" ? `Операция по счёту, в журнале её нет. ${account}, ${row.movement_day}, ${amount}.` :
      `Источник: выписка ${row.account_source || "банка"}. ${account}, ${row.movement_day}, ${amount}.`),
    undo,unclear(row)?null:explain),unclear(row)?explain:null,twins].filter(Boolean);
  if (row.origin==="deposit") return [h("div",props,label,
    CHOICES[row.review] ? h("div",{class:"fin-feed-choose"},...CHOICES[row.review].map(([label,mine])=>verdict(label,mine))) :
    row.review==="decided" ? h("div",{class:"fin-feed-choose"},verdict("Вернуть на проверку",null)) : null)];
  return [h("button",{...props,type:"button",onclick:()=>row.origin==="ledger"?edit(row):review(row)},label),undo,explain,twins,...nested(row,review)].filter(Boolean);
}

const words=row=>[row.title,row.account,row.target,row.source,row.account_source,row.category,row.amount,row.currency,row.explanation,...spoken(row)]
  .filter(Boolean).join(" ").toLocaleLowerCase("ru-RU");

/** Есть ли отбор, который должен смотреть во все операции, а не только в загруженные. */
export const narrowed=state=>Boolean(state.search||state.account||state.direction||state.status);

export function unifiedHistory(report, state, actions) {
  const {redraw, loadOlder}=actions;
  const body=h("div",{class:"fin-results"});
  const items=report.items;
  const pick=(name,value)=>{state[name]=value;state.visible=50;redraw();};
  const accounts=select("Счёт", [["","Все счета"],...accountChoices(report.account_options||[])],state.account,value=>pick("account",value));
  const movement=select("Направление",[["","Все операции"],["income","Доход"],["expense","Расход"],
    ["transfer","Перевод"],["deposit","С депозита"],["unknown","Не подтверждено"],["settled","Отказы и предложения"]],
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
    &&(!explained||hasStatus(row,state.status))&&(!sought||words(row).includes(sought)));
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

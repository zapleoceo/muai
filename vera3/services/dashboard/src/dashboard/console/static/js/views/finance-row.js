/**
 * Строка операции. Первая строка — название и сумма, вторая — счёт и категория. Метка стоит только там, где нужен
 * ответ владельца; источник, журнал, объяснение и редкие действия раскрываются по нажатию.
 * Цвет суммы: расход красный, доход зелёный, белый только у перевода между своими счетами с обеими сторонами.
 * Та же строка стоит в истории, в очереди «На разбор» и в дне календаря.
 */
import { h } from "../dom.js";
import { accountName } from "./finance-chart-kit.js";
import { answerable, autoPanel, chooser, txNotes, unclear } from "./finance-feed.js";

const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const shortDay = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"long", timeZone:"UTC"});
const dayOf = iso => shortDay.format(new Date(iso+"T12:00:00Z"));
const note = text => h("p", {class:"fin-note"}, text);
const sum = (amount, currency) => money.format(amount)+" "+currency;
const unknown = value => !value || value==="unknown";
const STILL = {declined:"Отклонено, деньги не списаны", hold:"Удержание, списание не подтверждено", bill:"Счёт к оплате, не расход",
  offer:"Предложение или условие, не операция"};
const nonMovement = row => row.origin==="candidate" && Object.keys(STILL).includes(row.classification);
/** Отказ или предложение: денег не двигали, решения не требуют. Так же решает сервер (`review_queue.settled`). */
export const settled = row => row.origin==="candidate" && row.needs_review===false && !row.confirmed && row.explained_by!=="owner_rule";
// A record of the journal is counted even when incomplete: a missing field is a note, not one more question.
const confirmed = row => row.origin==="ledger" || Boolean(row.confirmed);

/** Что это за движение: income, expense, transfer или unknown. По нему работает отбор и ставится знак. */
export const direction = row => nonMovement(row) || row.status==="hold" ? "unknown" : row.origin==="deposit" ? row.poster_direction || "unknown" :
  row.review==="pending" || row.origin!=="ledger" && row.classification==="unverified" ? "unknown" :
  ["income","refund","receivable"].includes(row.kind) ? "income" :
  ["expense","bill","payable"].includes(row.kind) ? "expense" : row.kind==="transfer" ? "transfer" : "unknown";

/** Счета строки: у перевода откуда и куда. Без второй стороны перевод не парный. */
function route(row, type) {
  const names = type!=="transfer" ? [row.account,row.target] : row.origin!=="deposit" ? [row.account,row.target] :
    row.sign==="+" ? [row.counterpart,row.account] : [row.account,row.counterpart];
  const known = names.filter(Boolean).map(accountName);
  return {names:known, paired:type==="transfer" && known.length===2};
}

function missingFields(row, type) {
  if (["statement","deposit","feed"].includes(row.origin) || nonMovement(row)) return [];
  const missing=[];
  if (type==="unknown") missing.push("направление");
  if (!row.amount) missing.push("сумма");
  if (!row.currency) missing.push("валюта");
  if (!row.account) missing.push("счёт");
  if (row.origin==="candidate" && unknown(row.payer)) missing.push("плательщик");
  if (row.origin==="candidate" && unknown(row.account_owner)) missing.push("владелец счёта");
  return missing;
}

/** Почему строка не обычный расход или доход. Коротко, во второй строке. */
function standing(row, type) {
  const foreign = row.outside_owner || row.account_owner==="other" ? "Другой владелец" : "";
  const own = nonMovement(row) ? STILL[row.classification] : row.status==="hold" ? STILL.hold :
    row.origin==="deposit" ? (type==="transfer" || row.status==="spent" || row.review==="pending" ? "" : row.note) :
    row.pair && !row.pair.counted ? "уже посчитана в другой строке" : row.copy ? "повтор записи, в суммы не входит" :
    row.kind==="refund" ? "Возврат" : "";
  return [own, foreign].filter(Boolean).join(" · ");
}

/** Что владелец должен сделать. Пусто — строка в порядке. */
function attention(row, type, missing, paired) {
  const found=[];
  if (row.asks==="account") found.push("Это ваш счёт?");
  if (row.origin==="deposit") {
    if (row.review==="pending") found.push("Нужно подтвердить");
    else if (type==="transfer" && !paired) found.push("Вторая сторона перевода не найдена");
  } else if (row.status==="transfer_hint") found.push("Похоже на перевод, вторая сторона не найдена: пока считается "+(type==="income" ? "доходом" : "расходом"));
  else if (!nonMovement(row) && !settled(row)) {
    if (row.conflict) found.push("Данные расходятся с банком, сверьте");
    if (row.possible_duplicate) found.push("Возможный повтор");
    if (row.origin==="candidate" && !row.confirmed && row.explained_by!=="owner_rule")
      found.push(row.preview?.startsWith("Из цитаты") ? "Из цитаты, требует подтверждения" : "Требует подтверждения");
  }
  if (missing.length && !confirmed(row)) found.push("Уточнить: "+missing.join(", "));
  return found.join(" · ");
}

const linkedLabel = pair => pair.counted ? "одна покупка с другой строкой, посчитана один раз" : "уже посчитана в другой строке, в суммы не входит";

/** Где лежит запись и кто её подтвердил. `shown` — что строка уже сказала сама. */
function journal(row, shown) {
  if (row.origin==="deposit") return [!shown.includes(row.note) && row.note, row.funded && "Списание со счёта: "+row.funded.title+", "+dayOf(row.funded.day)];
  if (row.origin==="feed") return ["Операция по счёту, в журнале её нет"];
  const linked = [row.pair && linkedLabel(row.pair), row.conflict && "данные записи и банка расходятся",
    row.copy && "ещё одна запись той же операции банка", row.twin==="maybe" && "возможно, те же деньги записаны ещё раз, посчитаны обе строки"];
  const head = row.origin==="statement" ? "Источник: выписка "+(row.account_source || "банка") :
    row.explained_by==="owner_rule" ? "Разобрано по вашему правилу" : row.confirmed ? "Подтверждено вами" :
    row.origin==="candidate" ? "Из письма, в журнал не записано" : row.statement_verified ? "В журнале, сверено с выпиской" : "В журнале";
  const source = row.origin!=="statement" && (row.account_source || row.source);
  return [[head, ...linked].filter(Boolean).join(" · "), source && "Источник: "+source];
}

const other = side => sum(side.amount, side.currency)+", "+dayOf(side.day);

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
  const pending=row.pair_review?.decision==="agent_pending", confirmedEvidence=row.pair_review?.decision==="confirmed";
  const ask=pending?"Финансист проверяет первоисточники":confirmedEvidence?"Связь проверена, обновляем очередь":
    options.length>1?"Та же покупка? Вариантов: "+options.length:"Та же покупка?";
  return h("div",{class:"fin-explain"},
    h("button",{type:"button",class:"ghost","aria-expanded":String(open),"data-key":key,onclick:()=>{state.open=open?"":key;redraw();}},
      !links.length?ask:options.length?"Связано · похожа ещё одна строка":links.length>1?"Связанные строки: "+links.length:"Связанная строка"),
    open?h("div",{class:"fin-twins"},...links.flatMap(link=>[note(who(link)+"."),line(link,act("Снять связь",link.ref,link.by==="bank"?false:null,other(link)))]),
      pending?note("Идёт сверка. Можно ответить вручную, если вы уверены."):
        row.pair_review?.decision==="owner"&&row.pair_review.basis?note(row.pair_review.basis):
        options.length>1?note("Подходит несколько операций. Выберите ту же покупку или отметьте разные."):null,
      ...options.map(side=>line(side,act("Это одна покупка",side.ref,true,other(side)),act("Это разные покупки",side.ref,false,other(side)))),error):null);
}

/** Every other amount of the same letter: nothing is dropped, any of them can become its own operation. */
export function nested(row, open) {
  const same=r=>r.currency===row.currency&&Number(r.amount)===Number(row.amount)&&r.id!==row.id;
  const list=(title,rows)=>rows.length>0&&h("details",{class:"fin-nested","data-key":title+row.id},
    h("summary",{},title+" · "+rows.length),
    ...rows.map(r=>h("button",{type:"button",class:"plain","data-key":"nested:"+r.id,
      "aria-label":"Отдельной операцией · "+sum(r.amount,r.currency),onclick:()=>open(r)},
      h("span",{},sum(r.amount,r.currency)+(r.day!==row.day?" · "+r.day:"")),h("small",{},"Отдельной операцией ›"))));
  const others=row.others||[];
  return [list("Другие суммы в письме",others.filter(r=>!same(r))),list("Копии",others.filter(same))].filter(Boolean);
}

// What the owner can answer about a café operation: a question, a correction of the rule, or taking that correction back.
const ACCOUNT = [["Мой счёт",true],["Не мой",false]];
const CHOICES = {pending:[["Моя операция",true],["Не моя",false]], auto:[["Не моя",false]], rejected:[["Всё-таки моя",null]],
  decided:[["Вернуть на проверку",null]]};

function amountOf(row, type) {
  if (!row.amount || !row.currency) return "Сумма не указана";
  const sign = row.origin==="deposit" ? row.sign : type==="income" ? "+" : type==="expense" ? "−" : "";
  return (sign ? sign+" " : "")+sum(row.amount,row.currency);
}

/** Строка истории: `.fin-entry` с раскрывающимися подробностями и действиями, которые ждут владельца. */
export function historyRow(row, actions, state) {
  const {edit, review, redraw, decide, classify, auto}=actions;
  const type=direction(row), missing=missingFields(row,type), {names, paired}=route(row,type);
  const counted = !(row.pair && !row.pair.counted) && !row.copy;
  const tone = !counted ? "none" : type==="transfer" ? (paired ? "transfer" : "none") : type==="unknown" ? "none" : type;
  const ask=attention(row,type,missing,paired);
  const warning=ask ? h("small",{class:"fin-row-warning"},ask) : null;
  const sub=account=>h("small",{},[account,row.category,standing(row,type)].filter(Boolean).join(" · "));
  const line=(value,...text)=>h("div",{class:"fin-line"},h("div",{class:"fin-label"},...text),h("div",{class:"fin-value"},value));
  // Перевод между своими счетами — две строки рядом: минус со счёта списания и плюс на счёт зачисления.
  const label=paired ? h("div",{class:"fin-pair-lines"},
    line("− "+sum(row.amount,row.currency),h("strong",{},row.title),sub(names[0])),
    line("+ "+sum(row.target_amount||row.amount,row.target_currency||row.currency),h("small",{},names[1]),warning)) :
    line(amountOf(row,type),h("strong",{},row.title),sub(names.join(" → ")),warning);
  const verdict=(text,mine,purpose)=>h("button",{type:"button",class:"plain",onclick:async event=>{
    event.target.disabled=true;
    try { await decide(row,mine,purpose); }
    catch(err) { event.target.disabled=false;event.target.parentElement.append(h("small",{class:"fin-row-warning"},err.message)); }
  }},text);
  const key=row.id+"/"+row.movement_day, open=state.open===key;
  const explain=answerable(row) ? h("div",{class:"fin-explain"},
    h("button",{type:"button",class:"ghost","aria-expanded":String(open),"data-key":"explain:"+key,
      onclick:()=>{state.open=open?"":key;redraw();}},unclear(row)?"Разобрать":"Объяснить"),
    open?chooser((text,future)=>classify(row,text,future),row):null) : null;
  const twins=twinPanel(row,state,actions);
  const ownAnswers=row.reimbursement_available ? (CHOICES[row.review] || []).filter(([,mine])=>mine!==true).concat(
    [["Из своих денег",true,"own_transfer"],["Внешнее возмещение расходов",true,"external_reimbursement"]]) : CHOICES[row.review];
  const purposeChoice=row.dividend_confirmation_available ? h("details",{class:"fin-purpose-confirm"},
    h("summary",{},"Уточнить назначение выплаты")) : null;
  if (purposeChoice) {
    const body=h("div",{class:"fin-feed-choose"});
    purposeChoice.append(body);
    // Ownership is not purpose evidence. Do not label an unresolved payment
    // as a dividend until the owner intentionally opens the separate choice.
    purposeChoice.ontoggle=()=>body.replaceChildren(...(purposeChoice.open ?
      [verdict("Подтвердить: дивиденды для прогноза",true,"dividend")] : []));
  }
  const answers=row.asks==="account" ? ACCOUNT : row.owner_answer ? [["Отменить ответ о счёте",null]] :
    row.origin==="deposit" ? ownAnswers : null;
  const choices=answers ? h("div",{class:"fin-feed-choose"},...answers.map(([text,mine,purpose])=>verdict(text,mine,purpose))) : null;
  const form=row.origin==="ledger" ? h("button",{type:"button",class:"ghost",onclick:()=>edit(row)},"Изменить запись") :
    row.origin==="candidate" ? h("button",{type:"button",class:"ghost",onclick:()=>review(row)},"Подтвердить или исправить") : null;
  // На виду остаётся только то, что ждёт ответа; остальное лежит в подробностях.
  const waits=[[form, Boolean(ask) && row.origin!=="deposit" && !row.asks], [choices, row.review==="pending" || row.asks==="account"], [explain, unclear(row)],
    [twins, Boolean(row.twins?.length) || state.open==="pair:"+row.ref]];
  const facts=[...journal(row,[standing(row,type),ask]), row.explanation && "Объяснение: "+row.explanation,
    row.evidence?.length>1 && "Подтверждений · "+row.evidence.length].filter(Boolean).map(text=>h("small",{},text));
  const detail=h("div",{class:"fin-detail"},...facts,...txNotes(row,row.explanation),
    missing.length && confirmed(row) ? h("small",{},"Назначение неполное: "+missing.join(", ")) : null,
    ...waits.filter(([node,shown])=>node&&!shown).map(([node])=>node),purposeChoice,autoPanel(row,auto),
    ...(row.origin==="ledger"||row.origin==="candidate" ? nested(row,review) : []));
  return [h("div",{class:"fin-entry","data-key":row.id,"data-kind":type,"data-direction":type,"data-tone":tone,
    "data-attention":ask ? "" : null},
    h("details",{class:"fin-more"},h("summary",{},label),detail),
    ...waits.filter(([node,shown])=>node&&shown).map(([node])=>node))];
}

/** Слова строки для поиска. `spoken` — получатель, описание и объяснение из ленты. */
export const words = (row, spoken) => [row.title,row.account,row.target,row.counterpart,row.source,row.account_source,row.category,row.amount,
  row.currency,row.explanation,row.note,...spoken].filter(Boolean).join(" ").toLocaleLowerCase("ru-RU");

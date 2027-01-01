/** Форма записи ручного журнала: новая запись, правка, сверка предложения и сверка с первоисточником. */
import { h } from "../dom.js";
import { CURRENCY_FIELD } from "./finance-chart-kit.js";
import { entryPayload, number } from "./finance-figures.js";
import { finance } from "./finance-request.js";
import { btn, choose, div, note, pair, title } from "./finance-ui.js";
import { date, kinds, parties, plans, stopped } from "./finance-words.js";

function evidence(record) {
  const result=div("block");
  const sources=record.evidence || [record.id];
  const show=btn(sources.length>1 ? "Сверить источники · "+sources.length : "Сверить первоисточник",async ()=>{
    show.disabled=true;
    result.replaceChildren();
    for(const id of sources) {
      try {
        const r=await finance("/evidence/"+encodeURIComponent(id));
        result.append(note(r.source+" · "+r.preview),h("p",{},r.excerpt));
      } catch(err) { result.append(note(err.message)); }
    }
    show.disabled=false;
  },"ghost");
  return div("block",show,result);
}

/** `save(id, payload)` пишет запись, `back` возвращает к экрану, `undo(record)` отменяет последнюю правку. */
export function editor(record, draft, data, save, back, undo) {
  const input = (value, attrs={}) => h("input", {type:"text", value:value||"",maxLength:100,...attrs});
  const amount = input(record.amount, {required:true,inputMode:"decimal",placeholder:"0,00"});
  const targetAmount = input(record.target_amount,{inputMode:"decimal",placeholder:"Сумма зачисления"});
  const currency = val => input(val, {...CURRENCY_FIELD,placeholder:"USD"});
  const cur = currency(record.currency), toCur = currency(record.target_currency);
  cur.required = true;
  const unclear = record.kind==="unknown";
  const kind = choose(unclear ? {"":"Выберите направление",...kinds} : kinds,
    unclear ? "" : record.kind,{"aria-label":"Тип",required:true});
  const name = input(record.title,{required:true,maxLength:160,placeholder:"На что или от кого"});
  if (unclear) kind.addEventListener("change",()=>{
    if (name.value===record.title) name.value="";
  });
  const day = input(record.day,{type:"date",required:true});
  const account = input(record.account,{placeholder:"Название без номера карты"});
  const target = input(record.target);
  const category = input(record.category,{placeholder:"Например, дом"});
  const settled = input(record.settled,{type:"date",max:data.today});
  const payer=choose(parties,record.payer||(draft?"unknown":"self"),{"aria-label":"Плательщик"});
  const owner=choose(parties,record.account_owner||(draft?"unknown":"self"),{"aria-label":"Владелец счёта"});
  const repeat=choose({once:"Один раз",monthly:"Ежемесячно"},record.repeat||"once",{"aria-label":"Повтор"});
  const separate=h("input",{type:"checkbox"});
  const recipient=input("",{minLength:4,maxLength:64,placeholder:"Ваш условный код, без реквизитов"});
  const removeLink=h("input",{type:"checkbox"});
  const field = (label, el) => h("label",{},h("span",{},label),el);
  const destination = div("fields",field("На счёт",target),field("Валюта зачисления",toCur),
    field("Зачислено при обмене",targetAmount));
  const people=div("fields",field("Плательщик",payer),field("Владелец счёта",owner));
  const repeatField=field("Повтор",repeat);
  const excluded=div("warning","Запись с другим участником не изменит личный баланс.");
  const paid = field("Дата погашения · пусто, если ожидается",settled);
  const categoryField = field("Категория",category), accountField=field("Счёт",account);
  const dateField = field("Дата",day);
  const status = div("warning");
  status.setAttribute("role","alert");
  function mode() {
    if(record.rule && category.value===record.rule.category &&
        (kind.value!==record.kind||owner.value!=="self"||payer.value!=="self")) category.value="";
    people.hidden=kind.value==="budget";
    excluded.hidden=people.hidden || (payer.value!=="other" && owner.value!=="other");
    repeatField.hidden=kind.value!=="bill";
    if(record.series_start){
      day.readOnly=true;
      repeat.disabled=kind.disabled=true;
    }
    destination.hidden = kind.value !== "transfer";
    paid.hidden = !plans.includes(kind.value);
    accountField.hidden = kind.value === "budget";
    categoryField.hidden = ["opening","transfer"].includes(kind.value);
    categoryField.firstChild.textContent = kind.value === "budget" ? "Категория · пусто для общего лимита" : "Категория";
    dateField.firstChild.textContent = !paid.hidden ? "Срок" : "Дата";
    day.max = !paid.hidden || kind.value==="budget" ? "" : data.today;
    account.required = ["opening","transfer"].includes(kind.value);
    target.required = !destination.hidden;
  }
  kind.onchange=payer.onchange=owner.onchange=mode;
  mode();
  const sourceDetail = [record.source || record.account_source, record.preview].filter(Boolean).join(" · ");
  const movementFields = [field("Тип",kind),dateField,field("Сумма",amount),field("Валюта",cur),accountField,categoryField];
  const knownFields = draft ? movementFields.filter((_,i)=>[
    !unclear, Boolean(record.day && record.account_source==="Bybit"), Boolean(record.amount), Boolean(record.currency),
    Boolean(record.account && record.account_id), Boolean(record.category),
  ][i]) : [];
  const knownPeople = draft && [record.payer,record.account_owner].every(value=>value && value!=="unknown");
  const knownDetail = draft && (knownFields.length || knownPeople) ? h("details",{},
    h("summary",{},"Данные из источника"),div("fields",...knownFields),knownPeople?people:null) : null;
  const submit = h("button",{type:"submit",class:"primary"},draft ? "Подтвердить запись" :
    record.archived ? "Вернуть из архива" : "Сохранить");
  const archive = btn(draft ? "Не учитывать" : "В архив", () => send(true,true), "ghost");
  const form = h("form",{class:"fin-form",autocomplete:"off"},
    pair(title(draft ? "Проверить запись" : record.rev ? "Изменить запись" : "Новая запись"),btn("Отмена",back,"ghost")),
    draft && sourceDetail && note(sourceDetail),
    draft && record.reason && div("warning",record.reason),
    record.rule && note("Подсказка правила · "+record.rule.name+" → "+record.rule.category),
    record.applied_rule && note("Применено правило · "+record.applied_rule),
    (record.id.startsWith("evt-") || record.id.startsWith("bybit-") || record.id.startsWith("pay-")) && evidence(record),
    record.id.startsWith("evt-") && h("details",{},h("summary",{},"Уточнить получателя"),
      note("Если в источнике нет кода магазина, укажите один и тот же условный код для его операций на этом счёте. Не вводите номера карт или личные данные."),
      field("Подтверждённый код получателя",recipient),
      record.verified_recipient && field("Отвязать условный код",removeLink)),
    record.series_start && note("Серия с "+date(record.series_start)+". Дата погашения относится к выбранному сроку. Остальные изменения затронут всю серию."),
    record.monthly_hint && note("Похоже на ежемесячный платёж. Проверьте периодичность."),
    draft && note("Дата сообщения может отличаться от даты операции. Проверьте сумму и направление."),
    draft && record.possible_duplicate && div("warning","Есть такая же сумма в этот день. Проверьте возможный повтор."),
    field("Название",name),div("fields",...movementFields.filter(field=>!knownFields.includes(field))),
    knownPeople?null:people,knownDetail,excluded,destination,repeatField,paid,
    draft && record.possible_duplicate && field("Подтверждаю отдельную операцию", separate),status,
    div("actions",!stopped(record) && submit,(record.rev || draft) && !record.archived ? archive : null),
    record.can_undo && btn("Отменить последнее изменение",async ()=>{
      try { await undo(record); } catch(err) { status.textContent=err.message; }
    },"ghost"),
    note("Изменится только журнал Веры. Перевод денег или оплата не выполняются."));
  async function send(archived,original=false) {
    if(draft&&!archived&&record.possible_duplicate&&!separate.checked){
      status.textContent="Сверьте совпадение и отметьте отдельную операцию либо выберите «Не учитывать».";
      return;
    }
    const transfer = kind.value==="transfer";
    const data = entryPayload(record, {
      fields:{kind:kind.value,title:name.value.trim(),amount:number(amount.value),currency:cur.value.toUpperCase(),
        day:day.value,account:accountField.hidden ? "" : account.value.trim(),
        category:categoryField.hidden ? "" : category.value.trim(),settled:paid.hidden ? null : settled.value || null,
        target:transfer ? target.value.trim() : "",target_currency:transfer ? toCur.value.toUpperCase() || null : null,
        target_amount:transfer ? number(targetAmount.value) || null : null},
      monthly:kind.value==="bill" && repeat.value==="monthly",
      payer:people.hidden ? "self" : payer.value, owner:people.hidden ? "self" : owner.value,
      separate:separate.checked, recipient:recipient.value.trim(), unlink:removeLink.checked,
    }, original);
    submit.disabled=archive.disabled=true;
    status.textContent="";
    try {
      await save(record.id,{...data,archived,rev:record.rev||0});
    } catch(err) { status.textContent=err.message; }
    finally { submit.disabled=archive.disabled=false; }
  }
  form.onsubmit = ev=>{ev.preventDefault();send(false);};
  return form;
}

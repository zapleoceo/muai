/** Формы экрана «Обязательства»: общий каркас и «Новое обязательство» (F7). План строит сервер, здесь — ввод и подсказка. */
import { h } from "../dom.js";

const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
export const money = (amount, currency) => amount == null ? "сумма не указана" : digits.format(amount) + " " + currency;
const kinds = [["debt","Долг"], ["subscription","Подписка"], ["bill","Счёт"], ["salary","Зарплата"], ["project","Проект"],
  ["compensation","Компенсация"], ["other","Другое"]];

export function field(label, input) {
  return h("label", {}, h("span", {}, label), input);
}

export function form(fields, save, cancel) {
  const error = h("div", {class:"fin-warning", role:"alert"});
  error.hidden = true;
  const submit = h("button", {type:"submit", class:"primary"}, "Сохранить");
  const node = h("form", {class:"fin-form"}, ...fields.map(item => Array.isArray(item) ? field(...item) : item), error,
    h("div", {class:"fin-actions"}, submit, h("button", {type:"button", class:"ghost", onclick:cancel}, "Отмена")));
  node.onsubmit = async ev => {
    ev.preventDefault();
    submit.disabled = true;
    error.hidden = true;
    try { await save(); }
    catch (err) { error.textContent = err.message; error.hidden = false; }
    finally { submit.disabled = false; }
  };
  return node;
}

const text = input => input.value.replace(/\s/g, "").replace(",", ".");
const isSum = value => /^\d+(\.\d{1,8})?$/.test(value);
const round = value => Number(value.toFixed(8));
const monthIndex = value => Number(value.slice(0, 4)) * 12 + Number(value.slice(5, 7));

/** Подсказка до сохранения: сколько будет платежей. Последний — остаток, как в plan_rules на сервере. */
function forecast(left, amount, start, until, currency) {
  if (!isSum(amount) || !Number(amount)) return "";
  const months = start && until ? monthIndex(until) - monthIndex(start) + 1 : Infinity;
  if (months < 1) return "";
  if (!isSum(left)) return months === Infinity ? "Платежи без конца: общая сумма не указана." : "Платежей: " + months + ".";
  const total = Number(left), one = Number(amount), need = Math.ceil(round(total / one));
  if (!need) return "Всё уже выплачено, платежей не будет.";
  if (months < need) return "Платежей: " + months + ". Не хватит на весь остаток: " + money(round(total - months * one), currency) + ".";
  return "Платежей: " + need + ", последний — " + money(round(total - (need - 1) * one), currency) + ".";
}

export function newObligationForm({finance, done, cancel, accounts = []}) {
  // Один ключ на открытую форму: повторное нажатие или повтор после сбоя сети не создаст вторую запись.
  const key = "owner:" + (globalThis.crypto?.randomUUID?.() || Date.now().toString(36) + Math.random().toString(36).slice(2));
  const select = (label, options) => h("select", {"aria-label":label}, ...options.map(([value, name]) => h("option", {value}, name)));
  const sum = placeholder => h("input", {inputMode:"decimal", autocomplete:"off", placeholder});
  const who = select("Кто кому", [["i_owe","Я должен"], ["owed_to_me","Мне должны"]]);
  const kind = select("Вид", kinds);
  const name = h("input", {maxLength:160, required:true, placeholder:"Например, долг другу"});
  const total = sum("0"), rest = sum("если часть уже отдали"), part = sum("0");
  const currency = h("input", {value:"USD", maxLength:8, required:true, autocapitalize:"characters"});
  const account = h("select", {"aria-label":"Счёт прогноза"});
  const estimate = h("input", {type:"checkbox"});
  const day = h("input", {type:"date"});
  const monthly = h("input", {type:"checkbox"});
  const until = h("input", {type:"month", placeholder:"ГГГГ-ММ", pattern:"\\d{4}-(0[1-9]|1[0-2])"});
  const terms = h("textarea", {placeholder:"Как договорились"});
  const event = h("input", {inputMode:"numeric", autocomplete:"off", placeholder:"необязательно"});
  const dayField = field("Когда платить", day);
  const partField = field("Платёж в месяц", part), untilField = field("Последний месяц, если есть", until);
  const hint = h("p", {class:"fin-note", role:"status"});
  const code = () => currency.value.trim().toUpperCase();

  function refresh() {
    partField.hidden = untilField.hidden = !monthly.checked;
    const previous = account.value;
    const choices = accounts.filter(a=>a.owner==="self" && a.currency===code());
    account.replaceChildren(h("option",{value:""},"Не определён"), ...choices.map(a=>
      h("option",{value:a.id,selected:a.id===previous},a.name+" · "+a.source)));
    account.value = choices.some(a=>a.id===previous) ? previous : "";
    dayField.firstChild.textContent = monthly.checked ? "Первый платёж" : "Когда платить";
    hint.textContent = monthly.checked ? forecast(text(rest) || text(total), text(part), day.value, until.value, code()) : "";
    hint.hidden = !hint.textContent;
  }

  function schedule(amount, left) {
    if (!monthly.checked) {
      return day.value ? {period:"once", due_on:day.value, ...(amount ? {amount:left || amount} : {})} : null;
    }
    // Долг без общей суммы стал бы бесконечным: план останавливает только остаток.
    if (kind.value === "debt" && !amount) throw new Error("Для долга укажите всю сумму. Платёж в месяц — отдельное поле.");
    if (!Number(text(part)) || !day.value) throw new Error("Укажите платёж в месяц и дату первого платежа.");
    const start = day.value.slice(0, 7);
    if (until.value && until.value < start) throw new Error("Последний месяц раньше первого платежа.");
    return {period:"monthly", day:Number(day.value.slice(8)), start, ...(until.value ? {until:until.value} : {}), amount:text(part)};
  }

  async function save() {
    const amount = text(total), left = text(rest), events = event.value.split(/[\s,;]+/).filter(Boolean);
    for (const value of [amount, left, monthly.checked ? text(part) : ""]) {
      if (value && !isSum(value)) throw new Error("Сумма — это число, например 120 или 99,50.");
    }
    if (left && !amount) throw new Error("Чтобы указать, сколько осталось, укажите и сумму.");
    if (left && Number(left) > Number(amount)) throw new Error("Осталось не может быть больше суммы.");
    if (!events.every(value => /^\d{1,15}$/.test(value))) throw new Error("Номер события — только цифры.");
    const body = {direction:who.value, kind:kind.value, title:name.value.trim(), currency:code(), origin_ref:key};
    const plan = schedule(amount, left);
    if (terms.value.trim()) body.terms = terms.value.trim();
    if (amount) body.total_amount = amount;
    if (left) body.remaining_amount = left;
    if (plan) {
      if (account.value) plan.account_id = account.value;
      if (estimate.checked) plan.estimate = true;
      body.schedule = plan;
    }
    if (events.length) body.event_ids = events.map(Number);
    await finance("/obligations", body);
    await done();
  }

  const node = form([["Кто кому", who], ["Вид", kind], ["Название", name], ["Сумма", total], ["Осталось", rest],
    ["Валюта", currency], ["Счёт прогноза", account], ["Сумма ориентировочная", estimate], ["Каждый месяц", monthly], partField, dayField, untilField, hint, ["Условия", terms],
    ["Номер события-основания", event], h("p",{class:"fin-note"},"Укажите подтверждённые условия и дату следующего платежа. Неизвестный счёт не подставляется в баланс.")], save, cancel);
  node.addEventListener("input", refresh);
  node.addEventListener("change", refresh);
  refresh();
  return node;
}

/** «Я должен», «Мне должны» и лента платежей (F7). Данные — из таблиц обязательств; правка владельца сразу в API. */
import { h } from "../dom.js";

const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const money = (amount, currency) => amount == null ? "сумма не указана" : digits.format(amount) + " " + currency;
const date = value => value.split("-").reverse().join(".");
const div = (cls, ...items) => h("div", {class:"fin-" + cls}, ...items);
const title = text => h("h2", {}, text);
const note = text => h("p", {class:"fin-note"}, text);
const pair = (left, right) => div("pair", left, right);
const button = (label, onclick, cls = "ghost", attrs = {}) => h("button", {type:"button", onclick, class:cls, ...attrs}, label);
const statuses = {planned:"Запланирован", due:"Срок сегодня", overdue:"Срок прошёл", partly_paid:"Оплачен частично"};
const when = (due_on, due_text) => due_on ? date(due_on) : due_text || "срок не указан";
const approx = (amount, currency, estimate) => (estimate && amount != null ? "≈ " : "") + money(amount, currency);

function field(label, input) {
  return h("label", {}, h("span", {}, label), input);
}

function form(fields, save, cancel) {
  const error = div("warning");
  error.hidden = true;
  const submit = h("button", {type:"submit", class:"primary"}, "Сохранить");
  const node = h("form", {class:"fin-form"}, ...fields.map(([label, input]) => field(label, input)),
    error, div("actions", submit, button("Отмена", cancel)));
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

export function obligationsPanel({finance}) {
  const root = div("card", note("Загружаем обязательства…"));
  root.setAttribute("aria-busy", "true");
  let state = null, open = "";

  async function load() {
    try {
      const [mine, theirs, feed] = await Promise.all([
        finance("/obligations?direction=i_owe"), finance("/obligations?direction=owed_to_me"), finance("/obligations/feed")]);
      state = {mine:mine.items, theirs:theirs.items, feed:feed.items, today:feed.today};
      open = "";
      draw();
    } catch (err) {
      // Прежнее подтверждённое состояние остаётся на экране; ошибка — сверху, честным текстом.
      root.prepend(div("warning", err.message));
      if (!state) root.querySelector(".fin-note")?.remove();
    } finally {
      root.removeAttribute("aria-busy");
    }
  }

  function obligationEditor(row) {
    const name = h("input", {value:row.title, maxLength:160, required:true});
    const left = h("input", {value:row.remaining_amount ?? "", inputMode:"decimal"});
    const terms = h("textarea", {value:row.terms ?? "", maxLength:2000});
    const status = h("select", {}, ...[["active","Действует"],["paused","Приостановлено"],["closed","Закрыто"]]
      .map(([value, label]) => h("option", {value, selected:value === row.status}, label)));
    return form([["Название", name], ["Осталось", left], ["Условия", terms], ["Статус", status]], async () => {
      const change = {};
      if (name.value.trim() !== row.title) change.title = name.value.trim();
      if (left.value.trim() && left.value.trim() !== (row.remaining_amount ?? "")) change.remaining_amount = left.value.trim().replace(",", ".");
      if (terms.value !== (row.terms ?? "")) change.terms = terms.value;
      if (status.value !== row.status) change.status = status.value;
      if (Object.keys(change).length) await finance("/obligations/" + row.id + "/edit", change);
      await load();
    }, () => { open = ""; draw(); });
  }

  function creator() {
    // Один ключ на открытую форму: повторное нажатие или повтор после сбоя сети не создаст вторую запись.
    const key = "owner:" + (globalThis.crypto?.randomUUID?.() || Date.now().toString(36) + Math.random().toString(36).slice(2));
    const who = h("select", {}, h("option", {value:"i_owe"}, "Я должен"), h("option", {value:"owed_to_me"}, "Мне должны"));
    const name = h("input", {maxLength:160, required:true, placeholder:"Например, долг другу"});
    const sum = h("input", {inputMode:"decimal", placeholder:"0"});
    const rest = h("input", {inputMode:"decimal", placeholder:"если часть уже отдали"});
    const currency = h("input", {value:"USD", maxLength:8, required:true, autocapitalize:"characters"});
    const day = h("input", {type:"date"});
    const monthly = h("input", {type:"checkbox"});
    const terms = h("textarea", {maxLength:2000, placeholder:"Как договорились"});
    const num = input => input.value.trim().replace(",", ".");
    return form([["Кто кому", who], ["Название", name], ["Сумма", sum], ["Осталось", rest], ["Валюта", currency],
      ["Когда платить", day], ["Каждый месяц", monthly], ["Условия", terms]], async () => {
      const amount = num(sum), left = num(rest);
      const body = {direction:who.value, kind:monthly.checked ? (who.value === "i_owe" ? "subscription" : "other") : "debt",
        title:name.value.trim(), currency:currency.value.trim().toUpperCase(), origin_ref:key};
      if (terms.value.trim()) body.terms = terms.value.trim();
      if (left && !amount) throw new Error("Чтобы указать, сколько осталось, укажите и сумму.");
      if (monthly.checked) {
        if (!amount || !day.value) throw new Error("Для платежа каждый месяц укажите сумму и дату первого платежа.");
        body.schedule = {period:"monthly", day:Number(day.value.slice(8)), start:day.value.slice(0, 7), amount};
      } else {
        if (amount) body.total_amount = amount;
        if (left) body.remaining_amount = left;
        if (day.value) body.schedule = amount ? {period:"once", due_on:day.value, amount:left || amount} : {period:"once", due_on:day.value};
      }
      await finance("/obligations", body);
      await load();
    }, () => { open = ""; draw(); });
  }

  function itemEditor(item) {
    const day = h("input", {type:"date", value:item.due_on || item.due_latest || ""});
    const amount = h("input", {value:item.amount ?? "", inputMode:"decimal"});
    return form([["Дата платежа", day], ["Сумма", amount]], async () => {
      const change = {};
      if (day.value && day.value !== item.due_on) change.due_on = day.value;
      if (amount.value.trim() && amount.value.trim() !== (item.amount ?? "")) change.amount = amount.value.trim().replace(",", ".");
      if (Object.keys(change).length) await finance("/obligations/plan/" + item.id + "/edit", change);
      await load();
    }, () => { open = ""; draw(); });
  }

  function obligationLine(row) {
    const key = "o" + row.id;
    const next = row.next_id ? approx(row.next_amount, row.currency, row.next_estimate) + " · " +
      when(row.next_due_on, row.next_due_text) : "Следующего платежа нет";
    const left = row.remaining_amount != null ? "Осталось " + money(row.remaining_amount, row.currency) :
      row.total_amount != null ? "Всего " + money(row.total_amount, row.currency) : "Регулярно";
    const action = row.can_edit === false ? null :
      button("Изменить", () => { open = key; draw(); }, "ghost", {"aria-label":"Изменить: " + row.title});
    return div("block",
      pair(h("strong", {}, row.title), h("span", {}, left)),
      note("Следующий платёж: " + next),
      row.terms ? note(row.terms) : null,
      row.source === "owner" ? note("Добавлено вами: пересчёт и перенос из календаря это не меняют") :
        row.edited?.length ? note("Изменено вами: правка сохраняется при пересчёте") : null,
      row.status === "paused" ? note("Приостановлено") : null,
      open === key ? obligationEditor(row) : action);
  }

  function feedLine(item) {
    const key = "p" + item.id;
    const sign = item.direction === "owed_to_me" ? "+" : "−";
    return div("block",
      pair(h("strong", {}, item.title), h("span", {}, sign + " " + approx(item.amount, item.currency, item.amount_is_estimate))),
      note(when(item.due_on, item.due_text) + " · " + (statuses[item.status] || item.status) +
        (item.floating ? " · плавающий срок" : "")),
      open === key ? itemEditor(item) :
        button("Изменить платёж", () => { open = key; draw(); }, "ghost", {"aria-label":"Изменить платёж: " + item.title}));
  }

  function section(name, rows, line, empty) {
    return h("section", {"aria-label":name}, title(name), ...(rows.length ? rows.map(line) : [note(empty)]));
  }

  function draw() {
    const canAdd = ![...state.mine, ...state.theirs].some(row => row.can_edit === false);
    root.replaceChildren(...[
      !canAdd ? null : open === "new" ? h("section", {"aria-label":"Новое обязательство"}, title("Новое обязательство"),
        note("Прошлые оплаты здесь не заводятся: укажите, сколько осталось."), creator()) :
        div("actions", button("Добавить", () => { open = "new"; draw(); }, "primary")),
      section("Я должен", state.mine, obligationLine, "Обязательств нет."),
      section("Мне должны", state.theirs, obligationLine, "Обязательств нет."),
      section("Лента платежей", state.feed, feedLine, "Платежей в ближайшие 90 дней нет."),
      note("Плавающий срок стоит в ленте по крайней дате. Ваши правки пересчёт не меняет.")].filter(Boolean));
    if (!canAdd) {
      root.prepend(note("Правка обязательств будет доступна после обновления хранилища."));
    }
  }

  load();
  return root;
}

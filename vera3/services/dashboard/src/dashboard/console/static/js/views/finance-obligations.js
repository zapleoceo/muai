/** «Я должен», «Мне должны» и лента платежей (F7). Данные — из таблиц обязательств; правка владельца сразу в API. */
import { h } from "../dom.js";
import { form, money, newObligationForm } from "./finance-obligation-form.js";

const date = value => value.split("-").reverse().join(".");
const div = (cls, ...items) => h("div", {class:"fin-" + cls}, ...items);
const title = text => h("h2", {}, text);
const note = text => h("p", {class:"fin-note"}, text);
const pair = (left, right) => div("pair", left, right);
const button = (label, onclick, cls = "ghost", attrs = {}) => h("button", {type:"button", onclick, class:cls, ...attrs}, label);
const statuses = {planned:"Запланирован", due:"Срок сегодня", overdue:"Срок прошёл", partly_paid:"Оплачен частично"};
const when = (due_on, due_text) => due_on ? date(due_on) : due_text || "срок не указан";
const approx = (amount, currency, estimate) => (estimate && amount != null ? "≈ " : "") + money(amount, currency);

export function obligationsPanel({finance, accounts = [], onSaved = () => {}}) {
  const root = div("card", note("Загружаем обязательства…"));
  root.setAttribute("aria-busy", "true");
  let state = null, open = "";

  async function load(reread = true) {
    try {
      const [mine, theirs, feed] = await Promise.all([
        finance("/obligations?direction=i_owe"), finance("/obligations?direction=owed_to_me"), finance("/obligations/feed")]);
      state = {mine:mine.items, theirs:theirs.items, feed:feed.items, today:feed.today};
      open = "";
      draw();
      if (reread) onSaved();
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
    const terms = h("textarea", {value:row.terms ?? ""});
    const account = h("select", {"aria-label":"Счёт прогноза"}, h("option",{value:""},"Не определён"),
      ...accounts.filter(a=>a.owner==="self" && a.currency===row.currency).map(a=>
        h("option",{value:a.id,selected:a.id===row.schedule?.account_id},a.name+" · "+a.source)));
    const beforeAccount = account.value;
    const status = h("select", {}, ...[["active","Действует"],["paused","Приостановлено"],["closed","Закрыто"]]
      .map(([value, label]) => h("option", {value, selected:value === row.status}, label)));
    return form([["Название", name], ["Осталось", left], ["Условия", terms], ["Статус", status], ...(row.schedule ? [["Счёт прогноза", account]] : [])], async () => {
      const change = {};
      if (name.value.trim() !== row.title) change.title = name.value.trim();
      if (left.value.trim() && left.value.trim() !== (row.remaining_amount ?? "")) change.remaining_amount = left.value.trim().replace(",", ".");
      if (terms.value !== (row.terms ?? "")) change.terms = terms.value;
      if (status.value !== row.status) change.status = status.value;
      if (row.schedule && account.value !== beforeAccount) {
        change.schedule = {...row.schedule};
        if (account.value) change.schedule.account_id = account.value;
        else delete change.schedule.account_id;
      }
      if (Object.keys(change).length) await finance("/obligations/" + row.id + "/edit", change);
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
        note("Прошлые оплаты здесь не заводятся: укажите, сколько осталось."),
        newObligationForm({finance, accounts, done:load, cancel:() => { open = ""; draw(); }})) :
        div("actions", button("Добавить", () => { open = "new"; draw(); }, "primary")),
      section("Я должен", state.mine, obligationLine, "Обязательств нет."),
      section("Мне должны", state.theirs, obligationLine, "Обязательств нет."),
      section("Лента платежей", state.feed, feedLine, "Платежей в ближайшие 90 дней нет."),
      note("Плавающий срок стоит в ленте по крайней дате. Ваши правки пересчёт не меняет.")].filter(Boolean));
    if (!canAdd) {
      root.prepend(note("Правка обязательств будет доступна после обновления хранилища."));
    }
  }

  load(false);
  return root;
}

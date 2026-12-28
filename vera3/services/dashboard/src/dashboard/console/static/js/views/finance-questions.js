/** Вопросы и предложения Финансиста: полный текст, каждая названная операция и ответ владельца по выбранным. */
import { h } from "../dom.js";
import { futureBox } from "./finance-feed.js";

const KIND = {question:"Вопрос", explanation:"Предлагает объяснение", event_link:"Нашёл событие Веры",
  plan_paid:"Нашёл оплату по плану"};
const LIMIT = 300;
const st = {proposals:null, items:null, available:true, more:false, error:"", said:"", busy:false, picked:new Map(), draft:new Map(), future:new Map(), refuse:null};
const money = (x, c) => Number(x).toLocaleString("ru-RU", {maximumFractionDigits:8}) + " " + (c || "");
const when = iso => new Date(iso).toLocaleString("ru-RU", {timeZone:"Asia/Ho_Chi_Minh", day:"numeric", month:"short",
  year:"numeric", hour:"2-digit", minute:"2-digit"});
const open = item => item.operations.filter(tx => tx.open);

/** Выбор владельца. Единственная операция выбрана сразу, из нескольких он отмечает сам. */
function picked(item) {
  if (!st.picked.has(item.id)) {
    const only = item.hidden ? [] : open(item);
    st.picked.set(item.id, new Set(only.length === 1 ? [only[0].id] : []));
  }
  return st.picked.get(item.id);
}

/** Станет ли ответ правилом. Сам отмечен только ответ на всю группу покупок у магазина; null — правила не бывает. */
function future(item) {
  const all = open(item);
  if (!all.length || all.some(tx => tx.future === null)) return null;
  return st.future.get(item.id) ?? (all.length > 1 && picked(item).size === all.length && all.every(tx => tx.future));
}

/** Вопросы и предложения — разные пункты меню с одной вёрсткой; `onShown` получает число строк на экране. */
export function questionsPanel({finance, presets, onAnswered, onShown, proposals = false}) {
  const heading = proposals ? "Предложения Финансиста" : "Вопросы Финансиста";
  const root = h("section", {class:"fin-card fin-questions", "aria-label":heading});

  async function load() {
    try {
      const r = await finance("/financier/questions");
      st.items = r.items.filter(item => (item.kind !== "question") === proposals); st.available = r.available; st.more = r.has_more;
      for (const item of st.items) {
        const now = new Set(open(item).map(tx => tx.id));
        const kept = st.picked.get(item.id);
        if (kept) st.picked.set(item.id, new Set([...kept].filter(id => now.has(id))));
      }
    } catch (err) {
      st.error = err.message;
    }
    if (!root.isConnected) return;
    render();
    if (st.items && st.available) onShown(st.items.length);
  }

  async function run(work) {
    if (st.busy) return;
    st.busy = true; st.error = ""; st.said = "";
    render();
    try {
      await work();
    } catch (err) {
      st.error = err.message;
    } finally {
      st.busy = false;
    }
    await load();
  }

  const answer = (item, text) => run(async () => {
    const explanation = text.trim();
    const ids = [...picked(item)];
    if (!explanation || !ids.length) return;
    const next = future(item) === true;
    let saved = 0, rule = false;
    const failed = [];
    for (const id of ids) {
      try {
        rule = (await finance("/feed/" + id + "/classify", {explanation, future:next})).rule || rule;
        saved += 1;
        picked(item).delete(id);
      } catch (err) {
        failed.push(err.message);
      }
    }
    if (saved) {
      st.said = "Записано операций: " + saved + (rule ? ". Следующие такие же Вера разберёт так же" : "");
      if (!failed.length) { st.draft.delete(item.id); st.future.delete(item.id); }
      onAnswered();
    }
    if (failed.length) st.error = "Не записано операций: " + failed.length + ". " + [...new Set(failed)].join(" ");
  });

  const refuse = item => run(async () => {
    st.refuse = null;
    await finance("/financier/suggestions/" + item.id + "/reject", {seen:item.seen});
    st.said = "Закрыто без ответа";
  });

  const confirmApplied = item => run(async () => {
    await finance("/financier/suggestions/" + item.id + "/confirm-applied", {seen:item.seen, applied:item.applied});
    st.said = "Применение подтверждено";
    onAnswered();
  });

  function operation(item, tx) {
    const chosen = picked(item);
    const line = [
      h("span", {}, when(tx.at) + " · " + tx.account.label + " · " + tx.account.name
        + " · " + (tx.counterparty || tx.description || "Без описания")),
      h("strong", {class:tx.sign === "out" ? "fin-minus" : "fin-plus"},
        (tx.sign === "out" ? "" : "+") + money(tx.amount, tx.currency)),
    ];
    if (!tx.open) {
      return h("li", {class:"fin-question-op"}, ...line,
        tx.explanation && item.kind !== "event_link" ? h("small", {}, "Уже разобрана: " + tx.explanation) : null);
    }
    return h("li", {class:"fin-question-op"}, h("label", {},
      h("input", {type:"checkbox", "data-focus":"tx-" + item.id + "-" + tx.id, checked:chosen.has(tx.id), disabled:st.busy, onchange:ev => {
        if (ev.target.checked) chosen.add(tx.id); else chosen.delete(tx.id);
        render();
      }}), ...line));
  }

  function reply(item) {
    const count = picked(item).size;
    const off = st.busy || !count;
    const next = future(item);
    const free = h("input", {type:"text", maxLength:LIMIT, placeholder:"Свой вариант", "aria-label":"Свой ответ",
      value:st.draft.get(item.id) || "", oninput:ev => st.draft.set(item.id, ev.target.value)});
    return h("div", {class:"fin-feed-choose", role:"group", "aria-label":"Ответ Финансисту"},
      next === null ? null : futureBox({"data-focus":"future-" + item.id, checked:next, disabled:st.busy,
        onchange:ev => { st.future.set(item.id, ev.target.checked); }}),
      item.kind === "explanation" ? h("button", {type:"button", class:"plain fin-chip", "data-focus":"take-" + item.id, disabled:st.busy, onclick:() => {
        st.draft.set(item.id, item.text.slice(0, LIMIT));
        render();
      }}, "Взять его объяснение") : null,
      ...presets().map(p => h("button", {type:"button", class:"plain fin-chip", disabled:off, onclick:() => answer(item, p)}, p)),
      h("span", {class:"fin-feed-free"}, free,
        h("button", {type:"button", class:"plain", disabled:off, onclick:() => answer(item, free.value)}, "Ответить · " + count)));
  }

  function decision(item) {
    if (item.hidden) return null;
    if (item.applied) {
      return h("button", {type:"button", class:"plain", "data-focus":"applied-" + item.id,
        disabled:st.busy || !item.seen, onclick:() => confirmApplied(item)}, "Подтвердить применение");
    }
    if (st.refuse === item.id) {
      return h("span", {class:"fin-question-refuse"}, "Финансист больше не вернётся к этому.",
        h("button", {type:"button", class:"plain", disabled:st.busy, onclick:() => refuse(item)}, "Закрыть без ответа"),
        h("button", {type:"button", class:"ghost", "data-focus":"refuse-" + item.id, onclick:() => {st.refuse = null; render();}}, "Оставить"));
    }
    return h("button", {type:"button", class:"ghost", "data-focus":"refuse-" + item.id,
      disabled:st.busy, onclick:() => {st.refuse = item.id; render();}}, item.kind === "question" ? "Не отвечать" : "Не подходит");
  }

  function card(item) {
    const answerable = item.applied ? [] : open(item);
    const all = answerable.length > 1 && picked(item).size < answerable.length;
    return h("li", {class:"fin-question", "data-kind":item.kind, "data-question":String(item.id)},
      h("span", {class:"fin-badge"}, KIND[item.kind] || "Предложение"),
      h("p", {class:"fin-question-text"}, item.text || "Финансист не оставил текста."),
      item.note ? h("p", {class:"fin-note"}, item.note) : null,
      h("ul", {class:"fin-question-ops"}, ...item.operations.map(tx => operation(item, tx))),
      item.hidden ? h("p", {class:"fin-note"}, "Ещё операций вне личных счетов: " + item.hidden) : null,
      all ? h("button", {type:"button", class:"ghost", disabled:st.busy, onclick:() => {
        st.picked.set(item.id, new Set(answerable.map(tx => tx.id)));
        render();
      }}, "Выбрать все · " + answerable.length) : null,
      answerable.length ? reply(item) : null, decision(item));
  }

  function render() {
    const items = st.items || [];
    const focused = root.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
    root.replaceChildren(...[
      h("header", {class:"fin-panel-header"}, h("h2", {}, heading + (items.length ? " · " + items.length + (st.more ? "+" : "") : ""))),
      st.error ? h("div", {class:"fin-warning", role:"alert"}, st.error) : null,
      st.said ? h("p", {class:"fin-note", role:"status"}, st.said) : null,
      st.items === null ? (st.error ? h("button", {type:"button", class:"ghost", onclick:() => {st.error = ""; load();}},
        "Повторить") : h("p", {class:"fin-note"}, proposals ? "Загружаем предложения…" : "Загружаем вопросы…"))
        : !st.available ? h("p", {class:"fin-note"}, "Журнал Финансиста недоступен, " + (proposals ? "предложения" : "вопросы") + " неизвестны.")
        : items.length ? h("ul", {class:"fin-question-list"}, ...items.map(card))
        : h("p", {class:"fin-note"}, proposals ? "Открытых предложений нет." : "Открытых вопросов нет."),
      st.more ? h("p", {class:"fin-note"}, "Показаны последние " + (proposals ? "предложения" : "вопросы") + ", более ранние откроются после ответов.") : null,
    ].filter(Boolean));
    // Перерисовка не должна уводить с клавиатуры: фокус возвращается на тот же элемент
    if (focused) root.querySelector(`[data-focus="${focused}"]`)?.focus();
  }

  if (st.proposals !== proposals) st.items = null;
  st.proposals = proposals;
  st.error = ""; st.said = "";
  render();
  queueMicrotask(load); // после вставки на страницу: ответ для снятой панели не нужен
  return Object.assign(root, {reload:load});
}

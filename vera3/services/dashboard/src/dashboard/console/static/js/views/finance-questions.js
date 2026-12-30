/** Вопросы Финансиста: на экране один вопрос, следующий появляется после ответа. Очередь собирает сервер. */
import { h } from "../dom.js";
import { futureBox } from "./finance-feed.js";

const st = {question:null, left:0, loaded:false, available:true, error:"", said:"", busy:false, draft:"", remember:true, sure:false};
const money = (x, c) => Number(x).toLocaleString("ru-RU", {maximumFractionDigits:8}) + " " + (c || "");
const when = iso => new Date(iso).toLocaleString("ru-RU", {timeZone:"Asia/Ho_Chi_Minh", day:"numeric", month:"short",
  year:"numeric", hour:"2-digit", minute:"2-digit"});

/** `onShown` получает число вопросов в очереди: по нему меню догоняет сервер. */
export function questionsPanel({finance, presets, onAnswered, onShown}) {
  const root = h("section", {class:"fin-card fin-questions", "aria-label":"Вопросы Финансиста"});

  async function load() {
    try {
      const r = await finance("/financier/question");
      if (r.question?.id !== st.question?.id) Object.assign(st, {draft:"", remember:true, sure:false});
      Object.assign(st, {question:r.question, left:r.left, available:r.available, loaded:true});
    } catch (err) {
      st.error = err.message;
    }
    if (!root.isConnected) return;
    render();
    if (st.loaded && st.available) onShown(st.left + (st.question ? 1 : 0));
  }

  async function run(work) {
    if (st.busy) return;
    st.busy = true; st.error = ""; st.said = "";
    render();
    try {
      if (await work(st.question) !== false) onAnswered();
    } catch (err) {
      st.error = err.message;
    } finally {
      st.busy = false;
    }
    await load();
  }

  /** Один ответ на весь вопрос: об одинаковых операциях владелец отвечает один раз. */
  const answer = text => run(async q => {
    const explanation = text.trim();
    if (!explanation) return false;
    const future = q.remember && st.remember;
    const failed = [];
    for (const tx of q.operations) {
      try { await finance("/feed/" + tx.id + "/classify", {explanation, future}); }
      catch (err) { failed.push(err.message); }
    }
    if (failed.length === q.operations.length) throw new Error([...new Set(failed)].join(" "));
    st.said = future ? "Записано. О таких же операциях больше не спрошу." : "Записано.";
  });

  const decline = () => run(async q => {
    await finance("/financier/suggestions/" + q.offer.id + "/reject", {seen:q.offer.seen});
    st.said = "Понял, это другое.";
  });

  const skip = () => run(async q => {
    await finance("/financier/question/skip", {tx_ids:q.operations.map(tx => tx.id)});
    st.said = "Больше не спрошу об этом.";
  });

  const operation = tx => h("li", {class:"fin-question-op"},
    h("span", {}, when(tx.at) + " · " + tx.account.label + " · " + tx.account.name
      + " · " + (tx.counterparty || tx.description || "Без описания")),
    h("strong", {class:tx.sign === "out" ? "fin-minus" : "fin-plus"}, (tx.sign === "out" ? "" : "+") + money(tx.amount, tx.currency)));

  function reply(q) {
    const free = h("input", {type:"text", placeholder:"Свой вариант", "aria-label":"Свой ответ", value:st.draft,
      oninput:ev => { st.draft = ev.target.value; },
      onkeydown:ev => { if (ev.key === "Enter") { ev.preventDefault(); answer(free.value); } }});
    return h("div", {class:"fin-feed-choose", role:"group", "aria-label":"Ответ Финансисту"},
      q.remember ? futureBox({"data-focus":"remember", checked:st.remember, disabled:st.busy,
        onchange:ev => { st.remember = ev.target.checked; }}) : null,
      ...(q.guess ? [
        h("button", {type:"button", class:"plain", "data-focus":"yes", disabled:st.busy, onclick:() => answer(q.guess)}, "Да"),
        h("button", {type:"button", class:"plain", "data-focus":"no", disabled:st.busy, onclick:decline}, "Нет, это другое")] : []),
      ...presets().map(p => h("button", {type:"button", class:"plain fin-chip", disabled:st.busy, onclick:() => answer(p)}, p)),
      h("span", {class:"fin-feed-free"}, free,
        h("button", {type:"button", class:"plain", disabled:st.busy, onclick:() => answer(free.value)}, "Ответить")));
  }

  function refusal() {
    if (!st.sure) {
      return h("button", {type:"button", class:"ghost", "data-focus":"skip", disabled:st.busy,
        onclick:() => { st.sure = true; render(); }}, "Не знаю");
    }
    return h("span", {class:"fin-question-refuse"}, "Финансист больше не спросит об этом.",
      h("button", {type:"button", class:"plain", disabled:st.busy, onclick:skip}, "Больше не спрашивать"),
      h("button", {type:"button", class:"ghost", "data-focus":"skip", onclick:() => { st.sure = false; render(); }}, "Оставить"));
  }

  const card = q => h("div", {class:"fin-question", "data-question":q.id},
    h("p", {class:"fin-question-text"}, q.text),
    q.note ? h("p", {class:"fin-note"}, q.note) : null,
    h("ul", {class:"fin-question-ops"}, ...q.operations.map(operation)),
    reply(q), refusal());

  function render() {
    const total = st.left + (st.question ? 1 : 0);
    const focused = root.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
    root.replaceChildren(...[
      h("header", {class:"fin-panel-header"}, h("h2", {}, "Вопросы Финансиста" + (total ? " · " + total : ""))),
      st.error ? h("div", {class:"fin-warning", role:"alert"}, st.error) : null,
      st.said ? h("p", {class:"fin-note", role:"status"}, st.said) : null,
      !st.loaded ? (st.error ? h("button", {type:"button", class:"ghost", onclick:() => {st.error = ""; load();}}, "Повторить")
        : h("p", {class:"fin-note"}, "Загружаем вопрос…"))
        : !st.available ? h("p", {class:"fin-note"}, "Журнал Финансиста недоступен, вопросы неизвестны.")
        : st.question ? card(st.question) : h("p", {class:"fin-note"}, "Вопросов нет."),
      st.question && st.left ? h("p", {class:"fin-note"}, "Следующий вопрос появится после ответа. Ещё вопросов: " + st.left) : null,
    ].filter(Boolean));
    // Перерисовка не должна уводить с клавиатуры: фокус возвращается на тот же элемент
    if (focused) root.querySelector(`[data-focus="${focused}"]`)?.focus();
  }

  st.error = ""; st.said = "";
  render();
  queueMicrotask(load); // после вставки на страницу: ответ для снятой панели не нужен
  return Object.assign(root, {reload:load});
}

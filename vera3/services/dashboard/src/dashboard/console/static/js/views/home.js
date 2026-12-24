/** Входящие и ответы владельца на рабочем столе. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { inboxFeedWidget } from "./inbox-feed.js";
import { invalidate, pendingCancelData, snapshot, taskData } from "../store.js";
import { agentName, plural } from "../ui.js";
import { liveView, reasonForm } from "../view.js";

// answered уже ждёт исполнителя: на главной — только то, что ждёт владельца
const ANSWERABLE = ["open"];


async function questions(items) {
  const cards = await Promise.all(items.filter((i) => i.asks_owner).map((i) => taskData(i.room, i.task_id)));
  return cards.flatMap((card) => card.questions.filter((q) => ANSWERABLE.includes(q.status)).map((q) => ({ card, q })));
}

function headline(asks) {
  const n = asks.length;
  const title = `Тебя ${plural(n, "ждёт", "ждут", "ждут")} ${n} ${plural(n, "вопрос", "вопроса", "вопросов")}`;
  return h("header", { class: "lead" }, h("h2", {}, icon("help", 18), title));
}

function ask({ card, q }, reload) {
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(card.item.room, card.item.task_id, q.qid, text);
    invalidate();
    await reload();
  }, { caption: `${agentName(q.asked_by)} · ${card.item.title}`, hint: "Твой ответ" });
  return h("li", { class: "ask", "data-key": JSON.stringify([card.item.room, card.item.task_id, q.qid]) }, h("p", { class: "question" }, q.question), form);
}

/** Вопросы одного автора идут подряд под его именем. Список плоский: на нём держатся черновики. */
function askRows(asks, reload) {
  const authors = [...new Set(asks.map(({ q }) => q.asked_by))];
  return authors.flatMap((author) => [
    h("li", { class: "ask-author", "data-key": `author:${author}` }, h("h3", {}, agentName(author))),
    ...asks.filter(({ q }) => q.asked_by === author).map((a) => ask(a, reload)),
  ]);
}

/** «Неприменённые отмены: N» — решения об отмене, записанные в Room, но не исполненные; «Применить» отменяет их от имени владельца. */
function pendingCancel(pending, reload) {
  if (!pending) return null;
  const shown = Object.fromEntries(pending.items.map(i => [i.task_id, i.updated_at]));
  const apply = async (event) => {
    if (!confirm(`Отменить задач: ${pending.items.length}? История сохранится.`)) return;
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await api.applyCancellations(pending.scope_id, shown);
    } catch (error) {
      alert(error.message);
      button.disabled = false;
    } finally {
      invalidate();
      await reload();
    }
  };
  return h("details", { class: "pending-cancel", "data-key": "pending-cancel", "data-pending": String(pending.count) },
    h("summary", {}, `Неприменённые отмены: ${pending.count}`),
    !pending.scope_id ? h("p", { class: "faint" }, "Сверка решений об отмене не загружена: полнота неизвестна.")
      : !pending.count ? h("p", { class: "faint" }, "Все решения об отмене применены.")
        : h("div", {}, h("ul", { class: "bare pending-list" }, ...pending.items.map((i) => h("li", { "data-key": JSON.stringify([i.room, i.task_id]) },
          h("strong", {}, i.title), " ", h("small", { class: "faint" }, `${i.project || "Без проекта"} · в комнате: ${i.status} · ${i.source} · ${i.task_id}`)))),
        h("button", { type: "button", class: "danger", "data-act": "apply-cancellations", onclick: apply }, "Применить")));
}

export function homeView(root) {
  return liveView(root, async () => {
    const [{ groups }, pending] = await Promise.all([snapshot(), pendingCancelData().catch(() => null)]);
    return { pending, asks: await questions(groups.me) };
  }, ({ asks, pending }, reload) => [h("div", { class: "home" },
    inboxFeedWidget(),
    asks.length > 0 && h("section", { class: "desk-actions", "data-key": "questions" },
      headline(asks),
      h("ul", { class: "bare asks" }, ...askRows(asks, reload))),
    pendingCancel(pending, reload))]);
}

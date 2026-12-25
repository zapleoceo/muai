/** Вопросы, которые ждут ответа владельца: блок вверху рабочего стола. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { answered } from "../outcome.js";
import { invalidate, snapshot, taskData } from "../store.js";
import { agentName, plural } from "../ui.js";
import { awaited, awaitOutcome, liveView, reasonForm } from "../view.js";

// answered уже ждёт исполнителя: на главной — только то, что ждёт владельца
const ANSWERABLE = ["open"];


async function questions(items) {
  const cards = await Promise.all(items.filter((i) => i.asks_owner).map((i) => taskData(i.room, i.task_id)));
  return cards.flatMap((card) => card.questions.filter((q) => ANSWERABLE.includes(q.status)).map((q) => ({ card, q })));
}

const at = (card, { room, id }) => card.item.room === room && card.item.task_id === id;

/** Вопрос закрылся, а прошёл ли ответ, неизвестно: его карточки на сводке уже нет, читаем её отдельно. */
async function closedCards(root, asks) {
  const gone = awaited(root).filter((sent) => !asks.some(({ card, q }) => at(card, sent) && q.qid === sent.qid));
  const cards = await Promise.all(gone.map(({ room, id }) => taskData(room, id).catch(() => null)));
  return cards.filter(Boolean);
}

function headline(asks) {
  const n = asks.length;
  const title = `Тебя ${plural(n, "ждёт", "ждут", "ждут")} ${n} ${plural(n, "вопрос", "вопроса", "вопросов")}`;
  return h("header", { class: "lead" }, h("h2", {}, icon("help", 18), title));
}

function ask({ card, q }, reload) {
  const about = { room: card.item.room, id: card.item.task_id, qid: q.qid };
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(card.item.room, card.item.task_id, q.qid, text);
    invalidate();
    await reload();
  }, { caption: `${agentName(q.asked_by)} · ${card.item.title}`, hint: "Твой ответ",
    lost: (sent, text) => {
      const lostAt = Date.now();
      awaitOutcome(sent.closest(".ask"), ({ asks, closed }) => {
        const fresh = [...closed, ...asks.map((other) => other.card)].find((other) => at(other, about));
        return fresh && answered(fresh, q.qid, text, lostAt);
      }, about);
      invalidate();
      void reload(true);
    } });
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

export function homeView(root) {
  return liveView(root, async () => {
    const asks = await questions((await snapshot()).groups.me);
    return { asks, closed: await closedCards(root, asks) };
  },
    ({ asks }, reload) => [h("div", { class: "home" },
      asks.length > 0 && h("section", { class: "desk-actions", "data-key": "questions" },
        headline(asks),
        h("ul", { class: "bare asks" }, ...askRows(asks, reload))))]);
}

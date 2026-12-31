/** Вопросы, которые ждут ответа владельца: блок вверху рабочего стола. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { answered } from "../outcome.js";
import { invalidateTask, ownerAnswered, store, taskData } from "../store.js";
import { agentName, plural } from "../ui.js";
import { awaited, awaitOutcome, liveView, reasonForm } from "../view.js";

const at = (card, { room, id }) => card.item.room === room && card.item.task_id === id;

/** Only an uncertain write needs the full history, not each question shown on the desktop. */
async function closedCards(root) {
  const cards = await Promise.all(awaited(root).map(({ room, id }) => taskData(room, id).catch(() => null)));
  return cards.filter(Boolean);
}

function headline(n) {
  const title = `Тебя ${plural(n, "ждёт", "ждут", "ждут")} ${n} ${plural(n, "вопрос", "вопроса", "вопросов")}`;
  return h("header", { class: "lead" }, h("h2", {}, icon("help", 18), title));
}

function ask({ card, q }, reload) {
  const about = { room: card.item.room, id: card.item.task_id, qid: q.qid };
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(card.item.room, card.item.task_id, q.qid, text);
    invalidateTask(about.room, about.id);
    ownerAnswered(about.room, about.id, about.qid);
    const row = form.closest(".ask");
    const list = row?.closest(".desk-actions");
    row?.remove();
    if (list && !list.querySelector(".ask")) list.remove();
    else if (list) list.querySelector(".lead")?.replaceWith(headline(store.get("ownerQuestions").items.size));
    await reload(true);
  }, { caption: `${agentName(q.asked_by)} · ${card.item.title}`, hint: "Твой ответ",
    lost: (sent, text) => {
      const lostAt = Date.now();
      awaitOutcome(sent.closest(".ask"), ({ closed }) => {
        const fresh = closed.find((other) => at(other, about));
        return fresh && answered(fresh, q.qid, text, lostAt);
      }, about);
      invalidateTask(about.room, about.id);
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

/** `screen` — видимый блок стола: пустой список вопросов места не занимает. */
export function homeView(root, screen) {
  return liveView(root, async () => {
    // Каждое событие потока зовёт это чтение: пока идёт одно, второе не начинается.
    await store.reread("ownerQuestions");
    const state = store.get("ownerQuestions");
    if (state.denied) return { asks: [], closed: [], denied: true };
    if (state.error) throw state.error;
    const asks = [...state.items.values()].map(q => ({
      card: { item: { room: q.room, task_id: q.task_id, title: q.title } }, q,
    }));
    return { asks, closed: await closedCards(root) };
  },
    ({ asks, denied }, reload) => {
      // Do not preserve private question text or drafts after authorization is revoked.
      if (denied) root.replaceChildren();
      return [h("div", { class: "home" },
        denied && h("p", { class: "error", role: "alert" }, "Нет доступа к вопросам."),
        asks.length > 0 && h("section", { class: "desk-actions", "data-key": "questions" },
          headline(asks.length),
          h("ul", { class: "bare asks" }, ...askRows(asks, reload))))];
    }, { topics: ["tasks"], root: screen });
}

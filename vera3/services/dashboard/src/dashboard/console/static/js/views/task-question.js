/** Карточка задачи: ответ на открытый вопрос, снятие вопроса и ответ иначе, чем ответил агент. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { answered, questionClosed } from "../outcome.js";
import { invalidate } from "../store.js";
import { agentName } from "../ui.js";
import { reasonForm } from "../view.js";
import { reread, sentAndReread } from "./task-reread.js";

// answered уже ждёт исполнителя: форма ответа — только у open
export const ANSWERABLE = ["open"];

/** Только открытый вопрос: закрытые с ответами уже есть в ходе работы. */
export function question(card, entry, reload) {
  const { room, task_id: id } = card.item;
  const lost = (outcome) => (form, text, snapshot, raw) => {
    const lostAt = Date.now();
    const field = form.querySelector("input");
    void reread(form.closest(".ask"), (fresh) => outcome(fresh, entry.qid, text, lostAt), reload, snapshot, () => {
      if (field.value === raw) {
        field.value = "";
        if (field === document.activeElement) field.blur();
      }
    });
  };
  const form = reasonForm("Ответить", "Ответ", async (text, raw) => {
    await api.answer(room, id, entry.qid, text);
    await sentAndReread(form, raw, reload);
  }, { caption: `${agentName(entry.asked_by)} спрашивает, ${when(entry.asked_at)}`, hint: "Твой ответ", lost: lost(answered) });
  const version = card.question_close_version;
  const closeForm = Number.isInteger(version) ? reasonForm("Снять вопрос", "Причина", async (reason, raw) => {
    await api.closeQuestion(room, id, entry.qid, reason, version);
    await sentAndReread(closeForm, raw, reload);
  }, {caption: "Задача останется открытой", hint: "Почему ответ уже не нужен?", lost: lost(questionClosed)}) : null;
  const close = closeForm ? h("details", {}, h("summary", {}, "Вопрос больше не актуален"), closeForm) : null;
  return h("li", { class: "ask", "data-key": entry.qid + ":" + version },
    h("p", { class: "question" }, entry.question), form, close);
}

/** На вопрос ответил агент. Пока задача не закрыта, владелец может ответить иначе. */
export function otherwise(card, entry, reload) {
  const { room, task_id: id } = card.item;
  return h("li", { "data-key": "otherwise-" + entry.qid }, h("details", {},
    h("summary", {}, "Ответить иначе"),
    h("p", { class: "question" }, entry.question),
    reasonForm("Заменить ответ", "Ответ", async (text) => {
      await api.answer(room, id, entry.qid, text);
      invalidate();
      document.activeElement?.blur();
      await reload();
    }, { caption: `${agentName(entry.answered_instead)} — ${entry.answers.at(-1).text}`, hint: "Твой ответ" })));
}

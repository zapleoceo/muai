/** Задача одной строкой: что, статус словами, где и кто, последний шаг; кнопка — только если есть решение. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { invalidate } from "../store.js";
import { agentName, firstSentence, statusOf, statusPill } from "../ui.js";
import { reasonForm } from "../view.js";

const ANSWERABLE = ["open", "answered"];

async function answerBox(item, slot, reload) {
  slot.replaceChildren(h("p", { class: "faint" }, "Загружаю вопрос…"));
  const card = await api.task(item.room, item.task_id);
  const open = card.questions.find((q) => ANSWERABLE.includes(q.status));
  if (!open) {
    slot.replaceChildren(h("p", { class: "faint" }, "Открытых вопросов нет."));
    return;
  }
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(item.room, item.task_id, open.qid, text);
    invalidate();
    slot.replaceChildren();
    await reload();
  }, { caption: `${agentName(open.asked_by)} спрашивает`, hint: "Твой ответ" });
  slot.replaceChildren(h("div", { class: "ask" }, h("p", { class: "question" }, open.question), form));
  form.querySelector("input").focus();
}

function actions(item, slot, reload) {
  const group = statusOf(item).group;
  const stop = (fn) => (event) => { event.stopPropagation(); fn(); };
  if (item.asks_owner) {
    return h("button", { type: "button", class: "primary", onclick: stop(() => answerBox(item, slot, reload)) }, "Ответить");
  }
  if (group === "stuck" && item.holder === null && item.state !== "unassigned") {
    return h("button", { type: "button", onclick: stop(async () => {
      await api.act(item.room, item.task_id, "continue", "Кнопка «Вернуть в очередь» в пульте");
      invalidate();
      await reload();
    }) }, "Вернуть в очередь");
  }
  return null;
}

function meta(item) {
  const parts = [item.project || "без проекта"];
  // без исполнителя статус уже говорит «никто не взял»
  if (item.holder) parts.push(agentName(item.holder.agent));
  if (item.progress_text) parts.push(`${duration(item.progress_age_s)} назад: ${firstSentence(item.progress_text, 90)}`);
  return h("p", { class: "meta" }, parts.join(" · "));
}

/** Вердикт сторожа карточек: «сделал бы» в observe, «сделал» в enforce. */
function janitorLine(item) {
  const j = item.janitor;
  if (!j) return null;
  const word = j.applied ? "Сторож сделал" : "Сторож сделал бы";
  return h("p", { class: "meta janitor" }, `${word}: ${j.verdict_label} — ${firstSentence(j.reason, 120)}`);
}

export function taskRow(item, { open, reload, withActions = false }) {
  const slot = h("div", {});
  const go = () => open("task", { room: item.room, taskId: item.task_id });
  const row = h("div", {
    class: "task", role: "button", tabIndex: 0, "data-task": item.task_id, onclick: go,
    onkeydown: (e) => { if (e.key === "Enter") go(); },
  },
  h("div", { class: "content" }, h("p", { class: "title", title: item.title }, item.title), meta(item), janitorLine(item)),
  h("div", { class: "side" }, statusPill(item), withActions ? actions(item, slot, reload) : null));
  return h("li", {}, row, slot);
}

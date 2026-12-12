/** Задача одной карточкой: кто, что, в каком состоянии, что было последним и что дальше. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { icon } from "../icons.js";
import { invalidate } from "../store.js";
import { agentName, avatar, firstSentence, projectBadge, statusOf, statusPill } from "../ui.js";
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
  });
  slot.replaceChildren(h("div", { class: "inline-answer" },
    h("p", { class: "faint" }, `${agentName(open.asked_by)} спрашивает:`),
    h("p", { class: "text" }, open.question), form));
  form.querySelector("input").focus();
}

function actions(item, slot, { open, reload }) {
  const group = statusOf(item).group;
  const buttons = [];
  const stop = (fn) => (event) => { event.stopPropagation(); fn(); };
  if (item.asks_owner) {
    buttons.push(h("button", { type: "button", class: "primary", onclick: stop(() => answerBox(item, slot, reload)) },
      icon("message"), "Ответить"));
  }
  if (group === "stuck" && item.holder === null && item.state !== "unassigned") {
    buttons.push(h("button", { type: "button", onclick: stop(async () => {
      await api.act(item.room, item.task_id, "continue", "Кнопка «Вернуть в очередь» в пульте");
      invalidate();
      await reload();
    }) }, icon("play"), "Вернуть в очередь"));
  }
  if (group === "me" && !item.asks_owner) {
    buttons.push(h("button", { type: "button", class: "primary", onclick: stop(() => open("task", { room: item.room, taskId: item.task_id })) },
      "Открыть"));
  }
  return buttons.length ? h("div", { class: "actions" }, ...buttons) : null;
}

/** Компактная строка для «Ждёт тебя»: что, где, сколько ждёт и кнопка. */
function compactRow(item, ctx, slot) {
  const go = () => ctx.open("task", { room: item.room, taskId: item.task_id });
  return h("div", { class: "task compact", role: "button", tabIndex: 0, "data-task": item.task_id, onclick: go,
    onkeydown: (e) => { if (e.key === "Enter") go(); } },
  h("div", { class: "content" },
    h("div", { class: "title", title: item.title }, item.title),
    h("div", { class: "meta" }, projectBadge(item.project), h("span", {}, `ждёт ${duration(item.age_s)}`))),
  h("div", { class: "side" }, actions(item, slot, ctx)));
}

export function taskRow(item, { open, reload, withActions = false, compact = false }) {
  const slot = h("div", {});
  if (compact) return h("li", {}, compactRow(item, { open, reload }, slot), slot);
  const progress = item.progress_text
    ? h("div", { class: "line" }, h("b", {}, `${duration(item.progress_age_s)} назад · `), firstSentence(item.progress_text))
    : h("div", { class: "line" }, h("b", {}, "прогресса пока нет"));
  const next = item.next_step && statusOf(item).group !== "done"
    ? h("div", { class: "line" }, h("b", {}, "Дальше: "), firstSentence(item.next_step, 110))
    : null;
  const card = h("div", {
    class: "task", role: "button", tabIndex: 0, "data-task": item.task_id,
    onclick: () => open("task", { room: item.room, taskId: item.task_id }),
    onkeydown: (e) => { if (e.key === "Enter") open("task", { room: item.room, taskId: item.task_id }); },
  },
  avatar(item.holder?.agent),
  h("div", { class: "content" },
    h("div", { class: "title", title: item.title }, item.title),
    h("div", { class: "meta" }, projectBadge(item.project),
      h("span", {}, item.holder ? agentName(item.holder.agent) : "никто не взял"),
      h("span", {}, `поставлена ${duration(item.age_s)} назад`)),
    progress, next),
  h("div", { class: "side" }, statusPill(item), withActions ? actions(item, slot, { open, reload }) : null));
  return h("li", {}, card, slot);
}

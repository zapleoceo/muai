/** Карточка задачи: поля, действия владельца, вопросы и журнал событий. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { liveView, reasonForm } from "../view.js";

const ACTIONS = {
  continue: "Продолжить", snooze: "Подождать", pause: "Пауза", resume: "Снять паузу",
  wait_resolve: "Ожидание снято", cancel: "Отменить задачу",
};
const ANSWERABLE = ["open", "answered"];

function fields(card) {
  const item = card.item;
  const holder = item.holder
    ? [item.holder.agent, item.holder.session].filter(Boolean).join(" · ")
    : "никто";
  const pairs = [
    ["Этап", item.state_label],
    ["Держатель", holder],
    ["Ответственный", card.responsible],
    ["Возраст", duration(item.age_s)],
    ["Прогресс", item.progress_text && `${duration(item.progress_age_s)} назад: ${item.progress_text}`],
    ["Следующий шаг", item.next_step],
    ["Ждём до", card.waiting_until && `${when(card.waiting_until)} ${card.waiting_reason ?? ""}`],
    ["Проект", item.project],
    ["Заметка", card.note],
    ["ID", item.task_id],
  ];
  return h("dl", {}, ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
}

/** Кнопка раскрывает поле причины: без причины сервер действие не примет. */
function actions(card, reload) {
  if (!card.actions.length) return null;
  const { room, task_id: id } = card.item;
  const slot = h("div", {});
  const buttons = card.actions.map((action) => h("button", {
    type: "button", class: action === "cancel" ? "danger" : "", "data-action": action,
    onclick: () => {
      // подпись «Подтвердить», а не имя действия: иначе на экране две одинаковые кнопки
      const form = reasonForm("Подтвердить", "Причина", async (reason) => {
        await api.act(room, id, action, reason);
        form.reset();
        slot.replaceChildren();
        await reload();
      }, { danger: action === "cancel" });
      slot.replaceChildren(form);
      form.querySelector("input").focus();
    },
  }, ACTIONS[action]));
  return h("section", {}, h("div", { class: "toolbar" }, ...buttons), slot);
}

function question(card, entry, reload) {
  const { room, task_id: id } = card.item;
  const answers = entry.answers.map((a) => h("p", { class: "text" }, `Ответ ${when(a.at)}: ${a.text}`));
  const form = ANSWERABLE.includes(entry.status)
    ? reasonForm("Ответить", "Ответ", async (text) => {
      await api.answer(room, id, entry.qid, text);
      form.reset();
      document.activeElement?.blur();
      await reload();
    })
    : null;
  return h("li", {},
    h("p", { class: "text" }, `${entry.asked_by}, ${when(entry.asked_at)}: ${entry.question}`),
    ...answers, form);
}

function event(entry) {
  return h("li", {},
    h("span", { class: "muted" }, `${when(entry.at)} · ${entry.kind} · ${entry.agent ?? "система"}`),
    entry.text ? h("div", { class: "text" }, entry.text) : null);
}

export function taskView(root, { params }) {
  return liveView(root, () => api.task(params.room, params.taskId), (card, reload) => [
    h("h2", {}, card.item.title),
    fields(card),
    actions(card, reload),
    card.questions.length ? h("h3", {}, "Вопросы") : null,
    card.questions.length
      ? h("ul", { class: "rows" }, ...card.questions.map((q) => question(card, q, reload))) : null,
    h("h3", {}, "События"),
    h("ul", { class: "rows events" }, ...[...card.events].reverse().map(event)),
  ].filter(Boolean));
}

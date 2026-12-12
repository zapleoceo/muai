/** Карточка задачи: суть сверху, решения владельца, вопросы, ход работы; служебное — в раскрытии. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { icon } from "../icons.js";
import { invalidate } from "../store.js";
import { agentName, avatar, firstSentence, plain, projectBadge, statusPill } from "../ui.js";
import { liveView, reasonForm } from "../view.js";

const ACTIONS = {
  continue: ["Вернуть в очередь", "play"], snooze: ["Отложить", "clock"], pause: ["Пауза", "pause"],
  resume: ["Снять паузу", "play"], wait_resolve: ["Ожидание снято", "check"], cancel: ["Отменить задачу", "x"],
};
const ANSWERABLE = ["open", "answered"];
// в ходе работы показываем то, что двигает задачу; продления аренды и служебные отметки — нет
const STORY = new Set(["created", "claimed", "progress", "question", "answered", "blocked", "unblocked",
  "handoff_offer", "handoff_accept", "paused", "resumed", "done", "cancelled", "released", "waiting"]);
const KIND = {
  created: "поставлена", claimed: "взята в работу", progress: "прогресс", question: "вопрос",
  answered: "ответ", blocked: "заблокирована", unblocked: "разблокирована", handoff_offer: "предложена передача",
  handoff_accept: "передана", paused: "пауза", resumed: "продолжена", done: "готово", cancelled: "отменена",
  released: "отпущена", waiting: "ждёт",
};

function facts(card) {
  const item = card.item;
  const pairs = [
    ["Что сделано", item.progress_text && `${duration(item.progress_age_s)} назад: ${plain(item.progress_text)}`],
    ["Дальше", item.next_step && firstSentence(item.next_step, 200)],
    ["Ждём до", card.waiting_until && `${when(card.waiting_until)} ${card.waiting_reason ?? ""}`],
    ["Отвечает", card.responsible],
  ];
  return h("dl", { class: "facts" }, ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
}

function actions(card, reload) {
  if (!card.actions.length) return null;
  const { room, task_id: id } = card.item;
  const slot = h("div", {});
  const buttons = card.actions.map((action) => h("button", {
    type: "button", class: action === "cancel" ? "danger" : "", "data-action": action,
    onclick: (event) => {
      for (const other of event.currentTarget.parentNode.children) other.setAttribute("aria-pressed", String(other === event.currentTarget));
      // подпись «Подтвердить», а не имя действия: иначе на экране две одинаковые кнопки
      const form = reasonForm("Подтвердить", "Причина", async (reason) => {
        await api.act(room, id, action, reason);
        invalidate();
        slot.replaceChildren();
        await reload();
      }, { danger: action === "cancel", caption: `Причина — «${ACTIONS[action][0]}»`, hint: "Например: дубль, уже не нужно" });
      slot.replaceChildren(form);
      form.querySelector("input").focus();
    },
  }, icon(ACTIONS[action][1]), ACTIONS[action][0]));
  return h("section", {}, h("div", { class: "toolbar" }, ...buttons), slot);
}

function question(card, entry, reload) {
  const { room, task_id: id } = card.item;
  const answers = entry.answers.map((a) => h("p", { class: "text" }, h("b", {}, "Ответ: "), a.text));
  const form = ANSWERABLE.includes(entry.status)
    ? reasonForm("Ответить", "Ответ", async (text) => {
      await api.answer(room, id, entry.qid, text);
      invalidate();
      document.activeElement?.blur();
      await reload();
    })
    : null;
  return h("li", { class: "card" },
    h("p", { class: "faint" }, `${agentName(entry.asked_by)}, ${when(entry.asked_at)}`),
    h("p", { class: "text" }, entry.question), ...answers, form);
}

function story(events) {
  const shown = [...events].reverse().filter((e) => STORY.has(e.kind)).slice(0, 30);
  return h("ul", { class: "timeline" }, ...shown.map((e) => h("li", { class: ["done", "question", "claimed"].includes(e.kind) ? "key" : "" },
    h("div", { class: "when" }, `${when(e.at)} · ${KIND[e.kind] ?? e.kind} · ${e.agent ? agentName(e.agent) : "система"}`),
    e.text ? h("div", { class: "text" }, plain(e.text)) : null)));
}

function service(card) {
  const item = card.item;
  const pairs = [["ID", item.task_id], ["Комната", item.room], ["Создал", agentName(card.created_by)],
    ["Сессия", item.holder?.session], ["Аккаунт", item.holder?.account], ["Заметка", card.note],
    ["Поручение целиком", item.next_step]];
  return h("details", {}, h("summary", {}, "Служебное"),
    h("dl", { class: "facts", style: "margin-top:10px" },
      ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", { class: "faint" }, v)])));
}

export function taskView(root, { params }) {
  return liveView(root, () => api.task(params.room, params.taskId), (card, reload) => {
    const item = card.item;
    const open = card.questions.filter((q) => ANSWERABLE.includes(q.status));
    return [h("div", { class: "stack" },
      h("header", { class: "task-head" },
        h("h1", {}, item.title),
        h("div", { class: "toolbar" }, statusPill(item), projectBadge(item.project),
          h("span", { class: "project" }, avatar(item.holder?.agent), item.holder ? agentName(item.holder.agent) : "никто не взял"),
          h("span", { class: "faint" }, `поставлена ${duration(item.age_s)} назад`)),
        item.asks_owner === false && item.state === "needs_owner" ? h("p", { class: "tone-accent" }, item.state_label) : null),
      open.length ? h("section", { class: "attention" }, h("h2", { style: "margin-bottom:10px" }, "Вопрос к тебе"),
        h("ul", { class: "tasks" }, ...open.map((q) => question(card, q, reload)))) : null,
      facts(card),
      actions(card, reload),
      h("section", {}, h("h2", { style: "margin-bottom:12px" }, "Ход работы"), story(card.events)),
      service(card))];
  });
}

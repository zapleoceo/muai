/** Карточка задачи: суть сверху, решения владельца, вопросы, ход работы; служебное — в раскрытии. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { invalidate, taskData } from "../store.js";
import { agentName } from "../ui.js";
import { liveView } from "../view.js";
import { personalMark } from "./personal-mark.js";
import { watchRevisions } from "./revision.js";
import { taskAccounting } from "./task-accounting.js";
import { actions } from "./task-actions.js";
import { estimateHistory } from "./task-estimate.js";
import { handoff } from "./task-handoff.js";
import { noteForm } from "./task-note.js";
import { ANSWERABLE, otherwise, question } from "./task-question.js";
import { newest } from "./task-reread.js";
import { taskSource } from "./task-source.js";
import { story } from "./task-story.js";
import { serviceFacts, stateLine, taskSummary } from "./task-summary.js";

function service(card, item) {
  const pairs = [["ID", item.task_id], ["Комната", item.room], ["Создал", agentName(card.created_by)],
    ["Сессия", item.holder?.session], ["Аккаунт", item.holder?.account], ["Заметка", card.note],
    ["Поручение целиком", card.full_brief || item.next_step], ...serviceFacts(card, item)];
  return h("details", {"data-key": "service"}, h("summary", {}, "Служебное"),
    h("dl", { class: "facts", style: "margin-top:10px" },
      ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", { class: "faint" }, v)])),
    estimateHistory(card), taskAccounting(item));
}

export function taskView(root, { params }) {
  const view = liveView(root, () => taskData(params.room, params.taskId), (card, reload) => {
    const item = card.item.waiting_until === undefined && ["waiting", "stale_progress"].includes(card.item.state)
      ? {...card.item, waiting_until:card.waiting_until} : card.item;
    newest.set(item.room + "\n" + item.task_id, Math.max(0, ...card.events.map((event) => event.id)));
    const panel = root.closest("dialog");
    const heading = panel?.querySelector(":scope > header > h2");
    if (card.task_number && heading && panel.getAttribute("aria-label") !== "Задача №" + card.task_number) {
      heading.textContent = "Задача №" + card.task_number;
      panel.setAttribute("aria-label", heading.textContent);
    }
    const open = card.questions.filter((q) => ANSWERABLE.includes(q.status));
    const instead = card.actions.length ? card.questions.filter((q) => q.answered_instead) : [];
    return [h("div", { class: "page" },
      h("header", { class: "task-head" },
        h("h1", {}, item.title),
        h("p", { class: "meta" }, `${card.task_number && !heading ? "№" + card.task_number + " · " : ""}${item.project || "без проекта"} · поставлена ${duration(item.age_s)} назад`),
        stateLine(card, item)),
      open.length ? h("ul", { class: "bare asks" }, ...open.map((q) => question(card, q, reload))) : null,
      instead.length ? h("ul", { class: "bare" }, ...instead.map((q) => otherwise(card, q, reload))) : null,
      taskSummary(card, item),
      taskSource(card),
      handoff(card, reload),
      actions(card, reload),
      personalMark(card.personal, async (personal) => {
        try {
          await api.personalTask(item.room, item.task_id, personal);
        } catch (failure) {
          if (failure.unknown) { invalidate(); void reload(true); }
          throw failure;
        }
        invalidate();
        await reload(true);
      }),
      noteForm(item, reload),
      h("section", {}, h("h2", {}, "Ход работы"), story(card.events)),
      service(card, item))];
  });
  return {...view, destroy: watchRevisions(root, () => view.refresh({keepInput: true}))};
}

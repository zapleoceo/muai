/** Карточка задачи: состояние, вопросы владельцу, ТЗ, ход, комментарии; действия под «•••», остальное — в «Подробностях». */
import { api } from "../api.js";
import { copyNumber } from "../copy-number.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { invalidate, store, taskData } from "../store.js";
import { liveView } from "../view.js";
import { personalMark } from "./personal-mark.js";
import { watchRevisions } from "./revision.js";
import { actions } from "./task-actions.js";
import { taskDetails } from "./task-details.js";
import { handoff } from "./task-handoff.js";
import { linkForm } from "./task-link-form.js";
import { linkedCards } from "./task-linked.js";
import { closeMenuOutside, menu } from "./task-menu.js";
import { noteForm } from "./task-note.js";
import { assignment } from "./task-order.js";
import { ANSWERABLE, otherwise, question } from "./task-question.js";
import { newest } from "./task-reread.js";
import { stateLine, taskSummary } from "./task-summary.js";

export function taskView(root, { params }) {
  const closeMenus = closeMenuOutside(root);
  const view = liveView(root, async () => {
    const card = await taskData(params.room, params.taskId);
    return {...card, near: linkedCards(card)};
  }, (card, reload) => {
    const item = card.item.waiting_until === undefined && ["waiting", "stale_progress"].includes(card.item.state)
      ? {...card.item, waiting_until:card.waiting_until} : card.item;
    newest.set(item.room + "\n" + item.task_id, Math.max(0, ...card.events.map((event) => event.id)));
    const panel = root.closest("dialog");
    const heading = panel?.querySelector(":scope > header > h2");
    if (card.task_number && heading && panel.getAttribute("aria-label") !== "Задача №" + card.task_number) {
      heading.replaceChildren("Задача ", copyNumber(card.task_number, "№"));
      panel.setAttribute("aria-label", "Задача №" + card.task_number);
    }
    const open = card.questions.filter((q) => ANSWERABLE.includes(q.status));
    const instead = card.actions.length ? card.questions.filter((q) => q.answered_instead) : [];
    return [h("div", { class: "page" },
      h("header", { class: "task-head" },
        h("h1", {}, item.title),
        menu(noteForm(item, reload), actions(card, reload), linkForm(item, reload), handoff(card, reload)),
        h("p", { class: "meta" }, ...(card.task_number && !heading ? [copyNumber(card.task_number, "№"), " · "] : []), `${item.project || "без проекта"} · поставлена ${duration(item.age_s)} назад`),
        stateLine(card, item)),
      open.length ? h("ul", { class: "bare asks" }, ...open.map((q) => question(card, q, reload))) : null,
      instead.length ? h("ul", { class: "bare" }, ...instead.map((q) => otherwise(card, q, reload))) : null,
      assignment(card),
      taskSummary(card, item, reload),
      taskDetails(card, item, personalMark(card.personal, async (personal) => {
        try {
          await api.personalTask(item.room, item.task_id, personal);
        } catch (failure) {
          if (failure.unknown) { invalidate(); void reload(true); }
          throw failure;
        }
        invalidate();
        await reload(true);
      })))];
  });
  // Связи и общий PR можно добавить после первого показа карточки по прямой ссылке.
  void view.ready.then(loaded => {
    if (loaded === false || !root.isConnected || store.get("tasks").ready) return;
    requestAnimationFrame(() => {
      if (!root.isConnected) return;
      void store.current("tasks").then(() => {
        if (root.isConnected) return view.refresh({keepInput: true});
      });
    });
  });
  const unwatch = watchRevisions(root, () => view.refresh({keepInput: true}));
  return {...view, destroy: () => { closeMenus(); unwatch?.(); }};
}

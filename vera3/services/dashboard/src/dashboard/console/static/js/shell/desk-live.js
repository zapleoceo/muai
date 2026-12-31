/** Поток Пульта читает активные экраны. Виджеты рабочего стола подключаются после показа. */
import { startLive } from "../live.js";
import { refreshNames } from "../names.js";
import { invalidate, invalidateNonTaskReads, store } from "../store.js";
import { PRESENCE_EVENT } from "../views/agent-presence.js";
import { reloadArrangement } from "./arrange.js";

export function deskLive({desk, layout, refreshCard, named, visibleBoard}) {
  const repaint = learned => {
    if (learned) void Promise.all([desk.refreshVisible({all: true}), refreshCard(), visibleBoard()?.renamed()]);
  };

  async function change(topics) {
    if (topics === null || topics.has("tasks")) void refreshNames().then(repaint);
    const board = visibleBoard();
    // Карточки и вопросы не ждут чтения доски задач.
    const tasksChanged = topics?.has("tasks");
    const taskUpdate = tasksChanged ? store.topic("tasks", topics.get("tasks")) : null;
    const jobs = topics === null ? [store.topic("*")] : [...topics].filter(([topic]) => topic !== "tasks")
      .map(([topic, cursor]) => store.topic(topic, cursor));
    if (topics === null || topics.has("prefs")) jobs.push(layout.remote(), reloadArrangement());
    if (topics === null || topics.has("hub")) {
      invalidate();
      jobs.push(board?.refreshHub());
      for (const panel of document.querySelectorAll("[data-hub-live]")) panel.dispatchEvent(new Event("hubchange"));
    }
    if (topics?.has("inbox") && !topics.has("tasks")) jobs.push(board?.inboxChanged());
    if (topics === null || topics.has("tasks")) {
      if (topics === null) invalidate();
      else {
        invalidateNonTaskReads(); // Конкретные карточки инвалидирует ответ дельты.
        jobs.push(taskUpdate.then(loaded => {
          if (!loaded) invalidate();
          return loaded;
        }));
      }
      jobs.push(desk.refreshVisible(), refreshCard(), board?.changed());
    }
    if (topics?.has("presence")) {
      invalidate();
      jobs.push(board?.presenceChanged());
      dispatchEvent(new Event(PRESENCE_EVENT));
    }
    return Promise.all(jobs).then(results => !results.includes(false));
  }

  void named.then(repaint);
  startLive(change, values => {
    for (const [topic, cursor] of values) store.topic(topic, cursor, {initial: true});
  });
}

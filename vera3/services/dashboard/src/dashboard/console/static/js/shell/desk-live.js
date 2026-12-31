/** Поток соединяется сразу; чтение событий ждёт, пока активный экран откроется. */
import { startLive } from "../live.js";
import { refreshNames } from "../names.js";
import { invalidate, invalidateNonTaskReads, store } from "../store.js";
import { PRESENCE_EVENT } from "../views/agent-presence.js";
import { reloadArrangement } from "./arrange.js";

export function deskLive({desk, layout, refreshCard, visibleBoard}) {
  let paused = true, started = false, queued, hello, waiters = [];
  const repaint = learned => {
    if (learned) void Promise.all([desk.refreshVisible({all: true}), refreshCard(), visibleBoard()?.renamed()]);
  };

  async function change(topics) {
    if (paused) {
      if (topics === null) queued = null;
      else if (queued !== null) queued = new Map([...(queued ?? []), ...topics]);
      return new Promise(resolve => waiters.push(resolve));
    }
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

  function cursors(values) {
    if (paused) { hello = values; return; }
    hello = undefined;
    for (const [topic, cursor] of values) store.topic(topic, cursor, {initial: true});
  }

  startLive(change, cursors);
  return {
    pause() { paused = true; },
    resume() {
      paused = false;
      if (!started) {
        started = true;
        void refreshNames().then(repaint);
      }
      if (hello) cursors(hello);
      if (queued === undefined) return;
      const pending = queued;
      const callbacks = waiters;
      queued = undefined;
      waiters = [];
      void change(pending).then(
        result => callbacks.forEach(resolve => resolve(result)),
        () => callbacks.forEach(resolve => resolve(false)));
    },
  };
}

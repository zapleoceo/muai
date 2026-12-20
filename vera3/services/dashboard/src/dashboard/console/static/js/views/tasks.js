/** Канбан и краткий SLA. Активные карточки обновляются из хранилища.
 * Архив читается страницами при нажатии кнопки в колонке «Готово». */
import { api } from "../api.js";
import { h } from "../dom.js";
import { whenFree } from "../keyed.js";
import { daySla, groupTasks, store, taskKey } from "../store.js";
import { kanbanBoard } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null, open: ctx.open, loadCompleted });
  const completed = new Map();
  let next = null;
  let loaded = false;
  let loading = false;
  let error = null;
  let requestedCount = null;
  let waiting = false;
  let shown = false;

  function draw(state) {
    if (state.error && !state.ready) {
      root.querySelector(":scope > .load-error")?.remove();
      root.prepend(h("p", { class: "error load-error", role: "alert" }, state.error.message));
      return;
    }
    if (!state.ready) return;
    root.querySelector(":scope > .load-error")?.remove();
    if (!shown) {
      root.replaceChildren(board.root);
      shown = true;
    }
    const count = state.meta?.completedCount ?? 0;
    for (const key of completed.keys()) {
      if (state.items.has(key)) {
        completed.delete(key);
        requestedCount = null;
      }
    }
    const groups = groupTasks(state.items.values());
    groups.done = [...completed.values()];
    const canLoad = count > 0 && (!loaded || next !== null || (count !== requestedCount && count > completed.size));
    const held = board.update(groups, { count, canLoad, loaded, loading, error });
    if (held && !waiting) {
      waiting = true;
      whenFree(root, () => { waiting = false; draw(store.get("tasks")); });
    }
  }

  async function loadCompleted() {
    if (loading) return;
    const state = store.get("tasks");
    const count = state.meta?.completedCount ?? 0;
    const before = next;
    loading = true;
    error = null;
    draw(state);
    try {
      const data = await api.queueCompleted(before);
      for (const item of data.items) completed.set(taskKey(item), item);
      next = completed.size < count ? data.next ?? null : null;
      if (before === null) requestedCount = count;
      loaded = true;
    } catch (failure) {
      error = failure.message;
    } finally {
      loading = false;
      draw(store.get("tasks"));
    }
  }

  async function sla() {
    board.setSla(await daySla().catch(() => null));
    return true;
  }

  root.replaceChildren(h("p", { class: "muted" }, "Загрузка…"));
  store.subscribe("tasks", (state) => draw(state));
  sla();
  return {
    /** Фоновый сигнал уже обработало хранилище; явный вызов (кнопка, смена раздела) перечитывает. */
    refresh: ({ keepInput = false } = {}) => (keepInput ? sla() : store.refresh("tasks").then(sla)),
    aim: (params) => { if (params?.group) board.aim(params.group); },
  };
}

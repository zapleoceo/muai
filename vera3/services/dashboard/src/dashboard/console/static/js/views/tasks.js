/** Канбан и краткий SLA. Подписан на ресурс `tasks` хранилища: в сеть сам не ходит,
 * сигнал потока меняет только изменившиеся карточки. */
import { h } from "../dom.js";
import { whenFree } from "../keyed.js";
import { daySla, groupTasks, store } from "../store.js";
import { kanbanBoard } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null, open: ctx.open });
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
    const held = board.update(groupTasks(state.items.values(), { archive: true }));
    if (held && !waiting) {
      waiting = true;
      whenFree(root, () => { waiting = false; draw(store.get("tasks")); });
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

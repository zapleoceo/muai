/** Все задачи доской: ждёт тебя → новые → в работе → застряло → готово за 24 ч. */
import { api } from "../api.js";
import { loadArea } from "../area.js";
import { snapshot } from "../store.js";
import { liveView } from "../view.js";
import { kanbanBoard } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null });
  // Список «Готово» ограничен до фильтрации клиентом. В выбранной области
  // сервер применяет фильтр до лимита, иначе задачи другой области вытесняют нужные.
  async function loadBoard() {
    const data = await snapshot();
    const area = loadArea();
    if (area === "all" || !data.doneDay?.[area]) return data;
    const listed = data.groups.done.filter((item) => item.area === area).length;
    if (listed >= data.doneDay[area]) return data;
    const done = await api.queue("done", area);
    return { ...data, groups: { ...data.groups, done: done.items.filter((item) => item.closed_24h) } };
  }
  const view = liveView(root, loadBoard, ({ groups, doneDay }, reload) =>
    board.draw(groups, ctx.open, reload, doneDay));
  return {
    ...view,
    aim: (params) => {
      if (!params?.group) return;
      board.aim(params.group);
      view.refresh();
    },
  };
}

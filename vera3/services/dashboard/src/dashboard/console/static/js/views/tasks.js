/** Все задачи доской: ждёт тебя → новые → в работе → застряло → готово за 24 ч. */
import { snapshot } from "../store.js";
import { liveView } from "../view.js";
import { kanbanBoard } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null });
  const view = liveView(root, () => snapshot(), ({ groups, doneDay }, reload) =>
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

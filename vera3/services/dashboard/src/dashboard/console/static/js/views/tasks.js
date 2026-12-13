/** Все задачи доской: ждёт тебя → новые → в работе → застряло → готово за 24 ч. */
import { snapshot } from "../store.js";
import { liveView } from "../view.js";
import { kanbanBoard } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null });
  return liveView(root, () => snapshot(), ({ groups, doneDay }, reload) =>
    board.draw(groups, ctx.open, reload, doneDay));
}

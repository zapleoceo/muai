/** Все задачи доской: ждёт тебя → новые → в работе → застряло → готово за сутки. */
import { snapshot } from "../store.js";
import { liveView } from "../view.js";
import { kanbanBoard } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null });
  return liveView(root, () => snapshot(), ({ groups }, reload) => board.draw(groups, ctx.open, reload));
}

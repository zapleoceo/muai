/** Канбан и краткий SLA. Подробная статистика остаётся доступна по отдельной ссылке. */
import { daySla, snapshot } from "../store.js";
import { liveView } from "../view.js";
import { kanbanBoard } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null });
  async function loadBoard() {
    const [{ groups }, sla] = await Promise.all([snapshot({archive:true}), daySla().catch(() => null)]);
    return { groups, sla };
  }
  const view = liveView(root, loadBoard, ({ groups, sla }, _reload, mounted) =>
    board.draw(groups, sla, ctx.open, mounted));
  return {
    ...view,
    aim: (params) => {
      if (!params?.group) return;
      board.aim(params.group);
      view.refresh();
    },
  };
}

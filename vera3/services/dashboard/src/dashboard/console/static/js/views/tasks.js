/** Все задачи доской: ждёт тебя → новые → в работе → застряло → готово за 24 ч. */
import { api } from "../api.js";
import { inArea, loadArea } from "../area.js";
import { snapshot } from "../store.js";
import { liveView } from "../view.js";
import { kanbanBoard, selectedProject } from "./kanban.js";

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null });
  // Сервер фильтрует до лимита. Второй запрос нужен, только когда выбранный
  // проект или область частично (или целиком) вытеснены из общего списка.
  async function loadBoard() {
    const { groups, doneDay, doneProjects } = await snapshot();
    const area = loadArea();
    const project = selectedProject();
    const projects = doneProjects?.[area] ?? {};
    const doneCount = project === null ? doneDay?.[area]
      : Object.hasOwn(projects, project) ? projects[project] : 0;
    const base = { area, project, groups, projects, doneCount };
    if (!doneCount || (area === "all" && project === null)) return base;
    const listed = groups.done.filter((item) => inArea(item, area)
      && (project === null || (item.project || "") === project)).length;
    if (listed >= doneCount) return base;
    const page = await api.queue("done", area === "all" ? null : area, project);
    const done = page.items.filter((item) => item.closed_24h);
    return { ...base, groups: { ...groups, done }, doneCount: page.done_day[area] };
  }
  const view = liveView(root, loadBoard, ({ groups, doneCount, projects }, reload, mounted) =>
    board.draw(groups, ctx.open, reload, doneCount, projects, mounted));
  return {
    ...view,
    aim: (params) => {
      if (!params?.group) return;
      board.aim(params.group);
      view.refresh();
    },
  };
}

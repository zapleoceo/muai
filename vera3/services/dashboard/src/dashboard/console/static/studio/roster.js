/** Офис сообщает о сессиях и захватах. Профили Studio настраиваются отдельно. */
import { actorName, statusOf } from "../js/ui.js";
import { box, button, empty, h, icon, input, span, sub } from "./ui.js";

function search(ctx, key, placeholder, paint) {
  const field = input(placeholder, { type: "search", "aria-label": placeholder, value: ctx[key] || "" });
  field.oninput = () => {
    ctx[key] = field.value;
    paint(field.value.trim().toLowerCase());
  };
  field.oninput();
  return box("find", icon("search", 16), field);
}

export function structure(ctx, data) {
  if (!data.items.length) return empty("В Офисе нет открытых задач.");
  const list = box("project-list live-list");
  function paint(query) {
    const groups = new Map();
    for (const item of data.items) {
      const project = item.project || null;
      const owner = item.responsible || "Не назначен";
      const worker = item.holder ? actorName(item.holder) : "Нет захвата";
      if (![project || "Без проекта", item.task_id, item.title, owner, worker].join(" ").toLowerCase().includes(query)) continue;
      if (!groups.has(project)) groups.set(project, []);
      groups.get(project).push(button(box("copy", h("b", {}, item.title || item.task_id),
        sub("Ответственный · " + owner), sub("Исполнитель · " + worker),
        span(statusOf(item).word, "tag")), () => ctx.task(item.room, item.task_id), "record"));
    }
    list.replaceChildren(...Array.from(groups, ([name, rows]) =>
      box("tile", h("h3", {}, (name || "Без проекта") + " · " + rows.length), ...rows)));
    if (!groups.size) list.append(empty("Нет совпадений"));
  }
  return box("stack", search(ctx, "orgSearch", "Проект, задача или участник", paint), list);
}

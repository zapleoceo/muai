/** Офис сообщает о сессиях и захватах. Профили Studio настраиваются отдельно. */
import { executorLine, executorOf } from "../executor.js";
import { statusPill } from "../ui.js";
import { box, button, empty, h, icon, input, sub } from "../kit.js";

function search(ctx, key, placeholder, paint) {
  const field = input(placeholder, { type: "search", "aria-label": placeholder, value: ctx[key] || "" });
  field.oninput = () => {
    ctx[key] = field.value;
    paint(field.value.trim().toLowerCase());
  };
  field.oninput();
  return box("find", icon("search", 16), field);
}

// Только подпись на экране: ключ проекта в карточках не переписывается.
const PROJECT_TITLES = { office: "Office", vera: "Vera", muai: "muai · код Веры", aibroker: "AIbroker", sim: "SIM" };
export function projectTitle(name) {
  const key = (name || "").trim().toLowerCase();
  return key ? PROJECT_TITLES[key] || name.trim() : null;
}

export function structure(ctx, data) {
  if (!data.items.length) return empty("В Офисе нет открытых задач.");
  const list = box("project-list live-list");
  function paint(query) {
    const groups = new Map();
    for (const item of data.items) {
      const project = projectTitle(item.project);
      const person = executorOf(item);
      if (![project || "Без проекта", item.project, item.task_id, item.title, item.responsible, item.holder?.session,
        person?.name, person?.place, person?.model].join(" ").toLowerCase().includes(query)) continue;
      const key = project?.toLowerCase() ?? null;
      if (!groups.has(key)) groups.set(key, { name: project, rows: [] });
      groups.get(key).rows.push(button(box("copy", h("b", {}, item.title || item.task_id),
        person ? executorLine(person) : sub("Исполнитель не назначен"), statusPill(item)), () => ctx.task(item.room, item.task_id), "record"));
    }
    list.replaceChildren(...Array.from(groups.values(), ({ name, rows }) =>
      box("tile", h("h3", {}, (name || "Без проекта") + " · " + rows.length), ...rows)));
    if (!groups.size) list.append(empty("Нет совпадений"));
  }
  return box("stack", search(ctx, "orgSearch", "Проект, задача или участник", paint), list);
}

/** Офис сообщает о сессиях и захватах. Профили Studio настраиваются отдельно. */
import { actorName, executorLabels, statusOf } from "../js/ui.js";
import { box, button, empty, h, icon, input, span, stamp, sub } from "./ui.js";

function search(ctx, key, placeholder, paint) {
  const field = input(placeholder, { type: "search", "aria-label": placeholder, value: ctx[key] || "" });
  field.oninput = () => {
    ctx[key] = field.value;
    paint(field.value.trim().toLowerCase());
  };
  field.oninput();
  return box("find", icon("search", 16), field);
}

function taskLink(ctx, task) {
  return button(task.title || task.task_id, () => ctx.task(task.room, task.task_id), "text", "tasks");
}

function member(ctx, person) {
  const { label, online, tasks, assigned = [], done_7d, last_seen_at } = person;
  const status = tasks.length ? "В работе" : online ? "На связи" : "Вне сети";
  const details = [tasks.length && "В работе " + tasks.length, assigned.length && "Назначено " + assigned.length,
    "Закрыто за 7 дней · " + done_7d].filter(Boolean);
  const line = box("copy", h("b", {}, label), sub(details.join("  ·  ")));
  const tasksByKey = new Map();
  const key = t => JSON.stringify([t.room, t.task_id]);
  for (const task of tasks) tasksByKey.set(key(task), [task, "В работе"]);
  for (const task of assigned) {
    const id = key(task);
    tasksByKey.set(id, [task, tasksByKey.has(id) ? "Исполняет и отвечает" : "Ответственность"]);
  }
  const links = Array.from(tasksByKey.values(), ([task, role]) =>
    box("stack", sub(role), taskLink(ctx, task)));
  const badge = span(status, "tag " + (tasks.length || online ? "ok" : ""));
  const time = last_seen_at && sub("Последняя активность · " + stamp(last_seen_at));
  if (!links.length) {
    if (time) line.append(time);
    return box("record", icon("exec", 18), line, badge);
  }
  return h("details", {}, h("summary", { class: "record" }, icon("down", 18), line, badge),
    box("stack tile", ...links, time));
}

export function roster(ctx, data) {
  const people = executorLabels(data.executors);
  if (!people.length) return empty("За последние 7 дней Офис не зафиксировал исполнителей.");
  const list = box("live-list");
  const engaged = p => p.tasks.length > 0;
  const current = p => engaged(p) || p.online || p.assigned?.length;
  function paint(query) {
    const matched = people.filter(p => [p.label, ...p.tasks.map(t => t.title), ...(p.assigned || []).map(t => t.title)]
      .join(" ").toLowerCase().includes(query));
    const live = matched.filter(current);
    const past = matched.filter(p => !current(p));
    list.replaceChildren(...live.map(p => member(ctx, p)));
    if (past.length) {
      const history = h("details", { open: !!query },
        h("summary", { class: "record" }, icon("clock", 17), "Вне сети без задач · " + past.length),
        ...past.map(p => member(ctx, p)));
      list.append(history);
    }
    if (!matched.length) list.append(empty("Нет совпадений"));
  }
  const count = (label, n) => box("tile", sub(label), h("h2", {}, String(n)));
  return box("stack",
    box("metrics", count("На связи", people.filter(p => p.online).length),
      count("В работе", people.filter(engaged).length), count("За 7 дней", people.length)),
    search(ctx, "staffSearch", "Найти исполнителя или задачу", paint), list);
}

export function structure(ctx, data) {
  if (!data.items.length) return empty("В Офисе нет открытых задач.");
  const list = box("stack live-list");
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

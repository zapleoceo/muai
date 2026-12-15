/** Исполнители: кто сейчас работает и над чем, и один график — кто сколько сделал за неделю. */
import { bars } from "../charts.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { overviewData } from "../store.js";
import { agentColor, executorLabels, since } from "../ui.js";
import { liveView } from "../view.js";

function lead(executors) {
  const busy = executors.filter((e) => e.tasks.length).length;
  const online = executors.filter((e) => e.online).length;
  return h("header", { class: "lead small" },
    h("h1", {}, `С задачами в аренде — ${busy} из ${executors.length}`),
    h("p", {}, `На связи за последние 15 минут — ${online}`));
}

function workList(e, open) {
  const key = (t) => JSON.stringify([t.room, t.task_id]);
  const rows = new Map(e.tasks.map((t) => [key(t), [t, "Держит"]]));
  for (const task of e.assigned ?? []) {
    const id = key(task);
    rows.set(id, [task, rows.has(id) ? "Держит и отвечает" : "Отвечает"]);
  }
  if (!rows.size) return null;
  return h("ul", { class: "bare" }, ...[...rows.values()].map(([task, role]) =>
    h("li", { "data-key": key(task) }, h("button", {
      type: "button", class: "row-link", onclick: () => open("task", { room: task.room, taskId: task.task_id }),
    }, h("span", { class: "row-title" }, task.title), h("span", { class: "status" }, role)))));
}

function person(e, open) {
  const seen = e.online ? "на связи" : e.last_seen_at
    ? `активность ${duration(since(e.last_seen_at))} назад` : "нет недавней активности";
  return h("li", { class: "person", "data-key": JSON.stringify([e.agent, e.session]), "data-agent": e.agent, "data-session": e.session },
    h("p", {}, h("b", {}, e.label), " ", h("span", { class: e.online ? "tone-good" : "faint" }, seen)),
    workList(e, open));
}

function weekChart(executors) {
  const items = executors.filter((e) => e.done_7d > 0).sort((a, b) => b.done_7d - a.done_7d)
    .map((e) => ({ label: e.label, value: e.done_7d, hint: "сделано за неделю", color: agentColor(e.label) }));
  if (!items.length) return null;
  return h("section", {}, h("h2", {}, "Закрытия за неделю"),
    bars({ caption: "Сделано задач за неделю по исполнителям", items }));
}

export function executorsView(root, { open }) {
  return liveView(root, overviewData, (overview) => {
    const people = executorLabels(overview.executors);
    if (!people.length) return [h("div", { class: "page" }, h("p", { class: "muted" }, "За неделю нет данных об активности исполнителей."))];
    return [h("div", { class: "page" }, lead(people),
      h("ul", { class: "bare people" }, ...people.map((e) => person(e, open))),
      weekChart(people))];
  });
}

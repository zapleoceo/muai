/** Исполнители: кто сейчас работает и над чем, и один график — кто сколько сделал за неделю. */
import { bars } from "../charts.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { patchChildren } from "../patch.js";
import { overviewData } from "../store.js";
import { agentColor, executorLabels, since } from "../ui.js";
import { liveView } from "../view.js";

function lead(executors) {
  const busy = executors.filter((e) => e.tasks.length).length;
  const online = executors.filter((e) => e.online).length;
  return h("header", { class: "lead small" },
    h("h1", {}, `Исполнители в работе · ${busy}`),
    h("p", {}, `На связи за 15 минут · ${online}  /  За 7 дней · ${executors.length}`));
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
    }, h("span", { class: "row-title" }, task.title || task.task_id), h("span", { class: "status" }, role)))));
}

function person(e, open) {
  const seen = e.online ? "на связи" : e.last_seen_at
    ? `активность ${duration(since(e.last_seen_at))} назад` : "нет недавней активности";
  const links = workList(e, open);
  const title = h(links ? "summary" : "div", { class: "executor-name" },
    h("b", {}, e.label), " ", h("span", { class: e.online ? "tone-good" : "faint" }, seen),
    h("span", { class: "faint" }, [
      e.tasks.length && "В работе · " + e.tasks.length,
      e.assigned?.length && "Назначено · " + e.assigned.length,
      e.done_7d != null && "Закрыто за 7 дней · " + e.done_7d,
    ].filter(Boolean).join("   ")));
  const activity = e.last_seen_at && h("small", {}, "Последняя активность · " + when(e.last_seen_at));
  return h("li", { class: "person", "data-key": JSON.stringify([e.agent, e.session]), "data-agent": e.agent, "data-session": e.session },
    links ? h("details", {}, title, links, activity) : h("div", { title: e.last_seen_at ? when(e.last_seen_at) : "" }, title));
}

function weekChart(executors) {
  const items = executors.filter((e) => e.done_7d > 0).sort((a, b) => b.done_7d - a.done_7d)
    .map((e) => ({ label: e.label, value: e.done_7d, hint: "сделано за неделю", color: agentColor(e.label) }));
  if (!items.length) return null;
  return h("section", {}, h("h2", {}, "Закрытия за неделю"),
    bars({ caption: "Сделано задач за неделю по исполнителям", items }));
}

export function executorsView(root, { open, params }) {
  let people = [];
  const placeholder = "Найти исполнителя или задачу";
  let term = params?.search || "";

  function list() {
    const query = term.trim().toLowerCase();
    const matched = people.filter(e => [
      e.label, ...e.tasks.map(t => t.title || t.task_id), ...(e.assigned || []).map(t => t.title || t.task_id),
    ].join(" ").toLowerCase().includes(query));
    const active = e => e.online || e.tasks.length || e.assigned?.length;
    const rows = items => h("ul", { class: "bare people" }, ...items.map(e => person(e, open)));
    const past = matched.filter(e => !active(e));
    return [
      rows(matched.filter(active)),
      past.length > 0 && (query ? rows(past) : h("details", {},
        h("summary", {}, "Вне сети без задач · " + past.length), rows(past))),
      !matched.length && h("p", { class: "muted" }, people.length ? "Нет совпадений" : "За неделю нет данных об активности исполнителей."),
      weekChart(matched),
    ].filter(Boolean);
  }

  function filter() {
    const results = root.querySelector(".executor-results");
    if (results) patchChildren(results, list());
  }
  const view = liveView(root, overviewData, overview => {
    people = executorLabels(overview.executors);
    const search = h("input", { type: "search", placeholder, "aria-label": placeholder, value: term,
      oninput: event => { term = event.currentTarget.value; filter(); } });
    return [h("div", { class: "page executor-page" }, lead(people), search,
      h("div", { class: "executor-results" }, ...list()))];
  });
  return { ...view, aim: ({ search }) => {
    term = search || "";
    const field = root.querySelector("input[type=search]");
    if (field) field.value = term;
    filter();
    return view.refresh({ keepInput: true });
  } };
}

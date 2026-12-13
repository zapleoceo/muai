/** Исполнители: кто сейчас работает и над чем, и один график — кто сколько сделал за неделю. */
import { bars } from "../charts.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { snapshot } from "../store.js";
import { agentColor, agentName, plural, since } from "../ui.js";
import { liveView } from "../view.js";

const SHOWN_TASKS = 2;
const STATE = {
  busy: { word: "работает", tone: "good" },
  online: { word: "на связи, без задач", tone: "neutral" },
  offline: { word: "не на связи", tone: "neutral" },
};

function lead(executors) {
  const busy = executors.filter((e) => e.state === "busy").length;
  const title = busy ? `${plural(busy, "Работает", "Работают", "Работают")} ${busy} из ${executors.length}` : "Сейчас никто не работает";
  return h("header", { class: "lead small" }, h("h1", {}, title));
}

function person(e, open) {
  const state = STATE[e.state];
  const seen = e.state === "offline" && e.last_seen_at ? `, был ${duration(since(e.last_seen_at))} назад` : "";
  const more = e.tasks.length - SHOWN_TASKS;
  const work = e.tasks.slice(0, SHOWN_TASKS).map((t) => h("li", {}, h("button", {
    type: "button", class: "row-link", onclick: () => open("task", { room: t.room, taskId: t.task_id }),
  }, h("span", { class: "row-title" }, t.title))));
  return h("li", { class: "person", "data-agent": e.agent },
    h("p", {}, h("b", {}, agentName(e.agent)), " ", h("span", { class: `status tone-${state.tone}` }, state.word + seen)),
    work.length ? h("ul", { class: "plain" }, ...work) : null,
    more > 0 ? h("p", { class: "faint" }, `и ещё ${more}`) : null);
}

function weekChart(executors) {
  const items = executors.filter((e) => e.done_7d > 0).sort((a, b) => b.done_7d - a.done_7d)
    .map((e) => ({ label: agentName(e.agent), value: e.done_7d, hint: "сделано за неделю", color: agentColor(e.agent) }));
  if (!items.length) return null;
  return h("section", {}, h("h2", {}, `Больше всех за неделю сделал ${items[0].label}`),
    bars({ caption: "Сделано задач за неделю по исполнителям", items }));
}

export function executorsView(root, { open }) {
  return liveView(root, () => snapshot(), ({ overview }) => {
    const people = overview.executors;
    if (!people.length) return [h("div", { class: "page" }, h("p", { class: "muted" }, "За неделю никто не работал."))];
    return [h("div", { class: "page" }, lead(people),
      h("ul", { class: "plain people" }, ...people.map((e) => person(e, open))),
      weekChart(people))];
  });
}

/** Исполнители карточками: на связи ли, что держит сейчас, сколько сделал и когда работал. */
import { strip } from "../charts.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { icon } from "../icons.js";
import { snapshot } from "../store.js";
import { agentName, avatar, since } from "../ui.js";
import { liveView } from "../view.js";

const SHOWN_TASKS = 4;
const STATE = {
  busy: { word: "работает", tone: "good", icon: "play" },
  online: { word: "на связи", tone: "accent", icon: "check" },
  offline: { word: "не на связи", tone: "neutral", icon: "clock" },
};

function hours(generatedAt, count) {
  const end = new Date(`${generatedAt}Z`);
  end.setMinutes(0, 0, 0);
  return Array.from({ length: count }, (_, i) => {
    const at = new Date(end.getTime() - (count - 1 - i) * 3600 * 1000);
    return `${String(at.getHours()).padStart(2, "0")}:00`;
  });
}

function person(e, labels, open) {
  const state = STATE[e.state];
  const seen = e.state === "offline" && e.last_seen_at ? ` · был ${duration(since(e.last_seen_at))} назад` : "";
  const more = e.tasks.length - SHOWN_TASKS;
  const work = e.tasks.length
    ? h("ul", {}, ...e.tasks.slice(0, SHOWN_TASKS).map((t) => h("li", {}, h("a", {
      href: "#", class: "plain-link", onclick: (ev) => { ev.preventDefault(); open("task", { room: t.room, taskId: t.task_id }); },
    }, t.title))), more > 0 ? h("li", { class: "faint" }, `и ещё ${more}`) : null)
    : h("p", { class: "faint" }, "Сейчас задач не держит");
  return h("section", { class: "card person", "data-agent": e.agent },
    h("header", {}, avatar(e.agent, { big: true }),
      h("div", {}, h("h2", {}, agentName(e.agent)),
        h("span", { class: `status tone-${state.tone}` }, icon(state.icon), state.word + seen))),
    h("p", { class: "muted" }, h("b", { style: "color:var(--text)" }, String(e.done_7d)), " задач сделано за неделю"),
    work,
    h("div", {}, h("p", { class: "faint" }, "Активность за сутки"),
      strip({ values: e.activity, labels, caption: `Активность ${agentName(e.agent)} по часам` })));
}

export function executorsView(root, { open }) {
  return liveView(root, () => snapshot(), ({ overview }) => {
    const labels = hours(overview.generated_at, 24);
    return [h("div", { class: "stack" },
      overview.executors.length
        ? h("div", { class: "people" }, ...overview.executors.map((e) => person(e, labels, open)))
        : h("p", { class: "empty" }, "За неделю никто не работал."),
      h("p", { class: "faint" }, "Квоты и готовность к новым задачам появятся, когда исполнители начнут регистрироваться в Офисе."))];
  });
}

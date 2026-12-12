/** Сводка: сверху то, что ждёт владельца, ниже что идёт и что сделано, затем графики. */
import { h } from "../dom.js";
import { columns, bars } from "../charts.js";
import { icon } from "../icons.js";
import { snapshot } from "../store.js";
import { colorOf } from "../ui.js";
import { liveView } from "../view.js";
import { taskRow } from "./task_row.js";

const ATTENTION_LIMIT = 3;

function hourLabel(iso) {
  const at = new Date(`${iso}Z`);
  return `${String(at.getHours()).padStart(2, "0")}:00`;
}

function tile(value, caption, iconName, tone, onclick) {
  return h("button", { type: "button", class: "tile", onclick, "data-tile": caption },
    h("b", { class: tone ? `tone-${tone}` : "" }, String(value)),
    h("span", {}, icon(iconName), caption));
}

function slaTile(sla, open) {
  const share = sla.share_pct === null ? null : Math.round(sla.share_pct);
  const node = tile(share === null ? "—" : `${share}%`, "взято за 15 с за сутки", "gauge",
    share === null ? "" : share >= sla.target_pct ? "good" : "serious", () => open("sla"));
  const bar = h("div", { class: "bar" }, h("i", {}));
  bar.firstChild.style.width = `${share ?? 0}%`;
  bar.firstChild.style.background = share !== null && share >= sla.target_pct ? "var(--good)" : "var(--serious)";
  node.append(bar);
  return node;
}

function attention(items, ctx) {
  const shown = items.slice(0, ATTENTION_LIMIT);
  const more = items.length - shown.length;
  return h("section", { class: "attention", "aria-label": "Ждёт тебя" },
    h("div", { class: "section-head" }, h("h2", {}, "Ждёт тебя", h("span", { class: "count" }, String(items.length)))),
    items.length
      ? h("ul", { class: "tasks" }, ...shown.map((item) => taskRow(item, { ...ctx, withActions: true, compact: true })))
      : h("p", { class: "muted" }, "Ничего не ждёт твоего решения."),
    more > 0 ? h("button", { type: "button", class: "ghost", onclick: () => ctx.open("tasks") }, `Ещё ${more} — открыть все`) : null);
}

function flowChart(flow) {
  return h("section", { class: "card" },
    h("h2", {}, "Поток задач за сутки"),
    h("p", { class: "faint" }, "Сколько задач ставили и закрывали каждый час"),
    columns({
      caption: "Поток задач за сутки по часам",
      labels: flow.map((f) => hourLabel(f.hour)),
      tick: (i) => (i % 6 === 0 || i === flow.length - 1 ? hourLabel(flow[i].hour) : null),
      series: [
        { label: "поставлено", color: "var(--s1)", values: flow.map((f) => f.created) },
        { label: "закрыто", color: "var(--s3)", values: flow.map((f) => f.done) },
      ],
    }));
}

function projectChart(projects) {
  return h("section", { class: "card" },
    h("h2", {}, "Открытые задачи по проектам"),
    h("p", { class: "faint" }, "Где сейчас больше всего работы"),
    projects.length
      ? bars({ caption: "Открытые задачи по проектам",
        items: projects.map((p) => ({ label: p.project, value: p.open, color: colorOf(p.project), hint: "открыто" })) })
      : h("p", { class: "muted" }, "Открытых задач нет."));
}

export function homeView(root, ctx) {
  return liveView(root, () => snapshot(), ({ groups, overview, sla }, reload) => {
    const online = overview.executors.filter((e) => e.state !== "offline").length;
    const tasks = (group) => () => ctx.open("tasks", { group });
    return [h("div", { class: "stack" },
      attention(groups.me, { ...ctx, reload }),
      h("div", { class: "tiles" },
        tile(groups.stuck.length, "застряло", "alert", groups.stuck.length ? "serious" : "", tasks("stuck")),
        tile(groups.work.length, "идёт сейчас", "play", "", tasks("work")),
        tile(groups.done.length, "сделано за сутки", "check", "good", tasks("done")),
        slaTile(sla, ctx.open),
        tile(`${online}/${overview.executors.length}`, "исполнителей на связи", "users", "", () => ctx.open("executors"))),
      h("div", { class: "charts" }, flowChart(overview.flow), projectChart(overview.projects)))];
  });
}

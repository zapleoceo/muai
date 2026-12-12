/** Все задачи по порядку решения: ждёт тебя → застряло → идёт → сделано сегодня. */
import { bars } from "../charts.js";
import { h } from "../dom.js";
import { snapshot } from "../store.js";
import { GROUPS, agentColor, agentName } from "../ui.js";
import { liveView } from "../view.js";
import { taskRow } from "./task_row.js";

function byExecutor(groups) {
  const counts = new Map();
  for (const item of [...groups.me, ...groups.stuck, ...groups.work]) {
    const who = item.holder?.agent ?? "";
    counts.set(who, (counts.get(who) ?? 0) + 1);
  }
  return [...counts].sort((a, b) => b[1] - a[1]).map(([agent, value]) => ({
    label: agent ? agentName(agent) : "никто не взял",
    value, hint: "открытых задач",
    color: agent ? agentColor(agent) : "var(--line-strong)",
  }));
}

export function tasksView(root, ctx) {
  const first = ctx.params?.group;
  let scrolled = false;
  return liveView(root, () => snapshot(), ({ groups }, reload) => {
    const sections = GROUPS.filter(([id]) => groups[id].length || id === "me").map(([id, title]) =>
      h("section", { "data-group": id },
        h("div", { class: "section-head" }, h("h2", {}, title, h("span", { class: "count" }, String(groups[id].length)))),
        groups[id].length
          ? h("ul", { class: "tasks" }, ...groups[id].map((item) => taskRow(item, { ...ctx, reload, withActions: id === "me" || id === "stuck" })))
          : h("p", { class: "muted" }, "Ничего не ждёт твоего решения.")));
    const chart = h("section", { class: "card" },
      h("h2", {}, "Кто чем занят"), h("p", { class: "faint" }, "Открытые задачи по исполнителям"),
      bars({ caption: "Открытые задачи по исполнителям", items: byExecutor(groups) }));
    const out = [h("div", { class: "stack" }, chart, ...sections)];
    if (first && !scrolled) {
      scrolled = true;
      queueMicrotask(() => root.querySelector(`[data-group="${first}"]`)?.scrollIntoView({ block: "start" }));
    }
    return out;
  });
}

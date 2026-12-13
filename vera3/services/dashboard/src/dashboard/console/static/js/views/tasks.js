/** Все задачи по порядку решения: ждёт тебя → застряло → идёт → сделано за сутки. */
import { h } from "../dom.js";
import { snapshot } from "../store.js";
import { GROUPS } from "../ui.js";
import { liveView } from "../view.js";
import { taskRow } from "./task_row.js";

const EMPTY_ME = "Ничего не ждёт тебя";

export function tasksView(root, ctx) {
  const first = ctx.params?.group;
  let scrolled = false;
  return liveView(root, () => snapshot(), ({ groups }, reload) => {
    const sections = GROUPS.filter(([id]) => groups[id].length).map(([id, title]) =>
      h("section", { "data-group": id },
        h("h2", { class: "section-head" }, title, h("span", { class: "count" }, String(groups[id].length))),
        h("ul", { class: "rows tasks" }, ...groups[id].map((item) => taskRow(item, { ...ctx, reload, withActions: id === "me" || id === "stuck" })))));
    if (!groups.me.length) sections.unshift(h("p", { class: "muted", "data-group": "me" }, EMPTY_ME));
    if (first && !scrolled) {
      scrolled = true;
      queueMicrotask(() => root.querySelector(`[data-group="${first}"]`)?.scrollIntoView({ block: "start" }));
    }
    return [h("div", { class: "page" }, ...sections)];
  });
}

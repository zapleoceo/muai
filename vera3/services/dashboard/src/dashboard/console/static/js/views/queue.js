/** Очередь: задача — одна строка (этап, название, возраст, прогресс, держатель, шаг). */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { liveView } from "../view.js";

const TABS = [["work", "В работе"], ["me", "Нужен я"], ["done", "Готовые"]];

function row(item, open) {
  const progress = item.progress_text
    ? `${duration(item.progress_age_s)} назад: ${item.progress_text}`
    : "прогресса нет";
  const holder = item.holder ? item.holder.agent : "никто";
  return h("li", {}, h("button", {
    class: "row", type: "button", "data-task": item.task_id,
    onclick: () => open("task", { room: item.room, taskId: item.task_id }),
  },
  h("span", { class: `stage ${item.state}`, title: item.state_label }, item.state_label),
  h("span", { class: "title", title: item.title }, item.title),
  h("span", { class: "age muted", title: "возраст задачи" }, duration(item.age_s)),
  h("span", { class: "progress muted", title: progress }, progress),
  h("span", { class: "holder", title: item.holder?.session ?? "" }, holder),
  h("span", { class: "next muted", title: item.next_step ?? "" }, item.next_step)));
}

export function queueView(root, { open }) {
  let tab = "work";
  const view = liveView(root, () => api.queue(tab), (data) => {
    const tabs = h("div", { class: "toolbar", role: "group", "aria-label": "Фильтр" },
      ...TABS.map(([id, title]) => h("button", {
        type: "button", "aria-pressed": id === tab,
        onclick: () => { tab = id; view.refresh(); },
      }, `${title} · ${data.counts[id] ?? 0}`)));
    const list = data.items.length
      ? h("ul", { class: "rows" }, ...data.items.map((item) => row(item, open)))
      : h("p", { class: "muted" }, "Пусто");
    return [tabs, list];
  });
  return view;
}

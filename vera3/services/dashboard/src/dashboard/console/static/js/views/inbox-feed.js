/** Подробности обработки открыты только на стойке входящих в Виртуальном офисе. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { parseUtc, when } from "../format.js";
import { reconcile } from "../keyed.js";
import { icon } from "../kit.js";
import { store } from "../store.js";
import { agentName } from "../ui.js";
import { visibleInbox } from "./inbox-visibility.js";

const STATE_TEXT = { pending: "ждёт", active: "идёт", done: "готово", skipped: "нет записи", failed: "сбой" };
const hourMinute = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });

store.define("inboxFeed", {
  topics: ["inbox_feed", "inbox", "tasks"],
  keyOf: (row) => String(row.id),
  async load(_params, etag) {
    const data = await api.inboxFeed(etag || "");
    if (data.unchanged) return { unchanged: true, cursor: data.etag };
    return { items: data.items, cursor: data.etag };
  },
});

const seconds = (ms) => (ms < 1000 ? `${ms} мс` : `${(ms / 1000).toFixed(1).replace(".", ",")} с`);

function chip(step) {
  const note = step.ms != null ? seconds(step.ms) : STATE_TEXT[step.state];
  const node = h("li", { class: "feed-step", "data-state": step.state, "data-step": step.step },
    h("b", {}, step.label), h("small", {}, note),
    step.detail && h("small", { class: "feed-step-detail" }, step.detail));
  if (step.optional) node.dataset.optional = "";
  return node;
}

function details(item) {
  const task = item.task;
  return h("div", { class: "feed-details" },
    h("div", { class: "feed-origin" }, item.source,
      item.received_at && h("time", { dateTime: item.received_at }, "Получено " + when(item.received_at))),
    item.outcome.reason && item.outcome.reason !== item.outcome.label &&
      h("span", { class: "feed-reason" }, item.outcome.reason),
    task && h("div", { class: "feed-task" },
      h("a", { href: "#task:" + encodeURIComponent(task.room) + ":" + encodeURIComponent(task.id) }, "Открыть карточку"),
      h("span", {}, task.state, task.holder && " · " + agentName(task.holder), task.reason && " · " + task.reason)),
    h("ol", { class: "feed-steps", "aria-label": "Шаги обработки" }, ...item.steps.map(chip)));
}

function line(item) {
  const result = item.outcome;
  const reason = result.reason && result.reason !== result.label ? result.reason : "";
  return h("li", { class: "feed-row", "data-status": item.status, "data-sla": item.sla_state ?? "" },
    h("details", {},
      h("summary", {},
        h("span", { class: "feed-summary" },
          h("strong", { class: "feed-title", title: item.title }, item.title),
          h("span", { class: "feed-result", title: [result.label, reason].filter(Boolean).join(" · ") },
            result.label, reason && h("span", { class: "feed-reason" }, " · " + reason)),
          result.actor && h("span", { class: "feed-author", title: "Выполнил: " + agentName(result.actor) }, agentName(result.actor)),
          result.at && h("time", { class: "feed-time", dateTime: result.at, title: when(result.at) },
            hourMinute.format(parseUtc(result.at)))),
        icon("next", 14)),
      details(item)));
}

export function inboxActivity(root) {
  const list = h("ol", { class: "feed-list", "aria-live": "off" });
  const empty = h("p", { class: "feed-empty muted" }, "Загрузка…");
  const more = h("button", { type: "button", class: "feed-newer", hidden: true });
  const search = h("input", {type:"search", class:"vo-search", placeholder:"Найти входящее", "aria-label":"Найти входящее",
    oninput:() => { list.scrollTop = 0; if (latest) draw(true); }});
  const section = h("section", {class:"vo-arrivals", "aria-label":"Ход обработки входящих"},
    h("header", {}, h("h4", {}, "Ход обработки входящих"), more), search, empty, list);
  let latest = null;
  let waiting = 0;
  const shown = new Set();
  // all=false: прокручено вниз — показываем только уже видимые строки, новые ждут под счётчиком.
  const draw = (all) => {
    const term = search.value.trim().toLowerCase();
    const matching = [...latest.items.values()].filter(row => !term ||
      [row.title, row.source, row.outcome.label, row.outcome.reason, row.task?.id]
        .some(value => value && String(value).toLowerCase().includes(term)));
    const rows = all ? matching : matching.filter(row => shown.has(String(row.id)));
    waiting = matching.length - rows.length;
    empty.hidden = !!rows.length && !latest.error;
    empty.textContent = latest.error ? "Не удалось обновить входящие." : term ? "Не найдено." : "Входящих пока нет";
    reconcile(list, rows, { key: (row) => String(row.id), sig: (row) => JSON.stringify(row), create: line });
    shown.clear();
    for (const row of rows) shown.add(String(row.id));
    more.hidden = !waiting;
    more.textContent = `Новых: ${waiting}`;
  };
  more.onclick = () => { list.scrollTop = 0; draw(true); };
  list.addEventListener("scroll", () => { if (list.scrollTop < 4 && latest && waiting) draw(true); });
  const stop = visibleInbox("inboxFeed", root, (state) => {
    const first = latest === null;
    latest = state;
    draw(first || list.scrollTop < 4);
  });
  return {root:section, stop, refresh:() => store.reread("inboxFeed")};
}

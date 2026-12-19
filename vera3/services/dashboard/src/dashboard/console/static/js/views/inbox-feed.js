/** Лента входящих дашборда (T1 §13.3, K4): каждое входящее и его шаги на глазах.
 * Ресурс `inboxFeed` хранилища, правка строк по ключу; один узел на всё приложение, поэтому
 * перерисовка дашборда его не пересоздаёт. Единственная точка подключения: `inboxFeedWidget()`. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { reconcile } from "../keyed.js";
import { store } from "../store.js";

const STATE_TEXT = { pending: "ждёт", active: "идёт", done: "готово", skipped: "нет", failed: "сбой" };

store.define("inboxFeed", {
  topics: ["inbox_feed"],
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
  const node = h("li", { class: "feed-step", "data-state": step.state, "data-step": step.step,
    title: [step.label, step.detail].filter(Boolean).join(": ") },
  h("b", {}, step.label), h("small", {}, note));
  if (step.optional) node.dataset.optional = "";
  return node;
}

function line(item) {
  const age = item.received_at ? new Date(`${item.received_at}Z`).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" }) : "";
  return h("li", { class: "feed-row", "data-status": item.status, "data-sla": item.sla_state ?? "" },
    h("p", { class: "feed-title", title: item.title }, h("small", {}, [age, item.source].filter(Boolean).join(" · ")), item.title),
    h("ol", { class: "feed-steps", "aria-label": "Шаги обработки" }, ...item.steps.map(chip)));
}

let widget = null;

/** Дашборд при перерисовке переносит узел в новое дерево: список после этого теряет прокрутку. */
let savedTop = 0;
let listNode = null;

export function inboxFeedWidget() {
  if (widget) {
    queueMicrotask(() => { if (listNode.scrollTop !== savedTop) listNode.scrollTop = savedTop; });
    return widget;
  }
  const list = h("ol", { class: "feed-list", "aria-live": "off" });
  const empty = h("p", { class: "feed-empty muted" }, "Загрузка…");
  const more = h("button", { type: "button", class: "feed-newer", hidden: true });
  widget = h("section", { class: "inbox-feed", "data-key": "inbox-feed", "data-draft": "", "aria-label": "Лента входящих" },
    h("h2", {}, "Входящие"), more, empty, list);
  listNode = list;
  list.addEventListener("scroll", () => { savedTop = list.scrollTop; });
  let latest = null;
  let waiting = 0;
  const shown = new Set();
  // all=false: прокручено вниз — показываем только уже видимые строки, новые ждут под счётчиком.
  const draw = (all) => {
    const rows = [...latest.items.values()].filter((row) => all || shown.has(String(row.id)));
    empty.hidden = Boolean(latest.items.size);
    empty.textContent = latest.error && !latest.items.size ? "Лента недоступна" : "Входящих пока нет";
    reconcile(list, rows, { key: (row) => String(row.id), sig: (row) => JSON.stringify(row), create: line });
    shown.clear();
    for (const row of rows) shown.add(String(row.id));
    if (all) waiting = 0;
    more.hidden = !waiting;
    more.textContent = `Новых: ${waiting}`;
  };
  more.onclick = () => { list.scrollTop = 0; draw(true); };
  list.addEventListener("scroll", () => { if (list.scrollTop < 4 && latest && waiting) draw(true); });
  store.subscribe("inboxFeed", (state, diff) => {
    const first = latest === null;
    latest = state;
    if (first || list.scrollTop < 4) return draw(true);
    waiting = [...state.items.keys()].filter((key) => !shown.has(key)).length;
    draw(false);
  });
  return widget;
}

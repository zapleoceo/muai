/** Vera OS: стол с доком, верхняя панель, адрес в #hash, карточка задачи, живые обновления, выход. */
import { studioContext } from "./views/context.js";
import { newTask } from "./views/office.js";
import { back, modal, toast } from "./kit.js";
import { APPS, appOf, parseRoute } from "./apps.js";
import { startLive } from "./live.js";
import { closeRouted } from "./controls/sheet.js";
import { topBar } from "./shell/bar.js";
import { widgets } from "./shell/desktop.js";
import { desktop } from "./shell/desk.js";
import { api } from "./api.js";
import { createLayout } from "./shell/layout.js";
import { arrange, reloadArrangement } from "./shell/arrange.js";
import { watchSignOut } from "./signout.js";
import { refreshNames } from "./names.js";
import { invalidate, invalidateNonTaskReads, invalidateTask, store } from "./store.js";
import { eventView } from "./views/inbox-message.js";
import { PRESENCE_EVENT } from "./views/agent-presence.js";
import { taskView } from "./views/task.js";
import { returnCard } from "./return-card.js";

// An inspector can restore a previous body from its back stack. Keep each
// card's address and refresh callback with that body.
const cards = new WeakMap();
const shownCard = panel => panel?.open && panel.lastElementChild ? cards.get(panel.lastElementChild) : undefined;

/** Карточка задаёт адрес только в активном окне. */
function routeKey() {
  const id = desk.focus();
  const w = desk.windows.get(id);
  if (!w) return "";
  const card = shownCard(w.panel);
  if (card) return card.key;
  return w.routeKey ?? w.section;
}

function mark() {
  const key = routeKey();
  history.replaceState(null, "", key ? `#${key}` : location.pathname + location.search);
}

/** Наши экраны зовут `open("task", {room, taskId})`, `open("tasks", {group})` и `open("new-task")`. */
function officeOpen(id, params = {}) {
  if (id === "task") openTask(params.room, params.taskId);
  else if (id === "new-task") newTask(ctx);
  else desk.open(appOf(id) ?? "office", id, params);
}

// Only direct links need a new host. Keep the source list, its filters and drafts mounted.
function detail(key, section, title, mount, task = null) {
  if (!desk.focus()) desk.open("office", section);
  const panel = desk.windows.get(desk.focus()).panel;
  if (shownCard(panel)?.key === key) return;
  const previous = panel.trail?.at(-1)?.nodes.at(-1);
  if (cards.get(previous)?.key === key) {
    back();
    mark();
    return;
  }
  const root = modal(title);
  root.classList.add("ov");
  root.dataset.card = key;
  cards.set(root, { key, view: mount(root), task });
  mark();
}

function openTask(room, taskId) {
  detail("task:" + room + ":" + taskId, "tasks", "Задача " + taskId,
    root => taskView(root, { params: { room, taskId }, open: officeOpen }), { room, taskId });
}

function openEvent(id) {
  detail("event:" + id, "inbox", "Сообщение", root => eventView(root, id));
}

async function refreshCard() {
  const visible = [...desk.windows.values()].filter(w => !w.el.hidden);
  const opened = visible.map(w => shownCard(w.panel)).filter(Boolean);
  // The stream carries no card key. Read displayed cards now, not after a
  // potentially slow queue response; other cached cards remain untouched.
  // Invalidate before starting the reads so two inspectors can coalesce.
  for (const card of opened) {
    if (card.task) invalidateTask(card.task.room, card.task.taskId);
  }
  const results = await Promise.all(opened.map(card => card.view.refresh({ keepInput: true })));
  return !results.includes(false);
}

/** `#tasks`, `#connectors`, `#broker`, `#task:main:T-1`; старые ссылки на рабочий стол. */
function route(hash) {
  let key;
  try {
    key = decodeURIComponent(hash.slice(1));
  } catch {
    return false;
  }
  const target = key ? parseRoute(key) : null;
  if (!target) return false;
  if (target.desktop) desk.reveal();
  else if (target.eventId) openEvent(target.eventId);
  else if (target.task) openTask(target.task.room, target.task.taskId);
  else desk.open(target.app, target.section ?? undefined, target.params);
  return true;
}

/** Сводка зависшего (вопросы и блокировки) — на кнопках дока, пунктах меню и в мобильном списке разделов. */
const ATTENTION_POLL_MS = 60000;
function attention(state) {
  if (state.ready && state.meta) desk.setAttention(state.meta);
}

/** Положение окон — на сервере. Не прочиталось за 2 с — стол встаёт по умолчанию, без ошибок. */
const layout = createLayout({
  read: api.prefs,
  write: (value) => api.setPref("windows", value, { keepalive: true }),
  onRevert: () => desk.applyLayout(),
  onRemote: () => desk.applyLayout(),
  fail: toast,
});
addEventListener("pagehide", () => { layout.flush(); });
const named = refreshNames();
await Promise.race([layout.load(), new Promise((resolve) => setTimeout(resolve, 2000))]);

const desk = desktop({
  layout,
  render: (id, section) => APPS[id].render(ctx, section),
  mount: (section, view, root, params) => view(root, { params, open: officeOpen, teamData: ctx.teamData, studio: ctx }),
  onChange: mark,
});
const ctx = studioContext(desk, { task: openTask });
topBar(ctx);
const dock = document.getElementById("dock");
arrange({ name: "dock", container: dock, items: () => [...dock.querySelectorAll(":scope > button[data-id]")],
  key: (el) => el.dataset.id, fail: toast });
const board = widgets(ctx);
reloadArrangement();
desk.onReveal = board.show;
const loginDestination = returnCard();
if (!route(location.hash || loginDestination)) desk.reveal();
addEventListener("hashchange", () => {
  const { hash } = location;
  closeRouted();
  if (!hash || !route(hash)) desk.reveal();
});
store.subscribe("attention", attention);
setInterval(() => { if (!document.hidden) store.reread("attention"); }, ATTENTION_POLL_MS);
watchSignOut();
/** Стол книгу имён не ждёт: пришли имена, которых не хватало, — те же данные рисуются заново. */
const repaint = (learned) => { if (learned) void Promise.all([desk.refreshVisible({ all: true }), refreshCard(), board.renamed()]); };
void named.then(repaint);
/** Тема `tasks` (или все темы) — ещё и экраны вне хранилища: сводка, SLA, открытая карточка. */
startLive(async (topics) => {
  if (topics === null || topics.has("tasks")) void refreshNames().then(repaint);
  // Queue and displayed cards read in parallel: a slow board must not delay a question or inspector.
  const tasksChanged = topics?.has("tasks");
  const taskUpdate = tasksChanged ? store.topic("tasks", topics.get("tasks")) : null;
  const jobs = topics === null ? [store.topic("*")] : [...topics].filter(([topic]) => topic !== "tasks")
    .map(([topic, cursor]) => store.topic(topic, cursor));
  if (topics === null || topics.has("prefs")) jobs.push(layout.remote(), reloadArrangement());
  if (topics === null || topics.has("hub")) {
    invalidate();
    jobs.push(board.refreshHub());
    for (const panel of document.querySelectorAll("[data-hub-live]")) panel.dispatchEvent(new Event("hubchange"));
  }
  if (topics?.has("inbox") && !topics.has("tasks")) jobs.push(board.inboxChanged());
  if (topics === null || topics.has("tasks")) {
    // Full/resync retains the broad fallback. For a task topic, refresh only
    // visible details immediately; the queue delta invalidates other named keys
    // when it arrives. No screen waits for the queue.
    if (topics === null) invalidate();
    else {
      invalidateNonTaskReads();
      jobs.push(taskUpdate.then(loaded => {
        if (!loaded) invalidate();
        return loaded;
      }));
    }
    jobs.push(desk.refreshVisible(), refreshCard(), board.changed());
  }
  if (topics?.has("presence")) {
    invalidate();
    jobs.push(board.presenceChanged());
    dispatchEvent(new Event(PRESENCE_EVENT));
  }
  return Promise.all(jobs).then((results) => !results.includes(false));
}, (cursors) => {
  for (const [topic, cursor] of cursors) store.topic(topic, cursor, { initial: true });
});

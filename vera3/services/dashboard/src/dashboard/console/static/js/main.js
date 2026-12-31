/** Vera OS: стол с доком, верхняя панель, адрес в #hash, карточка задачи, живые обновления, выход. */
import { studioContext } from "./views/context.js";
import { newTask } from "./views/office.js";
import { back, modal, toast } from "./kit.js";
import { APPS, appOf, parseRoute, sectionAssets } from "./apps.js";
import { closeRouted } from "./controls/sheet.js";
import { topBar } from "./shell/bar.js";
import { desktop } from "./shell/desk.js";
import { api } from "./api.js";
import { createLayout } from "./shell/layout.js";
import { preloadCode } from "./shell/preload.js";
import { deskLive } from "./shell/desk-live.js";
import { arrange, reloadArrangement } from "./shell/arrange.js";
import { watchSignOut } from "./signout.js";
import { refreshNames } from "./names.js";
import { invalidateTask, store } from "./store.js";
import { eventView } from "./views/inbox-message.js";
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
  if (key !== lastRoute) {
    lastRoute = key;
    scheduleBackground();
  }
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
  if (!desk.focus()) desk.open("office", section, undefined, {shellOnly: true});
  const w = desk.windows.get(desk.focus());
  const {panel} = w;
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
  const view = mount(root);
  w.trackLoading(view.ready);
  cards.set(root, {key, view, task});
  if (task && !w.ready) loadRelatedBoard(w, root, view);
  mark();
}

function loadRelatedBoard(w, root, view) {
  void view.ready.then(ok => {
    if (ok === false) return;
    requestAnimationFrame(() => {
      if (w.ready || w.min || !w.panel.open || !root.isConnected) return;
      // События доски должны обновляться, пока её код догружается за готовой карточкой.
      const unsubscribe = store.subscribe("tasks", () => {});
      w.ready = desk.refresh(w.id);
      void w.ready.then(unsubscribe, unsubscribe);
    });
  });
}

function openTask(room, taskId) {
  detail("task:" + room + ":" + taskId, "tasks", "Задача " + taskId,
    root => taskView(root, { params: { room, taskId }, open: officeOpen }), { room, taskId });
}

function openEvent(id) {
  detail("event:" + id, "inbox", "Сообщение", root => eventView(root, id));
}

async function refreshCard() {
  const front = desk.windows.get(desk.focus());
  const covered = front?.max || matchMedia("(max-width: 850px)").matches;
  const visible = [front, ...[...desk.windows.values()].filter(w => !covered && w !== front)]
    .filter(w => w && !w.el.hidden);
  const opened = visible.map(w => [w, shownCard(w.panel)]).filter(([, card]) => card);
  // The stream carries no card key. Read displayed cards now, not after a
  // potentially slow queue response; other cached cards remain untouched.
  // Invalidate before starting the reads so two inspectors can coalesce.
  for (const [, card] of opened) {
    if (card.task) invalidateTask(card.task.room, card.task.taskId);
  }
  let ok = true;
  for (const [w, card] of opened) {
    if ((await w.trackLoading(card.view.refresh({ keepInput: true }))) === false) ok = false;
  }
  return ok;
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

/** Положение окон — на сервере. Не прочиталось за 2 с — стол встаёт по умолчанию. */
const layout = createLayout({
  read: api.prefs,
  write: (value) => api.setPref("windows", value, { keepalive: true }),
  onRevert: () => desk.applyLayout(),
  onRemote: () => desk.applyLayout(),
  fail: toast,
});
addEventListener("pagehide", () => { layout.flush(); });
const named = refreshNames();
await Promise.race([layout.load(), new Promise(resolve => setTimeout(resolve, 2000))]);

const desk = desktop({
  layout,
  render: (id, section, visible) => APPS[id].render(ctx, section, visible),
  mount: (section, view, root, params) => view(root, { params, open: officeOpen, teamData: ctx.teamData, studio: ctx }),
  onChange: mark,
});
const ctx = studioContext(desk, { task: openTask });
topBar(ctx);
const dock = document.getElementById("dock");
const launcher = document.getElementById("launcher");
const deskVisible = () => !document.hidden && !launcher.hasAttribute("data-covered");
arrange({ name: "dock", container: dock, items: () => [...dock.querySelectorAll(":scope > button[data-id]")],
  key: (el) => el.dataset.id, fail: toast });
let board, desktopModule, firstScreen = 0, lastRoute, foreground = false, started = false;
const preloader = preloadCode(button => button
  ? sectionAssets(button.dataset.id ?? button.closest("[data-win]")?.dataset.win,
    button.dataset.section ?? button.dataset.tab ?? desk.windows.get(button.dataset.id)?.section)
  : []);
function showDesktop() {
  if (foreground || !deskVisible()) return;
  if (board) { board.show(); return; }
  if (desk.focus()) return;
  desktopModule ??= import("./shell/desktop.js").then(({widgets}) => {
    if (!launcher.isConnected) return;
    board = widgets(ctx);
    if (!foreground && deskVisible() && !desk.focus()) board.show();
    void reloadArrangement();
  }, () => { desktopModule = undefined; });
}
desk.onReveal = () => { if (lastRoute === "") showDesktop(); };
new MutationObserver(showDesktop).observe(launcher, {attributeFilter: ["data-covered"]});

function scheduleBackground() {
  preloader.pause();
  foreground = true;
  const current = ++firstScreen;
  const front = desk.windows.get(desk.focus());
  const ready = shownCard(front?.panel)?.view.ready ?? front?.ready;
  const start = () => requestAnimationFrame(() => requestAnimationFrame(() => {
    if (current !== firstScreen || !dock.isConnected) return;
    foreground = false;
    if (!started) {
      started = true;
      void reloadArrangement();
      store.subscribe("attention", attention);
      setInterval(() => { if (!document.hidden && !foreground) store.reread("attention"); }, ATTENTION_POLL_MS);
    }
    if (!board || !desk.focus()) showDesktop();
    preloader.enable();
  }));
  void Promise.resolve(ready).then(start, start);
}
const loginDestination = returnCard();
if (!route(location.hash || loginDestination)) desk.reveal();
addEventListener("hashchange", () => {
  const { hash } = location;
  closeRouted();
  if (!hash || !route(hash)) desk.reveal();
});
watchSignOut();
deskLive({desk, layout, refreshCard, named, visibleBoard: () => deskVisible() ? board : null});

/** Vera OS: стол с доком, верхняя панель, адрес в #hash, карточка задачи, живые обновления, выход. */
import { studioContext } from "../studio/context.js";
import { newTask } from "../studio/office.js";
import { modal } from "../studio/ui.js";
import { APPS, DEFAULT_APP, DEFAULT_SECTION, parseRoute } from "./apps.js";
import { AREA_EVENT } from "./area.js";
import { startLive } from "./live.js";
import { topBar } from "./shell/bar.js";
import { desktop } from "./shell/desk.js";
import { watchSignOut } from "./signout.js";
import { activeQueue, invalidate } from "./store.js";
import { taskView } from "./views/task.js";

let card = null;

/** Адрес — карточка задачи, если она сейчас на виду в окне Офиса, иначе раздел видимого окна.
 * Открытая карточка в окне другого приложения или в скрытом Офисе адрес не держит. */
function routeKey() {
  const id = desk.focus();
  const w = desk.windows.get(id);
  if (!w) return "";
  if (id === "office" && w.panel.open && card && w.panel.contains(card.root)) return card.key;
  return w.section;
}

function mark() {
  const key = routeKey();
  history.replaceState(null, "", key ? `#${key}` : location.pathname + location.search);
}

/** Наши экраны зовут `open("task", {room, taskId})`, `open("tasks", {group})` и `open("new-task")`. */
function officeOpen(id, params = {}) {
  if (id === "task") openTask(params.room, params.taskId);
  else if (id === "new-task") newTask(ctx);
  else desk.open("office", id, params);
}

/** Карточка задачи (`views/task.js`) — в рабочей области окна Офиса, «Назад»/Esc возвращают к разделу. */
function openTask(room, taskId) {
  desk.open("office");
  const key = `task:${room}:${taskId}`;
  const root = modal(`Задача ${taskId}`);
  root.classList.add("ov");
  root.dataset.card = key;
  card = { key, root, view: taskView(root, { params: { room, taskId }, open: officeOpen }) };
  mark();
}

function refreshCard() {
  const panel = desk.windows.get("office")?.panel;
  if (card && panel?.open && panel.contains(card.root)) return card.view.refresh({ keepInput: true });
}

/** `#tasks`, `#settings`, `#hub`, `#broker`, `#task:main:T-1`; старый `#home` — сводка. */
function route(hash) {
  let key;
  try {
    key = decodeURIComponent(hash.slice(1));
  } catch {
    return false;
  }
  const target = key ? parseRoute(key) : null;
  if (!target) return false;
  if (target.task) openTask(target.task.room, target.task.taskId);
  else desk.open(target.app, target.section ?? undefined);
  return true;
}

/** Сколько вопросов ждут владельца — на кнопке Офиса в доке и на разделе «Сводка». */
let badgeVersion = 0;
async function badge() {
  const version = ++badgeVersion;
  const queue = await activeQueue().catch(() => null);
  if (queue && version === badgeVersion) {
    desk.badge("office", "summary", queue.items.filter((item) => item.asks_owner).length);
  }
  return Boolean(queue);
}

const desk = desktop({
  render: (id, section) => APPS[id].render(ctx, section),
  mount: (section, view, root, params) => view(root, { params, open: officeOpen }),
  onChange: mark,
});
const ctx = studioContext(desk, { task: openTask });
topBar(ctx);
if (!route(location.hash)) desk.open(DEFAULT_APP, DEFAULT_SECTION);
addEventListener("hashchange", () => route(location.hash));
badge();
watchSignOut();
// выбор «Работа / Личное» общий у сводки и доски: перерисовываются оба экрана, и скрытый тоже
addEventListener(AREA_EVENT, () => {
  const views = desk.windows.get("office")?.mounted;
  views?.get("summary")?.view.refresh({ keepInput: true });
  views?.get("tasks")?.view.refresh();
});
startLive(() => {
  invalidate();
  return Promise.all([desk.refreshVisible(), refreshCard(), badge()]).then((results) => !results.includes(false));
});

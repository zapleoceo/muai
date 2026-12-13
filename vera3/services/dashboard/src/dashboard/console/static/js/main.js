/** Выбор оболочки по ширине (стол с окнами или телефон), адрес приложения в #hash, часы и живые обновления. */
import { DEFAULT_APP, parseKey } from "./apps.js";
import { AREA_EVENT } from "./area.js";
import { startLive } from "./live.js";
import { firstVisit } from "./shell/layout.js";
import { setBadge } from "./shell/launcher.js";
import { watchSignOut } from "./signout.js";
import { panels } from "./shell/panels.js";
import { desktop } from "./shell/windows.js";
import { invalidate, snapshot } from "./store.js";

const CLOCK_MS = 10000;
const wide = matchMedia("(min-width: 1024px)");
const stage = document.getElementById("stage");
const bar = document.getElementById("taskbar");
const clock = document.getElementById("clock");
let shell;

function mark(key) {
  history.replaceState(null, "", key ? `#${key}` : location.pathname + location.search);
}

/** `#tasks`, `#settings`, `#task:main:T-1` — открыть это приложение поверх остального. */
function route(hash) {
  let key;
  try {
    key = decodeURIComponent(hash.slice(1));
  } catch {
    return false;
  }
  const target = parseKey(key);
  if (target) shell.show(target.id, target.params);
  return Boolean(target);
}

/** Сколько вопросов ждут владельца — на значке и кнопке сводки. */
async function badge() {
  const { groups } = await snapshot().catch(() => ({ groups: null }));
  if (groups) setBadge(DEFAULT_APP, groups.me.filter((item) => item.asks_owner).length);
}

function tick() {
  const now = new Date();
  clock.textContent = now.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  clock.dateTime = now.toISOString();
}

function start() {
  const wanted = location.hash;
  shell?.destroy();
  shell = (wide.matches ? desktop : panels)(stage, bar, { onChange: mark });
  const first = firstVisit();
  if (!route(wanted) && first) shell.show(DEFAULT_APP);
}

wide.addEventListener("change", start);
addEventListener("hashchange", () => route(location.hash));
setInterval(tick, CLOCK_MS);
tick();
start();
badge();
watchSignOut();
// выбор «Работа / Личное» на сводке и на доске один: видимые окна перерисовываются вместе
addEventListener(AREA_EVENT, () => shell.refresh());
startLive(() => {
  invalidate();
  shell.refresh();
  badge();
});

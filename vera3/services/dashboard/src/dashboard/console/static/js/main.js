/** Выбор оболочки по ширине, нижняя панель, адрес экрана в #hash и автообновление. */
import { api } from "./api.js";
import { APPS } from "./apps.js";
import { h } from "./dom.js";
import { icon } from "./icons.js";
import { panels } from "./shell/panels.js";
import { desktop } from "./shell/windows.js";
import { invalidate, snapshot } from "./store.js";

const REFRESH_MS = 15000;
const wide = matchMedia("(min-width: 1024px)");
const stage = document.getElementById("stage");
const dock = document.getElementById("dock");
let shell;

function mark(active) {
  for (const button of dock.querySelectorAll("[data-app]")) {
    button.setAttribute("aria-current", String(button.dataset.app === active));
  }
  if (active && APPS[active]) history.replaceState(null, "", `#${active}`);
}

/** Сколько задач ждёт владельца — видно с любого экрана. */
async function badge() {
  const { groups } = await snapshot().catch(() => ({ groups: null }));
  const slot = dock.querySelector("[data-app=home] .badge-count");
  if (!groups || !slot) return;
  slot.textContent = String(groups.me.length);
  slot.hidden = groups.me.length === 0;
}

function start() {
  shell?.destroy();
  shell = (wide.matches ? desktop : panels)(stage, { onChange: mark });
  const wanted = location.hash.slice(1);
  shell.show(APPS[wanted] && wanted !== "task" ? wanted : "home");
}

async function logout() {
  await api.logout();
  location.reload();
}

dock.append(
  ...Object.entries(APPS).filter(([, app]) => app.dock || app.mobile).map(([id, app]) => h("button", {
    type: "button", "data-app": id, onclick: () => shell.show(id),
    class: app.mobile ? (app.dock ? "" : "mobile-only") : "desktop-only",
  }, icon(app.icon), h("span", {}, app.title), id === "home" ? h("span", { class: "badge-count", hidden: true }) : null)),
  h("span", { class: "spacer" }),
  h("button", { type: "button", class: "desktop-only", onclick: logout }, icon("logout"), h("span", {}, "Выход")),
);
wide.addEventListener("change", start);
setInterval(() => {
  if (document.hidden) return;
  invalidate();
  shell.refresh();
  badge();
}, REFRESH_MS);
start();
badge();

/** Выбор оболочки по ширине, нижняя панель и автообновление. */
import { api } from "./api.js";
import { APPS } from "./apps.js";
import { h } from "./dom.js";
import { panels } from "./shell/panels.js";
import { desktop } from "./shell/windows.js";

const REFRESH_MS = 15000;
const wide = matchMedia("(min-width: 1024px)");
const stage = document.getElementById("stage");
const dock = document.getElementById("dock");
let shell;

function mark(active) {
  for (const button of dock.querySelectorAll("[data-app]")) {
    button.setAttribute("aria-current", String(button.dataset.app === active));
  }
}

async function logout() {
  await api.logout();
  location.reload();
}

function start() {
  shell?.destroy();
  shell = (wide.matches ? desktop : panels)(stage, { onChange: mark });
  shell.show("queue");
}

dock.append(
  ...Object.entries(APPS).filter(([, app]) => !app.hidden).map(([id, app]) => h("button", {
    type: "button", "data-app": id, onclick: () => shell.show(id),
  }, app.title)),
  h("span", { class: "spacer" }),
  h("button", { type: "button", onclick: logout }, "Выход"),
);
wide.addEventListener("change", start);
setInterval(() => { if (!document.hidden) shell.refresh(); }, REFRESH_MS);
start();

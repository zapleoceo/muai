/** Выбор оболочки по ширине, нижняя панель, адрес экрана в #hash и живые обновления. */
import { APPS } from "./apps.js";
import { h } from "./dom.js";
import { icon } from "./icons.js";
import { startLive } from "./live.js";
import { watchSignOut } from "./signout.js";
import { panels } from "./shell/panels.js";
import { desktop } from "./shell/windows.js";
import { invalidate, snapshot } from "./store.js";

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

/** Сколько вопросов ждут владельца — видно с любого экрана. */
async function badge() {
  const { groups } = await snapshot().catch(() => ({ groups: null }));
  const slot = dock.querySelector("[data-app=home] .badge-count");
  if (!groups || !slot) return;
  const asks = groups.me.filter((item) => item.asks_owner).length;
  slot.textContent = String(asks);
  slot.hidden = asks === 0;
}

function start() {
  shell?.destroy();
  shell = (wide.matches ? desktop : panels)(stage, { onChange: mark });
  const wanted = location.hash.slice(1);
  shell.show("home");
  if (APPS[wanted] && !["home", "task"].includes(wanted)) shell.show(wanted);
}

dock.append(
  ...Object.entries(APPS).filter(([, app]) => app.menu).map(([id, app]) => h("button", {
    type: "button", "data-app": id, onclick: () => shell.show(id),
  }, icon(app.icon), h("span", {}, app.title), id === "home" ? h("span", { class: "badge-count", hidden: true }) : null)),
  h("span", { "data-live-status": "", class: "live-dock" }),
);
wide.addEventListener("change", start);
start();
badge();
watchSignOut();
startLive(() => {
  invalidate();
  shell.refresh();
  badge();
});

/** Панель задач стола: «Пуск» со всеми приложениями и выходом, кнопка на каждое открытое окно.
 * Трей (`[data-live-status]`, часы) стоит в index.html и панелью не перерисовывается. */
import { APPS, DEFAULT_APP, LAUNCHABLE } from "../apps.js";
import { h } from "../dom.js";
import { icon } from "../icons.js";
import { signOut } from "../signout.js";
import { badge } from "./launcher.js";

export function taskbar(bar, { launch, toggle }) {
  const startSlot = bar.querySelector("#taskbar-start");
  const running = bar.querySelector("#taskbar-apps");
  const item = (label, glyph, act) => h("button", {
    type: "button", role: "menuitem", onclick: () => { close(); act(); },
  }, icon(glyph), h("span", {}, label));
  const menu = h("div", { class: "start-menu", id: "start-menu", role: "menu", "aria-label": "Приложения", hidden: true },
    ...LAUNCHABLE.map((id) => item(APPS[id].title, APPS[id].icon, () => launch(id))),
    h("hr", { role: "separator" }),
    item("Выйти", "logout", signOut));
  const start = h("button", {
    type: "button", class: "start", "aria-label": "Пуск", "aria-haspopup": "menu", "aria-expanded": "false",
    "aria-controls": "start-menu", onclick: () => (menu.hidden ? openMenu() : close()),
  }, icon("grid"));

  function openMenu() {
    menu.hidden = false;
    start.setAttribute("aria-expanded", "true");
    menu.querySelector("button").focus();
  }

  function close() {
    menu.hidden = true;
    start.setAttribute("aria-expanded", "false");
  }

  const outside = (event) => {
    if (!menu.hidden && !menu.contains(event.target) && !start.contains(event.target)) close();
  };
  const escape = (event) => {
    if (event.key !== "Escape" || menu.hidden) return;
    close();
    start.focus();
  };
  document.addEventListener("pointerdown", outside);
  document.addEventListener("keydown", escape);
  startSlot.replaceChildren(start, menu);

  return {
    /** @param {{key: string, id: string, title: string, min: boolean, active: boolean}[]} windows */
    sync(windows) {
      running.replaceChildren(...windows.map((w) => h("button", {
        type: "button", class: w.min ? "task-button minimized" : "task-button", "data-window-button": w.key,
        "aria-pressed": String(w.active), title: w.title, onclick: () => toggle(w.key),
      }, icon(APPS[w.id].icon), h("span", { class: "task-title" }, w.title), w.id === DEFAULT_APP ? badge(w.id) : null)));
    },
    destroy() {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
      startSlot.replaceChildren();
      running.replaceChildren();
    },
  };
}

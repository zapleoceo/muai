/** Телефон и планшет: домашний экран со значками, приложение — во весь экран.
 * Открытые приложения живут дальше (набранный текст не теряется); переключатель — в нижней панели. */
import { APPS, titleOf, windowKey } from "../apps.js";
import { h } from "../dom.js";
import { icon } from "../icons.js";
import { signOut } from "../signout.js";
import { launcher } from "./launcher.js";

export function panels(stage, bar, { onChange }) {
  const open = new Map();
  const trail = [];
  let current = null;
  const home = h("section", { class: "panel home-screen", "data-screen": "home", "aria-label": "Домашний экран" },
    launcher({ open: (id) => show(id), tap: true }),
    h("button", { type: "button", class: "ghost sign-out", onclick: signOut }, icon("logout"), "Выйти"));
  stage.append(home);

  const startSlot = bar.querySelector("#taskbar-start");
  const running = bar.querySelector("#taskbar-apps");
  const homeButton = h("button", { type: "button", class: "dock", onclick: () => { closeSheet(); activate(null); } },
    icon("home"), h("span", {}, "Домой"));
  const count = h("span", { class: "count" });
  const switchButton = h("button", {
    type: "button", class: "dock", "aria-haspopup": "dialog", "aria-expanded": "false", "aria-controls": "switcher",
    onclick: () => (sheet.hidden ? openSheet() : closeSheet()),
  }, icon("layers"), h("span", {}, "Открытые"), count);
  const sheet = h("div", { class: "switcher", id: "switcher", role: "dialog", "aria-label": "Открытые приложения", hidden: true });
  startSlot.replaceChildren(homeButton);
  running.replaceChildren(switchButton);
  bar.append(sheet);

  function openSheet() {
    sheet.hidden = false;
    switchButton.setAttribute("aria-expanded", "true");
  }

  function closeSheet() {
    sheet.hidden = true;
    switchButton.setAttribute("aria-expanded", "false");
  }

  function sync() {
    home.hidden = current !== null;
    for (const [key, p] of open) p.node.hidden = key !== current;
    homeButton.setAttribute("aria-current", String(current === null));
    count.textContent = String(open.size);
    switchButton.disabled = open.size === 0;
    sheet.replaceChildren(...[...open].map(([key, p]) => h("div", { class: "switch-row", "data-switch": key },
      h("button", { type: "button", class: "switch-to", "aria-current": String(key === current),
        onclick: () => { closeSheet(); go(key); } }, icon(APPS[p.id].icon), h("span", {}, p.title)),
      h("button", { type: "button", class: "ghost", "aria-label": `Закрыть ${p.title}`, onclick: () => close(key) }, icon("close")))));
    if (!open.size) closeSheet();
    onChange(current);
  }

  function activate(key) {
    current = key;
    sync();
    if (key) open.get(key).view.refresh({ keepInput: true });
  }

  /** «Назад» ведёт туда, откуда пришли, а не на домашний экран. */
  function go(key) {
    if (current && current !== key) trail.push(current);
    activate(key);
  }

  function back() {
    while (trail.length) {
      const key = trail.pop();
      if (open.has(key) && key !== current) return activate(key);
    }
    activate(null);
  }

  function close(key) {
    open.get(key).node.remove();
    open.delete(key);
    if (current === key) back();
    else sync();
  }

  function show(id, params = {}) {
    const key = windowKey(id, params);
    if (open.has(key)) return go(key);
    const title = titleOf(id, params);
    const body = h("div", { class: "body" });
    const node = h("section", { class: "panel", "data-window": key, "aria-label": title, hidden: true },
      h("header", { class: "titlebar" },
        h("button", { type: "button", "aria-label": "Назад", onclick: back }, icon("back")),
        h("h2", {}, title),
        h("button", { type: "button", "aria-label": "Закрыть", onclick: () => close(key) }, icon("close"))),
      body);
    stage.append(node);
    open.set(key, { id, title, node, view: APPS[id].render(body, { params, open: show }) });
    if (current && current !== key) trail.push(current);
    current = key;
    sync();
  }

  const escape = (event) => { if (event.key === "Escape" && !sheet.hidden) closeSheet(); };
  document.addEventListener("keydown", escape);
  sync();

  return {
    show,
    refresh: () => { if (current) open.get(current).view.refresh({ keepInput: true }); },
    destroy: () => {
      document.removeEventListener("keydown", escape);
      startSlot.replaceChildren();
      running.replaceChildren();
      sheet.remove();
      stage.replaceChildren();
    },
  };
}

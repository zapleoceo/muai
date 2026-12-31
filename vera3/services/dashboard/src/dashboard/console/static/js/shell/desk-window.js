import { box, h, icon, span, tool } from "../kit.js";
import { APPS } from "../apps.js";

function loadingIndicator(w, button) {
  const pending = new Map();
  function update() {
    if ([...pending.values()].includes(w.section)) button.setAttribute("aria-busy", "true");
    else button.removeAttribute("aria-busy");
  }
  return operation => {
    if (typeof operation?.then === "function" && !pending.has(operation)) {
      pending.set(operation, w.section);
      const finish = () => {
        pending.delete(operation);
        update();
      };
      void operation.then(finish, finish);
    }
    queueMicrotask(update);
    return operation;
  };
}

export function createWindow(desk, id) {
  const {wins, order, stage, compact, layout, onChange, shown, bounds, minimize, fillMenu, raise, drag, keyboardBounds, repaint} = desk;
  const app = APPS[id];
  const saved = layout.get(id);
  const w = {
    id, section: app.sections[0][0], rect: saved?.rect ?? null, max: saved?.max ?? false, version: 0, updated: 0,
    body: box("content"), rendered: box("rendered"), mounted: new Map(),
    side: h("aside", { "aria-label": "Разделы" }), panel: h("dialog", { class: "inspector" }),
  };
  w.tabs = h("nav", { class: "subsections", "aria-label": "Вкладки", hidden: true });
  w.body.append(w.tabs, w.rendered);
  const max = () => {
    if (compact.matches) return;
    w.rect ||= shown(w);
    w.max = !w.max;
    bounds(w);
    layout.set(id, { rect: w.rect, max: w.max });
  };
  const control = (label, action, fn) => h("button", { type: "button", title: label, "aria-label": label,
    "data-action": action, onclick: fn }, icon(action, 14));
  w.maximize = control("Развернуть", "max", max);
  const controls = box("window-controls", control("Закрыть", "close", () => desk.close(w)),
    control("Свернуть", "min", () => minimize(id)), w.maximize);
  const arrows = "ArrowLeft ArrowRight ArrowUp ArrowDown";
  w.moveHandle = h("strong", { "aria-keyshortcuts": arrows, title: "Перемещение окна клавишами со стрелками" },
    icon(app.symbol, 16), span(app.title));
  const reload = tool("Обновить раздел", "refresh", () => desk.state.reload());
  reload.dataset.action = "refresh";
  w.trackLoading = loadingIndicator(w, reload);
  const title = box("titlebar", controls, w.moveHandle, box("row", reload));
  title.ondblclick = (e) => { if (!e.target.closest("button")) max(); };
  const grip = h("button", { type: "button", class: "grip", "aria-label": "Изменить размер окна клавишами со стрелками",
    title: "Изменить размер окна клавишами со стрелками", "aria-keyshortcuts": arrows });
  const sections = box("section-strip", w.side);
  w.el = h("section", { class: "win", "data-win": id, "aria-label": app.title }, title, box("frame", sections, w.body, w.panel), grip);
  w.side.append(box("app-heading", span(icon(app.symbol, 34, `app:${id}`), `app-symbol ${id}`), h("h2", {}, app.title)));
  w.sections = h("select", { "aria-label": "Все разделы", onchange: () => desk.open(id, w.sections.value) });
  fillMenu(w);
  if (app.sections.length === 1) sections.hidden = true;
  sections.append(h("label", { class: "sections-menu", title: "Все разделы" }, icon("down", 17), w.sections));
  // Событие close отложено до следующего кадра. Адрес должен измениться вместе с карточкой.
  new MutationObserver(onChange).observe(w.panel, { attributeFilter: ["open"], childList: true });
  const bringForward = () => { if (desk.active !== id) { raise(id); onChange(); } };
  w.el.addEventListener("pointerdown", bringForward, true);
  w.el.addEventListener("focusin", bringForward);
  stage.append(w.el);
  wins.set(id, w);
  order.push(id);
  drag(w, title, false);
  drag(w, grip, true);
  keyboardBounds(w, w.moveHandle, false);
  keyboardBounds(w, grip, true);
  bounds(w);
  repaint();
  return w;
}

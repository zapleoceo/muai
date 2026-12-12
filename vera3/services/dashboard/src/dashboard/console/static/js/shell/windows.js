/** Рабочий стол: перетаскиваемые окна; положение помнит только этот браузер. */
import { APPS, windowKey } from "../apps.js";
import { h } from "../dom.js";
import { icon } from "../icons.js";

const STORE = "console.windows.v2";
const clamp = (value, max) => Math.min(Math.max(value, 0), Math.max(max, 0));

function savedLayout() {
  try {
    return JSON.parse(localStorage.getItem(STORE)) ?? {};
  } catch {
    return {};
  }
}

function drag(frame, handle, stage, done) {
  handle.addEventListener("pointerdown", (start) => {
    if (start.target.closest("button")) return;
    const dx = start.clientX - frame.offsetLeft;
    const dy = start.clientY - frame.offsetTop;
    const move = (event) => {
      frame.style.left = `${clamp(event.clientX - dx, stage.clientWidth - 80)}px`;
      frame.style.top = `${clamp(event.clientY - dy, stage.clientHeight - 40)}px`;
    };
    const up = () => {
      removeEventListener("pointermove", move);
      removeEventListener("pointerup", up);
      done();
    };
    addEventListener("pointermove", move);
    addEventListener("pointerup", up);
  });
}

export function desktop(stage, { onChange }) {
  const open = new Map();
  const wallpaper = h("div", { class: "wallpaper", "data-window": "home" });
  stage.append(wallpaper);
  let home = null;
  const layout = savedLayout();
  let top = 1;

  function save() {
    for (const [key, w] of open) {
      const f = w.frame;
      layout[key.startsWith("task:") ? "task" : key] = [f.offsetLeft, f.offsetTop, f.offsetWidth, f.offsetHeight];
    }
    localStorage.setItem(STORE, JSON.stringify(layout));
  }

  function focus(key) {
    for (const [other, w] of open) w.frame.classList.toggle("focused", other === key);
    open.get(key).frame.style.zIndex = String(++top);
    onChange(key);
  }

  function close(key) {
    save();
    open.get(key)?.frame.remove();
    open.delete(key);
    onChange(null);
  }

  /** Без сохранённого места: первое окно и сводка — во весь стол, остальные — у правого края лесенкой. */
  function initial(id, size) {
    const offset = open.size * 28;
    if (open.size === 0) return [stage.clientWidth * 0.3, 16, stage.clientWidth * 0.7 - 16, stage.clientHeight - 32];
    const [w, hh] = size;
    return [stage.clientWidth - w - 16 - offset, 16 + offset, w, Math.max(hh, stage.clientHeight * 0.6)];
  }

  function place(frame, id, size) {
    const [x, y, w, hh] = layout[id] && !(id === "task" && open.size > 1)
      ? layout[id] : initial(id, size);
    const width = Math.min(w, stage.clientWidth - 16);
    const height = Math.min(hh, stage.clientHeight - 16);
    frame.style.width = `${width}px`;
    frame.style.height = `${height}px`;
    frame.style.left = `${clamp(x, stage.clientWidth - 80)}px`;
    frame.style.top = `${clamp(y, stage.clientHeight - 40)}px`;
  }

  function showHome() {
    for (const key of [...open.keys()]) close(key);
    home ??= APPS.home.render(wallpaper, { params: {}, open: show });
    onChange("home");
  }

  function show(id, params = {}) {
    if (APPS[id].desktop) return showHome();
    const key = windowKey(id, params);
    if (open.has(key)) return focus(key);
    const body = h("div", { class: "body" });
    const frame = h("section", { class: "window", "data-window": key, "aria-label": APPS[id].title });
    const toggle = () => frame.classList.toggle("maximized");
    const bar = h("header", { class: "titlebar", ondblclick: toggle }, icon(APPS[id].icon), h("h2", {}, APPS[id].title),
      h("button", { type: "button", "aria-label": "Развернуть", onclick: toggle }, icon("max")),
      h("button", { type: "button", "aria-label": "Закрыть", onclick: () => close(key) }, icon("close")));
    frame.append(bar, body);
    place(frame, id, APPS[id].size);
    stage.append(frame);
    const view = APPS[id].render(body, { params, open: show });
    open.set(key, { frame, view });
    frame.addEventListener("pointerdown", () => focus(key));
    frame.addEventListener("pointerup", save);
    drag(frame, bar, stage, save);
    focus(key);
  }

  return {
    show,
    refresh: () => {
      home?.refresh({ keepInput: true });
      open.forEach((w) => w.view.refresh({ keepInput: true }));
    },
    destroy: () => { save(); open.clear(); stage.replaceChildren(); },
  };
}

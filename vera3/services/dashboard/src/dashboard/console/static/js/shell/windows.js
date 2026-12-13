/** Рабочий стол: значки приложений на фоне, окна поверх, панель задач внизу.
 * Окно можно двигать за заголовок, тянуть за угол, свернуть в панель, развернуть и закрыть. */
import { APPS, titleOf, windowKey } from "../apps.js";
import { h } from "../dom.js";
import { icon } from "../icons.js";
import { clamp, drag, loadDesk, saveDesk } from "./layout.js";
import { launcher } from "./launcher.js";
import { taskbar } from "./taskbar.js";

// у карточек задач одно место на всех: их много и они короткоживущие
const rectKey = (key) => (key.startsWith("task:") ? "task" : key);

export function desktop(stage, bar, { onChange }) {
  const memory = loadDesk();
  const open = new Map();
  let top = 1;
  let active = null;
  const panel = taskbar(bar, { launch: (id) => show(id), toggle });
  stage.append(launcher({ open: (id) => show(id), className: "desktop" }));

  function save() {
    for (const [key, w] of open) {
      const f = w.frame;
      // style хранит дробные пиксели перетаскивания; offset* округлил бы их, и окно сдвинулось бы после перезагрузки
      const px = (value, fallback) => Number.parseFloat(value) || fallback;
      if (!w.min && !w.max) {
        memory.rects[rectKey(key)] = [px(f.style.left, f.offsetLeft), px(f.style.top, f.offsetTop),
          f.offsetWidth, f.offsetHeight];
      }
    }
    memory.open = [...open.values()].sort((a, b) => a.z - b.z)
      .map((w) => ({ id: w.id, params: w.params, min: w.min, max: w.max }));
    saveDesk(memory);
  }

  function sync() {
    for (const [key, w] of open) {
      w.frame.hidden = w.min;
      w.frame.classList.toggle("focused", key === active);
    }
    panel.sync([...open].map(([key, w]) => ({ key, id: w.id, title: w.title, min: w.min, active: key === active })));
    onChange(active);
    save();
  }

  function topmost() {
    const shown = [...open].filter(([, w]) => !w.min).sort(([, a], [, b]) => b.z - a.z);
    return shown.length ? shown[0][0] : null;
  }

  function focus(key) {
    const w = open.get(key);
    if (active === key && !w.min && w.z === top) return;
    w.min = false;
    w.z = ++top;
    w.frame.style.zIndex = String(w.z);
    active = key;
    sync();
  }

  function minimize(key) {
    open.get(key).min = true;
    if (active === key) active = topmost();
    sync();
  }

  /** Кнопка в панели: свёрнутое — показать, активное — свернуть, закрытое другими — поднять. */
  function toggle(key) {
    if (!open.get(key).min && active === key) return minimize(key);
    raise(key);
  }

  function raise(key) {
    const w = open.get(key);
    const wasHidden = w.min;
    focus(key);
    if (wasHidden) w.view.refresh({ keepInput: true });
  }

  function paintMax(w) {
    w.frame.classList.toggle("maximized", w.max);
    w.maxButton.setAttribute("aria-label", w.max ? "Восстановить" : "Развернуть");
    w.maxButton.replaceChildren(icon(w.max ? "restore" : "max"));
  }

  function maximize(key) {
    const w = open.get(key);
    if (!w.max) save();
    w.max = !w.max;
    paintMax(w);
    focus(key);
    save();
  }

  function close(key) {
    save();
    open.get(key).frame.remove();
    open.delete(key);
    if (active === key) active = topmost();
    sync();
  }

  /** Без сохранённого места: первое окно — правые 70% стола, остальные — у правого края лесенкой. */
  function initial([w, hh]) {
    const offset = open.size * 28;
    if (open.size === 0) return [stage.clientWidth * 0.3, 16, stage.clientWidth * 0.7 - 16, stage.clientHeight - 32];
    return [stage.clientWidth - w - 16 - offset, 16 + offset, w, Math.max(hh, stage.clientHeight * 0.6)];
  }

  function place(frame, key, id) {
    const twin = id === "task" && [...open.keys()].some((k) => k.startsWith("task:"));
    const [x, y, w, hh] = memory.rects[rectKey(key)] && !twin ? memory.rects[rectKey(key)] : initial(APPS[id].size);
    frame.style.width = `${Math.min(w, stage.clientWidth - 16)}px`;
    frame.style.height = `${Math.min(hh, stage.clientHeight - 16)}px`;
    frame.style.left = `${clamp(x, stage.clientWidth - 80)}px`;
    frame.style.top = `${clamp(y, stage.clientHeight - 40)}px`;
  }

  function show(id, params = {}, restore = null) {
    const key = windowKey(id, params);
    if (open.has(key)) return raise(key);
    const title = titleOf(id, params);
    const body = h("div", { class: "body" });
    const frame = h("section", { class: "window", "data-window": key, "aria-label": title });
    const maxButton = h("button", { type: "button", onclick: () => maximize(key) });
    const head = h("header", { class: "titlebar", ondblclick: (e) => { if (!e.target.closest("button")) maximize(key); } },
      h("h2", {}, title),
      h("button", { type: "button", "aria-label": "Свернуть", onclick: () => minimize(key) }, icon("min")),
      maxButton,
      h("button", { type: "button", "aria-label": "Закрыть", onclick: () => close(key) }, icon("close")));
    frame.append(head, body);
    place(frame, key, id);
    const w = { id, params, title, frame, maxButton, min: Boolean(restore?.min), max: Boolean(restore?.max), z: 0, view: null };
    paintMax(w);
    open.set(key, w);
    stage.append(frame);
    w.view = APPS[id].render(body, { params, open: show });
    frame.addEventListener("pointerdown", () => focus(key));
    frame.addEventListener("pointerup", save);
    drag(frame, head, stage, { done: save, locked: () => w.max });
    if (!w.min) return focus(key);
    w.z = ++top;
    w.frame.style.zIndex = String(w.z);
    sync();
  }

  for (const saved of [...memory.open]) {
    const known = Object.hasOwn(APPS, saved?.id ?? "");
    const ok = saved?.id === "task" ? saved.params?.room && saved.params?.taskId : known && !APPS[saved.id].hidden;
    if (ok) show(saved.id, saved.params ?? {}, saved);
  }
  addEventListener("pagehide", save);

  return {
    show,
    refresh: () => open.forEach((w) => { if (!w.min) w.view.refresh({ keepInput: true }); }),
    destroy: () => {
      save();
      removeEventListener("pagehide", save);
      panel.destroy();
      open.clear();
      stage.replaceChildren();
    },
  };
}

/** Стол Vera OS: дашборд, независимые окна и док снизу. На узком экране
 * окно занимает весь рабочий стол. Положение окон хранится на сервере (`layout.js`).
 * Карточки и формы открываются в рабочей области окна (`dialog.inspector`, см. `modal`). */
import { resetArrangement } from "./arrange.js";
import { box, button, empty, errorPanel, h, hide, icon, span, tool } from "../kit.js";
import { APPS, MOVED, appOf, menuSections, parentOf, reloadPage, sectionOf } from "../apps.js";
import { patchChildren } from "../patch.js";
import { preserve } from "../preserve.js";
import { showStale } from "../stale.js";

const COMPACT_NAV = 740;
const primaryTab = { sources: "Состояние", connectors: "Подключения", settings: "Режимы",
  tools: "Каталог", flows: "Сценарии" };
const clamp = (v, a, b) => Math.max(a, Math.min(v, b));

/**
 * @param {{render: (id: string, section: string) => Promise<Node>,
 *          mount: (section: string, view: Function, root: HTMLElement, params?: object) => {refresh: Function, aim?: Function, dispose?: Function},
 *          onChange: () => void, layout: ReturnType<typeof import("./layout.js").createLayout>}} hooks render — разделы Vera Studio, mount — наши экраны Офиса
 */
export function desktop({ render, mount, onChange, layout }) {
  const wins = new Map();
  const counters = new Map();
  const dock = document.getElementById("dock");
  const stage = document.getElementById("stage");
  const compact = matchMedia("(max-width: 850px)");
  let active = null;
  const order = [];
  const state = {
    windows: wins, open, refresh, reset, reveal, badge, views, refreshVisible, studioMenu, applyLayout,
    focus: () => active, section: () => wins.get(active)?.section,
  };

  function bounds(w) {
    const W = stage.clientWidth;
    const H = stage.clientHeight;
    const width = Math.min(W * 0.94, 1360);
    const height = H * 0.95;
    const [x, y, a, b] = w.rect || [(W - width) / 2, (H - height) / 2, width, height];
    const ww = clamp(a, Math.min(615, W), W);
    const hh = clamp(b, Math.min(H, 340), H);
    const rect = compact.matches || w.max ? [0, 0, W, H] : [clamp(x, 0, W - ww), clamp(y, 0, H - hh), ww, hh];
    ["left", "top", "width", "height"].forEach((p, i) => { w.el.style[p] = `${Math.round(rect[i])}px`; });
    w.el.classList.toggle("max", Boolean(w.max));
    w.moveHandle.tabIndex = compact.matches || w.max ? -1 : 0;
    w.maximize.title = w.max ? "Восстановить размер" : "Развернуть";
    w.maximize.setAttribute("aria-label", w.maximize.title);
    const compactNav = Math.round(rect[2]) <= COMPACT_NAV;
    if (w.compactNav !== compactNav) {
      w.compactNav = compactNav;
      highlight(w);
    }
  }

  /** Положение окна, каким его видно (после зажима в пределы стола), — его и храним. */
  const shown = (w) => [w.el.offsetLeft, w.el.offsetTop, w.el.offsetWidth, w.el.offsetHeight];

  function adjust(w, [x, y, width, height], dx, dy, resize) {
    w.rect = resize ? [x, y, Math.min(stage.clientWidth - x, width + dx),
      Math.min(stage.clientHeight - y, height + dy)] : [x + dx, y + dy, width, height];
    bounds(w);
  }

  function rememberBounds(w) {
    w.rect = shown(w);
    layout.set(w.id, { rect: w.rect, max: false });
  }

  function drag(w, handle, resize) {
    handle.onpointerdown = (e) => {
      if ((!resize && e.target.closest("button")) || w.max || e.button || compact.matches || w.dragging) return;
      const origin = shown(w);
      let moved = false;
      handle.setPointerCapture(e.pointerId);
      w.dragging = true;
      handle.onpointermove = (m) => {
        if (m.pointerId !== e.pointerId || compact.matches) return;
        const dx = m.clientX - e.clientX;
        const dy = m.clientY - e.clientY;
        moved ||= dx !== 0 || dy !== 0;
        if (!moved) return;
        w.el.classList.add("dragging");
        adjust(w, origin, dx, dy, resize);
      };
      handle.onlostpointercapture = (end) => {
        if (end.pointerId !== e.pointerId) return;
        handle.onpointermove = null;
        w.dragging = false;
        w.el.classList.remove("dragging");
        if (moved && !compact.matches) rememberBounds(w);
      };
    };
  }

  function keyboardBounds(w, handle, resize) {
    const directions = new Map([["ArrowLeft", [-1, 0]], ["ArrowRight", [1, 0]],
      ["ArrowUp", [0, -1]], ["ArrowDown", [0, 1]]]);
    handle.addEventListener("keydown", (event) => {
      const direction = directions.get(event.key);
      if (!direction || compact.matches || w.max || event.ctrlKey || event.metaKey || event.altKey) return;
      event.preventDefault();
      const step = event.shiftKey ? 4 : 20;
      adjust(w, shown(w), direction[0] * step, direction[1] * step, resize);
      rememberBounds(w);
    });
  }

  /** Окна поверх дашборда: порядок наложения — порядок в `order`, дашборд всегда внизу. */
  function sync() {
    order.forEach((id, i) => {
      const w = wins.get(id);
      w.el.hidden = Boolean(w.min);
      w.el.style.zIndex = String(i + 1);
      w.el.classList.toggle("front", id === active);
    });
    dock.querySelectorAll("button").forEach((el) => {
      el.classList.toggle("open", wins.has(el.dataset.id));
      el.setAttribute("aria-pressed", String(el.dataset.id === active));
    });
    if (!active) state.onReveal?.();
  }

  const topVisible = () => [...order].reverse().find((id) => !wins.get(id).min) ?? null;

  function raise(id) {
    const w = wins.get(id);
    w.min = false;
    active = id;
    order.splice(0, order.length, ...order.filter((x) => x !== id), id);
    sync();
  }

  /** «Показать стол»: все окна свёрнуты, дашборд виден целиком. */
  function reveal() {
    for (const w of wins.values()) w.min = true;
    active = null;
    sync();
    onChange();
  }

  function minimize(id) {
    const w = wins.get(id);
    const focused = w.el.contains(document.activeElement);
    w.min = true;
    active = topVisible();
    sync();
    if (focused) dock.querySelector(`[data-id="${id}"]`)?.focus();
    onChange();
  }

  /** Положение и размер из настройки сервера; окно в движении не трогаем. */
  function applyLayout() {
    for (const w of wins.values()) {
      if (w.dragging) continue;
      const saved = layout.get(w.id);
      w.rect = saved?.rect ?? null;
      w.max = saved?.max ?? false;
      bounds(w);
    }
  }

  /** «Сбросить размеры»: положение по умолчанию и удаление настройки на сервере. */
  function reset() {
    for (const w of wins.values()) {
      w.rect = null;
      w.max = false;
      bounds(w);
    }
    layout.reset();
    resetArrangement();
    if (!active) open("office");
  }

  /** Счётчик на кнопке дока и на разделе; переживает пересоздание окна. */
  function badge(id, section, n) {
    counters.set(`${id}:${section}`, n);
    paintBadges();
  }

  function paintBadges() {
    for (const [key, n] of counters) {
      const [id, section] = key.split(":");
      const app = id === "office" && dock.querySelector(`[data-id="${id}"]`);
      for (const slot of [app, wins.get(id)?.side.querySelector(`[data-section="${parentOf(section)}"]`)]) {
        if (!slot) continue;
        const counter = slot.querySelector(".counter");
        if (!n) counter?.remove();
        else if (!counter) slot.append(span(String(n), "counter"));
        else if (counter.textContent !== String(n)) counter.textContent = String(n);
      }
    }
  }

  let studioEnabled = false;
  function fillMenu(w) {
    const sections = menuSections(w.id, studioEnabled);
    for (const item of w.side.querySelectorAll("[data-section]")) item.remove();
    w.sections.replaceChildren();
    for (const [key, label, sym] of sections) {
      const item = button(label, () => open(w.id, key), "item", sym, key);
      item.dataset.section = key;
      if (parentOf(key) !== key) item.classList.add("nested");
      w.side.append(item);
      w.sections.append(h("option", { value: key }, label));
    }
    w.sections.value = w.section;
    highlight(w);
  }

  function studioMenu(enabled) {
    if (studioEnabled === enabled) return;
    studioEnabled = enabled;
    const team = wins.get("team");
    if (team) fillMenu(team);
  }

  function create(id) {
    const app = APPS[id];
    const saved = layout.get(id);
    const w = {
      id, section: app.sections[0][0], rect: saved?.rect ?? null, max: saved?.max ?? false, version: 0, updated: 0,
      body: box("content"), rendered: box("rendered"), mounted: new Map(),
      side: h("aside", { "aria-label": "Разделы" }), panel: h("dialog", { class: "inspector" }),
    };
    w.tabs = h("nav", { class: "subsections", "aria-label": "Вкладки", hidden: true });
    w.body.append(w.tabs, w.rendered);
    const close = () => {
      const focused = w.el.contains(document.activeElement);
      wins.delete(id);
      order.splice(order.indexOf(id), 1);
      w.el.remove();
      for (const slot of w.mounted.values()) slot.view.dispose?.();
      active = topVisible();
      sync();
      if (focused) dock.querySelector(`[data-id="${id}"]`)?.focus();
      onChange();
    };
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
    const controls = box("window-controls", control("Закрыть", "close", close),
      control("Свернуть", "min", () => minimize(id)), w.maximize);
    const arrows = "ArrowLeft ArrowRight ArrowUp ArrowDown";
    w.moveHandle = h("strong", { "aria-keyshortcuts": arrows, title: "Перемещение окна клавишами со стрелками" },
      icon(app.symbol, 16), span(app.title));
    const title = box("titlebar", controls, w.moveHandle,
      box("row", tool("Обновить раздел", "refresh", () => state.reload())));
    title.ondblclick = (e) => { if (!e.target.closest("button")) max(); };
    const grip = h("button", { type: "button", class: "grip", "aria-label": "Изменить размер окна клавишами со стрелками",
      title: "Изменить размер окна клавишами со стрелками", "aria-keyshortcuts": arrows });
    const sections = box("section-strip", w.side);
    w.el = h("section", { class: "win", "data-win": id, "aria-label": app.title }, title, box("frame", sections, w.body, w.panel), grip);
    w.side.append(box("app-heading", span(icon(app.symbol, 34, `app:${id}`), `app-symbol ${id}`), h("h2", {}, app.title)));
    w.sections = h("select", { "aria-label": "Все разделы", onchange: () => open(id, w.sections.value) });
    fillMenu(w);
    if (app.sections.length === 1) sections.hidden = true;
    sections.append(h("label", { class: "sections-menu", title: "Все разделы" }, icon("down", 17), w.sections));
    // Событие close отложено до следующего кадра. Адрес должен измениться вместе с карточкой.
    new MutationObserver(onChange).observe(w.panel, { attributeFilter: ["open"], childList: true });
    const bringForward = () => { if (active !== id) { raise(id); onChange(); } };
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
    paintBadges();
    return w;
  }

  /** `open("office", "tasks")`, `open("tasks")` — то же по ключу раздела; params уходят экрану Офиса. */
  function open(id, section, params) {
    id = MOVED.get(id) ?? id;
    section = MOVED.get(section) ?? section;
    if (!APPS[id]) {
      section = id;
      id = appOf(section);
    }
    if (!id) return;
    const isNew = !wins.has(id);
    const w = wins.get(id) || create(id);
    raise(id);
    const chosen = typeof section === "string" && sectionOf(id, section);
    if (chosen) {
      if (section === "sniffer" && !params) params = { routeKey: "sniffer", page: "overview" };
      hide();
      w.section = section;
      w.routeKey = params?.routeKey ?? null;
    }
    if (isNew || chosen || w.mounted.has(w.section)) refresh(id, !chosen && !isNew, params);
    else if (!w.panel.open && Date.now() - w.updated > 30000) refresh(id, true);
    onChange();
  }

  /** Экран Офиса монтируется один раз; повторный показ — обновление без потери набранного. */
  function showMounted(w, view, quiet, params, force) {
    w.rendered.hidden = true;
    for (const [key, slot] of w.mounted) slot.node.hidden = key !== w.section;
    const slot = w.mounted.get(w.section);
    if (slot) {
      if ((params?.group || params?.area || params?.search !== undefined || params?.key || params?.routeKey || params?.name) && slot.view.aim) slot.view.aim(params);
      else slot.view.refresh({ keepInput: !force });
    } else {
      const node = h("div", { class: "ov", "data-view": w.section });
      w.body.append(node);
      w.mounted.set(w.section, { node, view: mount(w.section, view, node, params) });
    }
    if (!quiet) w.body.scrollTop = 0;
    w.updated = Date.now();
  }

  function updateStudio(w, current, next) {
    // Во время запроса могли открыть диалог или начать редактирование.
    if (active !== w.id || document.hidden || w.panel.open || w.body.contains(document.activeElement)
      || current.querySelector("details[open]") || !document.getElementById("popover").hidden) return;
    const fields = "input, select, textarea";
    if (current.querySelector(fields) || next.querySelector(fields)) {
      // В Studio фильтры и их списки связаны замыканиями. Сохраняем виджет,
      // если он не изменился или содержит локальные значения.
      if (current.isEqualNode(next)) return;
      // Значения полей и прокрутка возвращаются в новое дерево; фильтры пересчитываются через oninput.
      preserve(current, () => current.replaceChildren(...next.childNodes), { fire: true });
    } else {
      preserve(current, () => patchChildren(w.rendered, [next], true));
    }
  }

  function highlight(w) {
    const key = w.compactNav ? w.section : parentOf(w.section);
    if (w.id === "team") w.side.parentElement.hidden = w.section === "agents-live" && w.sections.options.length === 1;
    for (const btn of w.side.querySelectorAll("button[data-section]")) {
      btn.classList.toggle("selected", btn.dataset.section === key);
    }
  }

  async function refresh(id = active, quiet = false, params = null, force = false) {
    const w = wins.get(id);
    if (!w) return;
    const version = ++w.version;
    const section = w.section;
    if (w.sections.value !== section) w.sections.value = section;
    const parent = parentOf(section);
    highlight(w);
    if (w.tabs.dataset.parent !== parent) {
      const group = menuSections(id, studioEnabled).filter(([key]) => parentOf(key) === parent);
      w.tabs.dataset.parent = parent;
      w.tabs.hidden = group.length < 2;
      w.tabs.replaceChildren(...group.map(([key, label]) => {
        const tab = button(primaryTab[key] || label, () => open(id, key), "subtab");
        tab.dataset.tab = key;
        return tab;
      }));
    }
    for (const btn of w.tabs.children) btn.setAttribute("aria-pressed", String(btn.dataset.tab === section));
    if (!quiet && !w.tabs.hidden) w.tabs.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (!quiet) w.side.querySelector(".selected")?.scrollIntoView({ block: "nearest", inline: "nearest" });
    const view = sectionOf(id, section)[3];
    if (view) return showMounted(w, view, quiet, params, force);
    for (const slot of w.mounted.values()) slot.node.hidden = true;
    if (w.rendered.hidden) w.rendered.hidden = false;
    const current = w.rendered.firstElementChild;
    const background = quiet && !force && current?.dataset.studioSection === section;
    const scroll = w.body.scrollTop;
    const timer = setTimeout(() => { if (version === w.version && !quiet) w.rendered.replaceChildren(empty("Загрузка…")); }, 180);
    try {
      const node = await render(id, section);
      if (version !== w.version) return;
      node.dataset.studioSection = section;
      if (background) updateStudio(w, current, node);
      else {
        w.rendered.replaceChildren(node);
        w.body.scrollTop = quiet ? scroll : 0;
      }
      w.updated = w.readAt = Date.now();
    } catch (err) {
      if (version !== w.version) return;
      if (background) { if (!err.session) showStale(current, w.readAt, () => state.reload()); } // 401: говорит плашка
      else w.rendered.replaceChildren(err.code ? reloadPage(err) : errorPanel(err, () => state.reload()));
    } finally {
      clearTimeout(timer);
    }
  }

  /** Все смонтированные экраны окна, и скрытые. */
  function views(id) {
    return [...(wins.get(id)?.mounted.values() ?? [])].map((slot) => slot.view);
  }

  /** Живое событие очереди: экраны Офиса во всех видимых окнах, без потери набранного. */
  function refreshVisible() {
    const jobs = [...wins.values()].filter((w) => !w.min && ["inbox", "tasks", "sla", "finance"].includes(w.section))
      .map((w) => w.mounted.get(w.section)?.view.refresh({ keepInput: true }));
    return Promise.all(jobs).then((results) => !results.includes(false));
  }

  const resizeWindows = () => { for (const w of wins.values()) bounds(w); };
  new ResizeObserver(resizeWindows).observe(stage);
  compact.addEventListener("change", resizeWindows);
  const launcher = box("desktop");
  launcher.id = "launcher";
  launcher.style.zIndex = "0";
  stage.append(launcher);
  for (const [id, app] of Object.entries(APPS)) {
    dock.append(h("button", { type: "button", "data-id": id, "aria-label": app.title, onclick: () => open(id) },
      span(icon(app.symbol, 50, `app:${id}`), `app-symbol ${id}`), span(app.title)));
  }
  return state;
}

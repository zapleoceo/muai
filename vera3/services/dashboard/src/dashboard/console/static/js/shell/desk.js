/** Стол Vera OS (по Vera Studio): дашборд — постоянный нижний слой, поверх него окна со
 * «светофором» (закрыть, свернуть, развернуть) и боковой панелью разделов. Окон может быть
 * несколько, порядок наложения — по последнему обращению. От 851 px окно двигается за
 * заголовок и тянется за угол, место хранится на сервере (`layout.js`); уже — окно во весь стол,
 * разделы строкой.
 * Карточки и формы открываются в рабочей области окна (`dialog.inspector`, см. `modal`). */
import { box, button, empty, errorPanel, h, hide, icon, span, tool } from "../kit.js";
import { APPS, appOf, menuSections, parentOf, sectionOf } from "../apps.js";
import { patchChildren } from "../patch.js";
import { preserve } from "../preserve.js";

const NARROW = 851;
const primaryTab = { sources: "Состояние", hub: "Серверы", settings: "Режимы",
  tools: "Каталог", flows: "Сценарии" };
const clamp = (v, a, b) => Math.max(a, Math.min(v, b));

/**
 * @param {{render: (id: string, section: string) => Promise<Node>,
 *          mount: (section: string, view: Function, root: HTMLElement, params?: object) => {refresh: Function, aim?: Function},
 *          onChange: () => void, layout: ReturnType<typeof import("./layout.js").createLayout>}} hooks render — разделы Vera Studio, mount — наши экраны Офиса
 */
export function desktop({ render, mount, onChange, layout }) {
  const wins = new Map();
  const counters = new Map();
  const dock = document.getElementById("dock");
  const stage = document.getElementById("stage");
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
    const rect = innerWidth < NARROW || w.max ? [0, 0, W, H] : [clamp(x, 0, W - ww), clamp(y, 0, H - hh), ww, hh];
    ["left", "top", "width", "height"].forEach((p, i) => { w.el.style[p] = `${Math.round(rect[i])}px`; });
    w.el.classList.toggle("max", Boolean(w.max));
  }

  /** Положение окна, каким его видно (после зажима в пределы стола), — его и храним. */
  const shown = (w) => [w.el.offsetLeft, w.el.offsetTop, w.el.offsetWidth, w.el.offsetHeight];

  function drag(w, handle, resize) {
    handle.onpointerdown = (e) => {
      if (e.target.closest("button") || w.max || e.button || innerWidth < NARROW) return;
      const { offsetLeft: x, offsetTop: y, offsetWidth: a, offsetHeight: b } = w.el;
      handle.setPointerCapture(e.pointerId);
      w.dragging = true;
      handle.onpointermove = (m) => {
        const dx = m.clientX - e.clientX;
        const dy = m.clientY - e.clientY;
        w.rect = resize
          ? [x, y, Math.min(stage.clientWidth - x, a + dx), Math.min(stage.clientHeight - y, b + dy)]
          : [x + dx, y + dy, a, b];
        bounds(w);
      };
      handle.onlostpointercapture = () => {
        handle.onpointermove = null;
        w.dragging = false;
        if (w.rect) layout.set(w.id, { rect: shown(w), max: false });
      };
    };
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
    wins.get(id).min = true;
    active = topVisible();
    sync();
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
      const item = button(label, () => open(w.id, key), "item", sym);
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
      wins.delete(id);
      order.splice(order.indexOf(id), 1);
      w.el.remove();
      active = topVisible();
      sync();
      onChange();
    };
    const max = () => {
      w.rect ||= shown(w);
      w.max = !w.max;
      bounds(w);
      layout.set(id, { rect: w.rect, max: w.max });
    };
    const lights = box("lights", ...[["Закрыть", "close", close], ["Свернуть", "min", () => minimize(id)], ["Развернуть", "max", max]]
      .map(([title, sym, fn]) => h("button", { type: "button", title, "aria-label": title, onclick: fn }, icon(sym, 10))));
    const title = box("titlebar", lights, h("strong", {}, icon(app.symbol, 17), app.title),
      box("row", tool("Обновить раздел", "refresh", () => state.reload())));
    title.ondblclick = (e) => { if (!e.target.closest("button")) max(); };
    const grip = box("grip");
    const sections = box("section-strip", w.side);
    w.el = h("section", { class: "win", "data-win": id, "aria-label": app.title }, title, box("frame", sections, w.body, w.panel), grip);
    w.side.append(box("app-heading", span(icon(app.symbol, 22), `app-symbol ${id}`), h("h2", {}, app.title)));
    w.sections = h("select", { "aria-label": "Все разделы", onchange: () => open(id, w.sections.value) });
    fillMenu(w);
    if (app.sections.length === 1) sections.hidden = true;
    sections.append(h("label", { class: "sections-menu", title: "Все разделы" }, icon("down", 17), w.sections));
    // Событие close отложено до следующего кадра. Адрес должен измениться вместе с карточкой.
    new MutationObserver(onChange).observe(w.panel, { attributeFilter: ["open"], childList: true });
    w.el.addEventListener("pointerdown", () => { if (active !== id) { raise(id); onChange(); } }, true);
    stage.append(w.el);
    wins.set(id, w);
    order.push(id);
    drag(w, title, false);
    drag(w, grip, true);
    bounds(w);
    paintBadges();
    return w;
  }

  /** `open("office", "tasks")`, `open("tasks")` — то же по ключу раздела; params уходят экрану Офиса. */
  function open(id, section, params) {
    if (id === "executors" || section === "executors") return open("team", "people");
    if (id === "cloudflare") id = "sites";
    if (section === "cloudflare") section = "sites";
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
      if ((params?.group || params?.search !== undefined || params?.key || params?.routeKey || params?.name) && slot.view.aim) slot.view.aim(params);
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
    const key = innerWidth < NARROW ? w.section : parentOf(w.section);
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
      w.updated = Date.now();
    } catch (err) {
      if (version === w.version && !background) w.rendered.replaceChildren(errorPanel(err, () => state.reload()));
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

  addEventListener("resize", () => { for (const w of wins.values()) { bounds(w); highlight(w); } });
  const launcher = box("desktop");
  launcher.id = "launcher";
  launcher.style.zIndex = "0";
  stage.append(launcher);
  for (const [id, app] of Object.entries(APPS)) {
    dock.append(h("button", { type: "button", "data-id": id, "aria-label": app.title, onclick: () => open(id) },
      span(icon(app.symbol, 23), `app-symbol ${id}`), span(app.title)));
  }
  return state;
}

/** Стол Vera OS: дашборд, независимые окна и док снизу. На узком экране
 * окно занимает весь рабочий стол. Положение окон хранится на сервере (`layout.js`).
 * Карточки и формы открываются в рабочей области окна (`dialog.inspector`, см. `modal`). */
import { box, h, hide, icon, span } from "../kit.js";
import { APPS, MOVED, appOf, sectionOf } from "../apps.js";
import { deskBounds } from "./desk-bounds.js";
import { deskStack } from "./desk-stack.js";
import { deskMenu } from "./desk-menu.js";
import { deskContent } from "./desk-content.js";
import { createWindow } from "./desk-window.js";

/**
 * @param {{render: (id: string, section: string, visible: () => boolean) => Promise<Node>,
 *          mount: (section: string, view: Function, root: HTMLElement, params?: object) => {refresh: Function, aim?: Function, dispose?: Function},
 *          onChange: () => void, layout: ReturnType<typeof import("./layout.js").createLayout>}} hooks render — разделы Vera Studio, mount — наши экраны Офиса
 */
export function desktop({ render, mount, onChange, layout }) {
  const wins = new Map();
  const attention = new Map();
  const dock = document.getElementById("dock");
  const stage = document.getElementById("stage");
  const compact = matchMedia("(max-width: 850px)");
  const touch = matchMedia("(pointer: coarse)");
  // Один источник изменяемого состояния для всех модулей стола.
  const desk = { wins, attention, dock, stage, compact, render, mount, onChange, layout,
    active: null, order: [], studioEnabled: false, open };
  Object.assign(desk, deskBounds(desk), deskStack(desk), deskMenu(desk), deskContent(desk));
  const {refresh, reset, reveal, setAttention, views, repaintNames, studioMenu, applyLayout} = desk;
  const state = {
    windows: wins, open, refresh, reset, reveal, setAttention, views, repaintNames, studioMenu, applyLayout,
    focus: () => desk.active, section: () => wins.get(desk.active)?.section,
  };
  desk.state = state;

  /** `open("office", "tasks")`, `open("tasks")` — то же по ключу раздела; params уходят экрану Офиса. */
  function open(id, section, params, {shellOnly = false} = {}) {
    id = MOVED.get(id) ?? id;
    section = MOVED.get(section) ?? section;
    if (!APPS[id]) {
      section = id;
      id = appOf(section);
    }
    if (!id) return;
    const isNew = !wins.has(id);
    const w = wins.get(id) || createWindow(desk, id);
    desk.raise(id);
    const chosen = typeof section === "string" && sectionOf(id, section);
    if (chosen) {
      if (section === "sniffer" && !params) params = { routeKey: "sniffer", page: "overview" };
      if (section === "vera-wiki" && !params?.routeKey) params = { ...params, routeKey: section };
      hide();
      w.section = section;
      w.routeKey = params?.routeKey ?? null;
      w.sections.toggleAttribute("data-reselect", section === "vera-wiki");
    }
    if (shellOnly && isNew) {
      w.panel.addEventListener("close", () => {
        if (wins.get(id) === w && !w.ready) w.ready = desk.refresh(id);
      }, {once: true});
    } else if (isNew || chosen || w.mounted.has(w.section)) {
      w.ready = desk.refresh(id, !chosen && !isNew, params);
    } else if (!w.panel.open && Date.now() - w.updated > 30000) {
      w.ready = desk.refresh(id, true);
    }
    onChange();
  }

  const resizeWindows = () => { for (const w of wins.values()) desk.bounds(w); };
  new ResizeObserver(resizeWindows).observe(stage);
  compact.addEventListener("change", resizeWindows);
  const launcher = box("desktop");
  launcher.id = "launcher";
  // Рядом с обычным окном лента видна, её закрывает только окно на весь стол.
  desk.updateCoverage = () => {
    launcher.toggleAttribute("data-covered", [...wins.values()].some(w => !w.min && (compact.matches || w.max)));
    const front = wins.get(desk.active);
    for (const w of wins.values()) w.el.toggleAttribute("data-covered", w !== front && !!front && (compact.matches || !!front.max));
  };
  launcher.style.zIndex = "0";
  stage.append(launcher);
  for (const [id, app] of Object.entries(APPS)) {
    dock.append(h("button", { type: "button", "data-id": id, "aria-label": app.title, onclick: (event) => {
      if (touch.matches) event.currentTarget.focus({preventScroll: true});
      open(id);
    } }, span(icon(app.symbol, 50, `app:${id}`), `app-symbol ${id}`),
    h("span", {class: "dock-label", "aria-hidden": "true"}, app.title)));
  }
  return state;
}

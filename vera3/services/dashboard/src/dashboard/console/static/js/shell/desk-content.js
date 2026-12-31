import { button, empty, errorPanel, h } from "../kit.js";
import { menuSections, parentOf, reloadPage, sectionOf } from "../apps.js";
import { patchChildren } from "../patch.js";
import { preserve } from "../preserve.js";
import { showStale } from "../stale.js";
import { store } from "../store.js";
import { readShown } from "../visible.js";

const primaryTab = { sources: "Состояние", connectors: "Подключения", settings: "Режимы",
  tools: "Каталог", flows: "Сценарии" };
// Разделы, которые сами себя не перечитывают: как часто это делает стол, пока раздел виден, мс.
const sectionAge = { log: 7_000, schedule: 7_000, sources: 60_000, processing: 60_000, assignment: 60_000, automation: 60_000,
  "agent-usage": 60_000, "vera-approvals": 60_000, sniffer: 60_000, projects: 60_000, "office-journal": 60_000 };
const sectionReads = {tasks: "tasks", "agents-live": "tasks", inbox: "inbox", finance: "finance-menu"};

export function deskContent(desk) {
  const {wins, render, mount} = desk;
  function visibleWindow(w) {
    return w && !w.min && (w.id === desk.active || (!desk.compact.matches && !wins.get(desk.active)?.max));
  }
  store.watchReads((key, pending) => {
    for (const w of wins.values()) {
      if (visibleWindow(w) && sectionReads[w.section] === key) w.trackLoading(pending);
    }
  });
  function keepFresh(w, section, node) {
    if (!sectionAge[section]) return;
    readShown(node, () => {
      // Открыт диалог, раскрыт блок или идёт ввод: чтение ждёт.
      if (w.panel.open || !document.getElementById("popover").hidden || w.body.contains(document.activeElement)
        || node.querySelector("details[open], [data-picking]")) return false;
      return refresh(w.id, true);
    }, { every: sectionAge[section], fresh: true });
  }
  /** Экран Офиса монтируется один раз; повторный показ — обновление без потери набранного. */
  function showMounted(w, view, quiet, params, force) {
    w.rendered.hidden = true;
    for (const [key, slot] of w.mounted) slot.node.hidden = key !== w.section;
    // Сначала наверх: экран может сразу прокрутить себя к месту из адреса.
    if (!quiet) w.body.scrollTop = 0;
    const slot = w.mounted.get(w.section);
    if (slot) {
      if ((params?.group || params?.area || params?.search !== undefined || params?.key || params?.routeKey || params?.name) && slot.view.aim)
        return slot.view.aim(params);
      return slot.view.refresh({ keepInput: !force });
    } else {
      const node = h("div", { class: "ov", "data-view": w.section });
      w.body.append(node);
      const mounted = mount(w.section, view, node, params);
      w.mounted.set(w.section, { node, view: mounted });
      keepFresh(w, w.section, node);
      return mounted.ready;
    }
  }

  function updateStudio(w, current, next) {
    // Во время запроса могли открыть диалог или начать редактирование.
    if (document.hidden || w.panel.open || w.body.contains(document.activeElement)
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

  async function refresh(id = desk.active, quiet = false, params = null, force = false) {
    const w = wins.get(id);
    if (!w) return;
    const version = ++w.version;
    const section = w.section;
    if (w.sections.value !== section) w.sections.value = section;
    const parent = parentOf(section);
    desk.highlight(w);
    if (w.tabs.dataset.parent !== parent) {
      const group = menuSections(id, desk.studioEnabled).filter(([key]) => parentOf(key) === parent);
      w.tabs.dataset.parent = parent;
      w.tabs.hidden = group.length < 2;
      w.tabs.replaceChildren(...group.map(([key, label]) => {
        const tab = button(primaryTab[key] || label, () => desk.open(id, key), "subtab");
        tab.dataset.tab = key;
        return tab;
      }));
    }
    for (const btn of w.tabs.children) btn.setAttribute("aria-pressed", String(btn.dataset.tab === section));
    if (!quiet && !w.tabs.hidden) w.tabs.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (!quiet) w.side.querySelector(".selected")?.scrollIntoView({ block: "nearest", inline: "nearest" });
    const view = sectionOf(id, section)[3];
    if (view) return w.trackLoading(showMounted(w, view, quiet, params, force));
    for (const slot of w.mounted.values()) slot.node.hidden = true;
    if (w.rendered.hidden) w.rendered.hidden = false;
    const current = w.rendered.firstElementChild;
    const background = quiet && !force && current?.dataset.studioSection === section;
    const scroll = w.body.scrollTop;
    const timer = setTimeout(() => { if (version === w.version && !quiet) w.rendered.replaceChildren(empty("Загрузка…")); }, 180);
    try {
      const visible = () => version === w.version && !w.min && w.el.isConnected;
      const node = await w.trackLoading(render(id, section, visible));
      if (!node || !visible()) return;
      node.dataset.studioSection = section;
      if (background) updateStudio(w, current, node);
      else {
        w.rendered.replaceChildren(node);
        keepFresh(w, section, node);
        w.body.scrollTop = quiet ? scroll : 0;
      }
      w.readAt = Date.now();
    } catch (err) {
      if (version !== w.version) return;
      if (background) { if (!err.session) showStale(current, w.readAt, () => desk.state.reload()); } // 401: говорит плашка
      else w.rendered.replaceChildren(err.code ? reloadPage(err) : errorPanel(err, () => desk.state.reload()));
    } finally {
      clearTimeout(timer);
    }
  }

  /** Все смонтированные экраны окна, и скрытые. */
  function views(id) {
    return [...(wins.get(id)?.mounted.values() ?? [])].map((slot) => slot.view);
  }

  /** Пришли имена исполнителей: видимые экраны Офиса рисуются заново по прежним данным. */
  function repaintNames() {
    for (const w of wins.values()) {
      if (visibleWindow(w)) void w.mounted.get(w.section)?.view.refresh({keepInput: true, repaint: true});
    }
  }

  return {refresh, views, repaintNames};
}

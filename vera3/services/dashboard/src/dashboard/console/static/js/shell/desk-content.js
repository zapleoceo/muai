import { button, empty, errorPanel, h } from "../kit.js";
import { menuSections, parentOf, reloadPage, sectionOf } from "../apps.js";
import { patchChildren } from "../patch.js";
import { preserve } from "../preserve.js";
import { showStale } from "../stale.js";

const primaryTab = { sources: "Состояние", connectors: "Подключения", settings: "Режимы",
  tools: "Каталог", flows: "Сценарии" };

export function deskContent(desk) {
  const {wins, render, mount} = desk;
  /** Экран Офиса монтируется один раз; повторный показ — обновление без потери набранного. */
  function showMounted(w, view, quiet, params, force) {
    w.rendered.hidden = true;
    for (const [key, slot] of w.mounted) slot.node.hidden = key !== w.section;
    // Сначала наверх: экран может сразу прокрутить себя к месту из адреса.
    if (!quiet) w.body.scrollTop = 0;
    const slot = w.mounted.get(w.section);
    if (slot) {
      if ((params?.group || params?.area || params?.search !== undefined || params?.key || params?.routeKey || params?.name) && slot.view.aim) slot.view.aim(params);
      else slot.view.refresh({ keepInput: !force });
    } else {
      const node = h("div", { class: "ov", "data-view": w.section });
      w.body.append(node);
      w.mounted.set(w.section, { node, view: mount(w.section, view, node, params) });
    }
    w.updated = Date.now();
  }

  function updateStudio(w, current, next) {
    // Во время запроса могли открыть диалог или начать редактирование.
    if (desk.active !== w.id || document.hidden || w.panel.open || w.body.contains(document.activeElement)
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

  /** Живое событие очереди: экраны Офиса во всех видимых окнах, без потери набранного. `all` — и остальные экраны. */
  function refreshVisible({ all = false } = {}) {
    const jobs = [...wins.values()].filter((w) => !w.min && (all || ["inbox", "tasks", "sla", "finance"].includes(w.section)))
      .map((w) => w.mounted.get(w.section)?.view.refresh({ keepInput: true }));
    return Promise.all(jobs).then((results) => !results.includes(false));
  }

  return {refresh, views, refreshVisible};
}

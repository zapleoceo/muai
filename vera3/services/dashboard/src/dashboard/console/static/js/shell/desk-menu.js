import { APPS, appOf, menuSections, parentOf } from "../apps.js";
import { attentionLabel, paintAttention, sumAttention } from "./attention-ring.js";
import { button, h } from "../kit.js";

export function deskMenu(desk) {
  const {attention, wins, dock} = desk;

  /** Принять сводку сервера `{sections, unavailable}`. Раздел, чей источник не ответил, держит прежнее число. */
  function setAttention(summary) {
    const lost = new Set(summary.unavailable ?? []);
    for (const [key, counts] of Object.entries(summary.sections ?? {})) {
      if (!lost.has(key)) attention.set(key, counts);
    }
    repaint();
  }

  /** Числа окна: на своём пункте раздел показывает свои и вложенные, кнопка в доке и мобильное меню — тоже. */
  function totals(id) {
    const shown = new Set(menuSections(id, desk.studioEnabled).map(([key]) => key));
    const own = new Map();
    for (const [key, counts] of attention) {
      const destination = ({"prompt-proposals":"inbox",approvals:"inbox",policy:"agents-live"})[key] || key;
      const top = parentOf(destination);
      if (appOf(destination) !== id || !shown.has(top)) continue;
      own.set(top, [...(own.get(top) ?? []), counts]);
    }
    return own;
  }

  function repaint() {
    for (const id of Object.keys(APPS)) {
      const parts = totals(id);
      const win = wins.get(id);
      paintAttention(dock.querySelector(`[data-id="${id}"]`), sumAttention([...parts.values()].flat()));
      if (!win) continue;
      for (const item of win.side.querySelectorAll("[data-section]")) {
        const key = item.dataset.section;
        // Вложенный пункт показывает своё, родитель — своё и вложенных.
        const nested = parentOf(key) !== key;
        paintAttention(item, nested ? attention.get(key) : sumAttention(parts.get(key) ?? []));
      }
      for (const option of win.sections.options) {
        const key = option.value;
        const counts = parentOf(key) !== key ? attention.get(key) : sumAttention(parts.get(key) ?? []);
        const label = counts && attentionLabel(counts);
        option.textContent = label ? `${option.dataset.label} · ${label}` : option.dataset.label;
      }
    }
  }

  function fillMenu(w) {
    const sections = menuSections(w.id, desk.studioEnabled);
    for (const item of w.side.querySelectorAll("[data-section]")) item.remove();
    w.sections.replaceChildren();
    for (const [key, label, sym] of sections) {
      const item = button(label, () => desk.open(w.id, key), "item", sym, key);
      item.dataset.section = key;
      if (parentOf(key) !== key) item.classList.add("nested");
      w.side.append(item);
      const option = h("option", { value: key }, label);
      option.dataset.label = label;
      w.sections.append(option);
    }
    w.sections.value = w.section;
    highlight(w);
    repaint();
  }

  function studioMenu(enabled) {
    if (desk.studioEnabled === enabled) return;
    desk.studioEnabled = enabled;
    const team = wins.get("team");
    if (team) fillMenu(team);
  }

  function highlight(w) {
    const key = w.compactNav ? w.section : parentOf(w.section);
    if (w.id === "team") w.side.parentElement.hidden = w.section === "agents-live" && w.sections.options.length === 1;
    for (const btn of w.side.querySelectorAll("button[data-section]")) {
      btn.classList.toggle("selected", btn.dataset.section === key);
    }
  }

  return {setAttention, repaint, fillMenu, studioMenu, highlight};
}

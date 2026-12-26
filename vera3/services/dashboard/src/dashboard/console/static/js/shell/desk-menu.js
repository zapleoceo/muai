import { button, h, span } from "../kit.js";
import { menuSections, parentOf } from "../apps.js";

export function deskMenu(desk) {
  const {counters, wins, dock} = desk;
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

  function fillMenu(w) {
    const sections = menuSections(w.id, desk.studioEnabled);
    for (const item of w.side.querySelectorAll("[data-section]")) item.remove();
    w.sections.replaceChildren();
    for (const [key, label, sym] of sections) {
      const item = button(label, () => desk.open(w.id, key), "item", sym, key);
      item.dataset.section = key;
      if (parentOf(key) !== key) item.classList.add("nested");
      w.side.append(item);
      w.sections.append(h("option", { value: key }, label));
    }
    w.sections.value = w.section;
    highlight(w);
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

  return {badge, paintBadges, fillMenu, studioMenu, highlight};
}

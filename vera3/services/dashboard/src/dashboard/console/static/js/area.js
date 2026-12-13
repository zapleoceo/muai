/** Область «Работа / Личное»: один выбор на сводку и канбан. Только фильтр показа, не права. */
import { h } from "./dom.js";

export const AREAS = [["all", "Все"], ["work", "Работа"], ["personal", "Личное"]];
// ключ доски: проект там же; сводка читает и пишет только поле area
const STORE = "console.kanban";
export const AREA_EVENT = "console-area";

function saved() {
  try {
    const value = JSON.parse(localStorage.getItem(STORE));
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

export function loadArea() {
  const { area } = saved();
  return AREAS.some(([id]) => id === area) ? area : "all";
}

/** Смена области сбрасывает проект доски и просит открытые окна перерисоваться. */
export function saveArea(area) {
  localStorage.setItem(STORE, JSON.stringify({ ...saved(), area, project: "" }));
  dispatchEvent(new Event(AREA_EVENT));
}

export const inArea = (item, area) => area === "all" || item.area === area;

export function areaSwitch(current, change) {
  return h("div", { class: "segmented", role: "group", "aria-label": "Область" },
    ...AREAS.map(([id, label]) => h("button", {
      type: "button", "data-area": id, "aria-pressed": String(current === id),
      onclick: () => change(id),
    }, label)));
}

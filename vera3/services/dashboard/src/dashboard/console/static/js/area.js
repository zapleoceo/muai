/** Область «Работа / Личное» у виртуального офиса и канбана. Только фильтр показа, не права. */

export const AREAS = [["all", "Все"], ["work", "Работа"], ["personal", "Личное"]];
// ключ доски: проект там же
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

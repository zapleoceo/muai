/** Значки приложений — на столе и на домашнем экране телефона, — счётчики на них и выход. */
import { api } from "../api.js";
import { APPS, LAUNCHABLE } from "../apps.js";
import { h } from "../dom.js";
import { icon } from "../icons.js";

const counts = new Map();
const STEP = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 };

/** Счётчик переживает перерисовку панели: новый значок берёт последнее значение. */
export function badge(id) {
  const n = counts.get(id) ?? 0;
  return h("span", { class: "badge-count", "data-badge-for": id, hidden: n === 0 }, String(n));
}

export function setBadge(id, n) {
  counts.set(id, n);
  for (const slot of document.querySelectorAll(`[data-badge-for="${id}"]`)) {
    slot.textContent = String(n);
    slot.hidden = n === 0;
  }
}

export async function signOut() {
  await api.logout();
  location.reload();
}

/** На столе щелчок выделяет, двойной щелчок и Enter открывают; на телефоне открывает касание. */
export function launcher({ open, tap = false, className = "" }) {
  const tiles = LAUNCHABLE.map((id) => h("button", {
    type: "button", class: "launch", "data-launch": id, title: APPS[id].title,
  }, h("span", { class: "launch-icon" }, icon(APPS[id].icon), badge(id)),
  h("span", { class: "launch-label" }, APPS[id].title)));
  const grid = h("div", { class: `launcher ${className}`.trim(), role: "group", "aria-label": "Приложения" }, ...tiles);

  const select = (tile) => tiles.forEach((t) => t.classList.toggle("selected", t === tile));
  for (const tile of tiles) {
    const id = tile.dataset.launch;
    tile.addEventListener("click", () => (tap ? open(id) : select(tile)));
    if (!tap) tile.addEventListener("dblclick", () => open(id));
  }
  grid.addEventListener("click", (event) => { if (event.target === grid) select(null); });
  grid.addEventListener("keydown", (event) => {
    const at = tiles.indexOf(document.activeElement);
    if (at < 0) return;
    if (event.key === "Enter") {
      event.preventDefault();
      open(tiles[at].dataset.launch);
      return;
    }
    if (!STEP[event.key]) return;
    event.preventDefault();
    const next = tiles[(at + STEP[event.key] + tiles.length) % tiles.length];
    next.focus();
    if (!tap) select(next);
  });
  return grid;
}

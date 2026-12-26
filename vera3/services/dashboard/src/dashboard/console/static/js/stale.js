/** Обновление не удалось, на экране прежние данные: отметка сверху с их временем. */
import { h } from "./dom.js";
import { when } from "./format.js";

/** @param {number} at когда данные прочитаны, мс */
export const staleText = (at) => `Данные устарели, прочитаны ${when(new Date(at).toISOString())}.`;

export const staleMark = (root) => root.querySelector(":scope > .load-stale");

export function showStale(root, at, retry) {
  const text = staleText(at);
  // Повторный сбой не перечитывает отметку вслух.
  if (staleMark(root)?.dataset.at === text) return;
  clearStale(root);
  root.prepend(h("p", { class: "muted load-stale", role: "status", "data-key": "load-stale", "data-at": text },
    text, " ", h("button", { type: "button", class: "text", onclick: () => retry() }, "Обновить")));
}

export function clearStale(root) {
  staleMark(root)?.remove();
}

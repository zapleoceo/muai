import { h } from "../kit.js";

export function stepHandle(index, rows, move) {
  let drag = null;
  const title = "Перетащить шаг " + (index + 1) + " · ↑ / ↓";

  function paneBounds() {
    const rect = drag.pane.getBoundingClientRect();
    return { top: Math.max(0, rect.top), bottom: Math.min(window.innerHeight, rect.top + drag.pane.clientHeight),
      left: Math.max(0, rect.left), right: Math.min(window.innerWidth, rect.left + drag.pane.clientWidth) };
  }

  function targetAt() {
    const { x, y } = drag;
    const bounds = paneBounds();
    const list = rows.getBoundingClientRect();
    const top = Math.max(bounds.top, list.top), bottom = Math.min(bounds.bottom, list.bottom);
    if (x < Math.max(bounds.left, list.left) || x > Math.min(bounds.right, list.right) || y < top || y > bottom) return null;
    let target = null, nearest = Infinity;
    for (const row of rows.children) {
      if (!row.classList.contains("bq-edit-step")) continue;
      const rect = row.getBoundingClientRect();
      const visibleTop = Math.max(top, rect.top), visibleBottom = Math.min(bottom, rect.bottom);
      if (visibleTop >= visibleBottom) continue;
      const gap = Math.max(visibleTop - y, y - visibleBottom, 0);
      if (gap < nearest) {
        target = row;
        nearest = gap;
      }
      if (gap === 0) break;
    }
    return target;
  }

  function mark(row) {
    drag.target?.classList.remove("bq-drop-target");
    drag.target = row;
    if (row !== drag.source) row?.classList.add("bq-drop-target");
  }

  function clear() {
    if (!drag) return;
    if (drag.frame !== null) cancelAnimationFrame(drag.frame);
    mark(null);
    drag.source.classList.remove("bq-dragging");
    drag = null;
  }

  function scrollAtEdge() {
    if (!drag) return;
    drag.frame = null;
    const { pane, x, y } = drag;
    const { top, bottom, left, right } = paneBounds();
    if (x < left || x > right || y < top || y > bottom) return;
    const edge = Math.min(32, (bottom - top) / 4);
    const dy = y < top + edge ? -Math.ceil((top + edge - y) / 3)
      : y > bottom - edge ? Math.ceil((y - bottom + edge) / 3) : 0;
    if (!dy) return;
    const before = pane.scrollTop;
    pane.scrollTop += dy;
    if (pane.scrollTop === before) return;
    mark(targetAt());
    drag.frame = requestAnimationFrame(scrollAtEdge);
  }

  return h("button", {
    type: "button", class: "bq-grip", title, "aria-label": title,
    onkeydown: event => {
      const offset = event.key === "ArrowUp" ? -1 : event.key === "ArrowDown" ? 1 : 0;
      if (!offset) return;
      event.preventDefault();
      move(index, index + offset);
    },
    onpointerdown: event => {
      if (!event.isPrimary || event.button !== 0) return;
      const grip = event.currentTarget;
      const pane = rows.closest(".bq-detail");
      if (!pane) return;
      event.preventDefault();
      grip.focus({ preventScroll: true });
      grip.setPointerCapture(event.pointerId);
      drag = { id: event.pointerId, x: event.clientX, y: event.clientY, pane,
        source: grip.closest(".bq-edit-step"), target: null, started: false, frame: null };
    },
    onpointermove: event => {
      if (drag?.id !== event.pointerId) return;
      if (!drag.started && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 5) return;
      drag.started = true;
      drag.x = event.clientX;
      drag.y = event.clientY;
      drag.source.classList.add("bq-dragging");
      mark(targetAt());
      if (drag.frame === null) drag.frame = requestAnimationFrame(scrollAtEdge);
    },
    onpointerup: event => {
      if (drag?.id !== event.pointerId) return;
      drag.x = event.clientX;
      drag.y = event.clientY;
      const to = drag.started ? [...rows.children].indexOf(targetAt()) : -1;
      clear();
      move(index, to);
    },
    onpointercancel: clear,
    onlostpointercapture: clear,
  }, h("span", { "aria-hidden": "true" }, "⠿"), h("b", { "aria-hidden": "true" }, String(index + 1)));
}

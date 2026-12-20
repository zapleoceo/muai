import { h } from "../kit.js";

export function stepHandle(index, rows, move) {
  let drag = null;
  const title = "Перетащить шаг " + (index + 1) + " · ↑ / ↓";

  function targetAt(event) {
    const hit = document.elementFromPoint(event.clientX, event.clientY)?.closest(".bq-edit-step");
    return hit?.parentElement === rows ? hit : null;
  }

  function mark(row) {
    drag.target?.classList.remove("bq-drop-target");
    drag.target = row;
    if (row !== drag.source) row?.classList.add("bq-drop-target");
  }

  function clear() {
    if (!drag) return;
    mark(null);
    drag.source.classList.remove("bq-dragging");
    drag = null;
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
      event.currentTarget.setPointerCapture(event.pointerId);
      drag = { id: event.pointerId, x: event.clientX, y: event.clientY,
        source: event.currentTarget.closest(".bq-edit-step"), target: null, started: false };
    },
    onpointermove: event => {
      if (drag?.id !== event.pointerId) return;
      if (!drag.started && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 5) return;
      drag.started = true;
      drag.source.classList.add("bq-dragging");
      mark(targetAt(event));
    },
    onpointerup: event => {
      if (drag?.id !== event.pointerId) return;
      const to = drag.started ? [...rows.children].indexOf(targetAt(event)) : -1;
      clear();
      move(index, to);
    },
    onpointercancel: clear,
    onlostpointercapture: clear,
  }, h("span", { "aria-hidden": "true" }, "⠿"), h("b", { "aria-hidden": "true" }, String(index + 1)));
}

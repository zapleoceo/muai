/** Порядок окон и док; состояние принадлежит одному столу. */

export function deskStack(desk) {
  const {wins, order, dock, onChange} = desk;
  /** Окна поверх дашборда: порядок наложения — порядок в `order`, дашборд всегда внизу. */
  function sync() {
    order.forEach((id, i) => {
      const w = wins.get(id);
      w.el.hidden = Boolean(w.min);
      w.el.style.zIndex = String(i + 1);
      w.el.classList.toggle("front", id === desk.active);
    });
    dock.querySelectorAll("button").forEach((el) => {
      el.classList.toggle("open", wins.has(el.dataset.id));
      el.setAttribute("aria-pressed", String(el.dataset.id === desk.active));
    });
    desk.updateCoverage();
    if (!desk.active) desk.state.onReveal?.();
  }

  const topVisible = () => [...order].reverse().find((id) => !wins.get(id).min) ?? null;

  function raise(id) {
    const w = wins.get(id);
    w.min = false;
    desk.active = id;
    order.splice(0, order.length, ...order.filter((x) => x !== id), id);
    sync();
  }

  /** «Показать стол»: все окна свёрнуты, дашборд виден целиком. */
  function reveal() {
    for (const w of wins.values()) w.min = true;
    desk.active = null;
    sync();
    onChange();
  }

  function minimize(id) {
    const w = wins.get(id);
    const focused = w.el.contains(document.activeElement);
    w.min = true;
    desk.active = topVisible();
    sync();
    if (focused) dock.querySelector(`[data-id="${id}"]`)?.focus();
    onChange();
  }

  function close(w) {
    const {id} = w;
    const focused = w.el.contains(document.activeElement);
    wins.delete(id);
    order.splice(order.indexOf(id), 1);
    w.el.remove();
    for (const slot of w.mounted.values()) slot.view.dispose?.();
    desk.active = topVisible();
    sync();
    if (focused) dock.querySelector(`[data-id="${id}"]`)?.focus();
    onChange();
  }

  return {raise, reveal, minimize, close};
}

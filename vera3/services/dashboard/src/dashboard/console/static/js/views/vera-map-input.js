/** Жесты карты: перетаскивание, щипок, колесо, касание и клавиши. О людях ничего не знает. */
const ARROWS = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
const DRAG_FROM = 5;
const PAN_STEP = 70;

/** @returns {() => void} снять обработчики */
export function mapInput(area, act) {
  const pointers = new Map(), gone = new AbortController();
  const on = (name, fn, options = {}) => area.addEventListener(name, fn, { signal: gone.signal, ...options });
  let dragged = false;
  const position = e => {
    const rect = area.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  };
  const reach = e => e.pointerType === "touch" ? 20 : 7;

  on("pointerdown", e => {
    if (e.button !== 0 || pointers.size >= 2) return;
    if (!pointers.size) dragged = false;
    pointers.set(e.pointerId, position(e));
    area.setPointerCapture(e.pointerId);
  });
  on("pointermove", e => {
    const now = position(e), before = pointers.get(e.pointerId);
    if (!before) {
      if (e.pointerType !== "touch") act.hover(act.hit(now.x, now.y, reach(e)), now.x, now.y);
      return;
    }
    const dx = now.x - before.x, dy = now.y - before.y;
    const other = [...pointers].find(([id]) => id !== e.pointerId)?.[1];
    if (!dragged && !other && Math.hypot(dx, dy) < DRAG_FROM) return;
    dragged = true;
    act.hover(null);
    area.classList.add("vera-map-dragging");
    pointers.set(e.pointerId, now);
    if (other) {
      const was = Math.max(1, Math.hypot(before.x - other.x, before.y - other.y));
      act.zoom(Math.hypot(now.x - other.x, now.y - other.y) / was, (now.x + other.x) / 2, (now.y + other.y) / 2);
      act.pan(dx / 2, dy / 2);
    } else act.pan(dx, dy);
  });
  const end = e => {
    if (!pointers.delete(e.pointerId) || pointers.size) return;
    area.classList.remove("vera-map-dragging");
    if (dragged || e.type !== "pointerup") return;
    const { x, y } = position(e), person = act.hit(x, y, reach(e));
    act.hover(null);
    if (person) act.pick(person);
  };
  on("pointerup", end);
  on("pointercancel", end);
  on("pointerleave", () => act.hover(null));
  // Колесо отдаём странице, когда отдалять уже некуда: карта не запирает прокрутку.
  on("wheel", e => {
    const { x, y } = position(e);
    const delta = Math.max(-160, Math.min(160, e.deltaY));
    if (act.zoom(Math.exp(-delta * (e.ctrlKey ? .01 : .0022)), x, y) || e.ctrlKey) e.preventDefault();
    act.hover(null);
  }, { passive: false });
  on("keydown", e => {
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    const arrow = ARROWS[e.key];
    if (arrow && e.shiftKey) act.pan(-arrow[0] * PAN_STEP, -arrow[1] * PAN_STEP);
    else if (arrow) act.walk(...arrow);
    else if (e.key === "Enter") act.open(e.shiftKey);
    else if (e.key === "Escape" || e.key === "Backspace") { if (!act.back()) return; }
    else if (e.key === "+" || e.key === "=") act.zoom(1.4);
    else if (e.key === "-") act.zoom(1 / 1.4);
    else if (e.key === "0") act.fit();
    else return;
    e.preventDefault();
    e.stopPropagation();
  });
  on("blur", act.blur);
  return () => gone.abort();
}

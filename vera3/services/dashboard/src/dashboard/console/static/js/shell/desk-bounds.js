import { resetArrangement } from "./arrange.js";

const COMPACT_NAV = 740;
const clamp = (v, a, b) => Math.max(a, Math.min(v, b));

export function deskBounds(desk) {
  const {stage, compact, layout, wins} = desk;
  function bounds(w) {
    const W = stage.clientWidth;
    const H = stage.clientHeight;
    const width = Math.min(W * 0.94, 1360);
    const height = H * 0.95;
    const [x, y, a, b] = w.rect || [(W - width) / 2, (H - height) / 2, width, height];
    const ww = clamp(a, Math.min(615, W), W);
    const hh = clamp(b, Math.min(H, 340), H);
    const rect = compact.matches || w.max ? [0, 0, W, H] : [clamp(x, 0, W - ww), clamp(y, 0, H - hh), ww, hh];
    ["left", "top", "width", "height"].forEach((p, i) => { w.el.style[p] = `${Math.round(rect[i])}px`; });
    w.el.classList.toggle("max", Boolean(w.max));
    desk.updateCoverage();
    w.moveHandle.tabIndex = compact.matches || w.max ? -1 : 0;
    w.maximize.title = w.max ? "Восстановить размер" : "Развернуть";
    w.maximize.setAttribute("aria-label", w.maximize.title);
    const compactNav = Math.round(rect[2]) <= COMPACT_NAV;
    if (w.compactNav !== compactNav) {
      w.compactNav = compactNav;
      desk.highlight(w);
    }
  }

  /** Положение окна, каким его видно (после зажима в пределы стола), — его и храним. */
  const shown = (w) => [w.el.offsetLeft, w.el.offsetTop, w.el.offsetWidth, w.el.offsetHeight];

  function adjust(w, [x, y, width, height], dx, dy, resize) {
    w.rect = resize ? [x, y, Math.min(stage.clientWidth - x, width + dx),
      Math.min(stage.clientHeight - y, height + dy)] : [x + dx, y + dy, width, height];
    bounds(w);
  }

  function rememberBounds(w) {
    w.rect = shown(w);
    layout.set(w.id, { rect: w.rect, max: false });
  }

  function drag(w, handle, resize) {
    handle.onpointerdown = (e) => {
      if ((!resize && e.target.closest("button")) || w.max || e.button || compact.matches || w.dragging) return;
      const origin = shown(w);
      let moved = false;
      handle.setPointerCapture(e.pointerId);
      w.dragging = true;
      handle.onpointermove = (m) => {
        if (m.pointerId !== e.pointerId || compact.matches) return;
        const dx = m.clientX - e.clientX;
        const dy = m.clientY - e.clientY;
        moved ||= dx !== 0 || dy !== 0;
        if (!moved) return;
        w.el.classList.add("dragging");
        adjust(w, origin, dx, dy, resize);
      };
      handle.onlostpointercapture = (end) => {
        if (end.pointerId !== e.pointerId) return;
        handle.onpointermove = null;
        w.dragging = false;
        w.el.classList.remove("dragging");
        if (moved && !compact.matches) rememberBounds(w);
      };
    };
  }

  function keyboardBounds(w, handle, resize) {
    const directions = new Map([["ArrowLeft", [-1, 0]], ["ArrowRight", [1, 0]],
      ["ArrowUp", [0, -1]], ["ArrowDown", [0, 1]]]);
    handle.addEventListener("keydown", (event) => {
      const direction = directions.get(event.key);
      if (!direction || compact.matches || w.max || event.ctrlKey || event.metaKey || event.altKey) return;
      event.preventDefault();
      const step = event.shiftKey ? 4 : 20;
      adjust(w, shown(w), direction[0] * step, direction[1] * step, resize);
      rememberBounds(w);
    });
  }

  /** Положение и размер из настройки сервера; окно в движении не трогаем. */
  function applyLayout() {
    for (const w of wins.values()) {
      if (w.dragging) continue;
      const saved = layout.get(w.id);
      w.rect = saved?.rect ?? null;
      w.max = saved?.max ?? false;
      bounds(w);
    }
  }

  /** «Сбросить размеры»: положение по умолчанию и удаление настройки на сервере. */
  function reset() {
    for (const w of wins.values()) {
      w.rect = null;
      w.max = false;
      bounds(w);
    }
    layout.reset();
    resetArrangement();
    if (!desk.active) desk.open("office");
  }

  return {bounds, shown, drag, keyboardBounds, applyLayout, reset};
}

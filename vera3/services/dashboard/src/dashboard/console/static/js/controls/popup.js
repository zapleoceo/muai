/** Один всплывающий слой для списка и календаря. Лежит в верхнем слое браузера, поэтому его не
 * обрезают окна и панели; внутри модального диалога остаётся кликабельным. */
const GAP = 6, EDGE = 8;
let current = null;

/** true, если у этого поля сейчас открыт слой. */
export const isOpen = anchor => current?.anchor === anchor;

export function closePopup(restore = false) {
  if (!current) return;
  const { anchor, panel, stop } = current;
  current = null;
  stop.abort();
  panel.remove();
  anchor.removeAttribute("aria-expanded");
  delete anchor.dataset.picking;
  if (restore && anchor.isConnected) anchor.focus({ preventScroll: true });
}

function place(anchor, panel) {
  const at = anchor.getBoundingClientRect();
  const width = document.documentElement.clientWidth;
  panel.style.minWidth = Math.min(at.width, width - EDGE * 2) + "px";
  panel.style.maxHeight = "";
  const height = panel.offsetHeight;
  const below = innerHeight - at.bottom - GAP - EDGE;
  const above = at.top - GAP - EDGE;
  const up = below < height && above > below;
  // Не помещается ни снизу, ни сверху (календарь на телефоне) — целиком поверх поля.
  const room = height > Math.max(below, above) ? innerHeight - EDGE * 2 : up ? above : below;
  panel.style.maxHeight = Math.min(height, room) + "px";
  const box = panel.getBoundingClientRect();
  panel.style.left = Math.max(EDGE, Math.min(at.left, width - box.width - EDGE)) + "px";
  const top = up ? at.top - GAP - box.height : at.bottom + GAP;
  panel.style.top = Math.max(EDGE, Math.min(top, innerHeight - box.height - EDGE)) + "px";
}

/** @returns {() => void} пересчитать положение после смены содержимого */
export function openPopup(anchor, panel) {
  closePopup();
  const stop = new AbortController();
  const options = { capture: true, signal: stop.signal };
  panel.classList.add("ctl-pop");
  panel.popover = "manual";
  (anchor.closest("dialog") || document.body).append(panel);
  panel.showPopover();
  anchor.setAttribute("aria-expanded", "true");
  anchor.dataset.picking = "";
  current = { anchor, panel, stop };

  // Ушли из слоя клавишей Tab: он не должен висеть открытым.
  panel.addEventListener("focusout", event => {
    const next = event.relatedTarget;
    if (next && next !== anchor && !panel.contains(next)) closePopup();
  });
  addEventListener("pointerdown", event => {
    if (!panel.contains(event.target) && event.target !== anchor) closePopup();
  }, options);
  const follow = event => { if (!panel.contains(event.target)) place(anchor, panel); };
  addEventListener("scroll", follow, options);
  addEventListener("resize", follow, options);
  addEventListener("hashchange", () => closePopup(), options);
  // Живое обновление может заменить поле или закрыть диалог: слой без поля не остаётся.
  const gone = new MutationObserver(() => { if (!anchor.isConnected || !anchor.checkVisibility()) closePopup(); });
  gone.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden", "open"] });
  stop.signal.addEventListener("abort", () => gone.disconnect());

  place(anchor, panel);
  return () => place(anchor, panel);
}

/** Все `select`, `input type=date` и `type=month` Пульта открывают общий список и общий календарь.
 * Подключается один раз на страницу: экраны ничего для этого не делают. */
import { openCalendar } from "./calendar.js";
import { openList } from "./list.js";
import { closePopup, isOpen } from "./popup.js";

const FIELDS = "select:not([multiple]):not([size]), input[type=date], input[type=month]";
const SELECT_KEYS = new Set(["Enter", " ", "ArrowDown", "ArrowUp", "F4"]);
const TAP_SLOP = 10;

const fieldOf = node => node instanceof Element && node.matches(FIELDS) && !node.disabled && !node.readOnly
  ? node : null;

function toggle(field) {
  if (isOpen(field)) { closePopup(true); return; }
  field.focus({ preventScroll: true });
  (field.tagName === "SELECT" ? openList : openCalendar)(field);
}

export function installControls() {
  if (document.documentElement.dataset.controls) return;
  document.documentElement.dataset.controls = "ready";
  let touch = null;

  addEventListener("mousedown", event => {
    const field = event.button === 0 && fieldOf(event.target);
    if (!field) return;
    event.preventDefault();
    toggle(field);
  }, true);

  // Телефон открывает системный список по касанию раньше mousedown.
  addEventListener("touchstart", event => {
    const point = event.changedTouches[0];
    touch = fieldOf(event.target) && { x: point.clientX, y: point.clientY, target: event.target };
  }, { capture: true, passive: true });
  addEventListener("touchend", event => {
    const start = touch, point = event.changedTouches[0];
    touch = null;
    if (!start || start.target !== event.target || !event.cancelable) return;
    if (Math.hypot(point.clientX - start.x, point.clientY - start.y) > TAP_SLOP) return;
    event.preventDefault();
    toggle(start.target);
  }, { capture: true, passive: false });

  addEventListener("keydown", event => {
    const field = fieldOf(event.target);
    if (!field || event.ctrlKey || event.metaKey) return;
    // В поле даты стрелки меняют число, а Enter отправляет форму: это остаётся как было.
    const opens = field.tagName === "SELECT" ? SELECT_KEYS.has(event.key)
      : event.key === "F4" || event.key === " " || (event.altKey && event.key === "ArrowDown");
    if (!opens) return;
    event.preventDefault();
    event.stopPropagation();
    toggle(field);
  }, true);
}

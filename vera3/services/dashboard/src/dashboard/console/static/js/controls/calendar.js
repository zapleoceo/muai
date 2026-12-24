/** Календарь для `input type=date` и `type=month`. Значение остаётся в самом поле
 * (`ГГГГ-ММ-ДД` или `ГГГГ-ММ`), поэтому проверки форм и обработчики не меняются. */
import { h } from "../dom.js";
import { closePopup, openPopup } from "./popup.js";

const DAY = 86400000;
const MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
  "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

const iso = date => date.toISOString().slice(0, 10);
const utc = (year, month, day) => new Date(Date.UTC(year, month, day));
function parse(text) {
  const [year, month, day] = String(text || "").split("-").map(Number);
  return year && month ? utc(year, month - 1, day || 1) : null;
}
function today() {
  const now = new Date();
  return utc(now.getFullYear(), now.getMonth(), now.getDate());
}
/** Тот же день в соседнем месяце; 31 января минус месяц не перескакивает в декабрь+. */
function shift(date, months) {
  const first = utc(date.getUTCFullYear(), date.getUTCMonth() + months, 1);
  const length = utc(first.getUTCFullYear(), first.getUTCMonth() + 1, 0).getUTCDate();
  return utc(first.getUTCFullYear(), first.getUTCMonth(), Math.min(date.getUTCDate(), length));
}

export function openCalendar(input) {
  const monthly = input.type === "month";
  const length = monthly ? 7 : 10;
  const stamp = date => iso(date).slice(0, length);
  const low = input.min || "", high = input.max || "";
  const allowed = value => (!low || value >= low) && (!high || value <= high);
  const clamp = date => !allowed(stamp(date)) && parse(low && stamp(date) < low ? low : high) || date;

  let cursor = clamp(parse(input.value) || today());
  let view = monthly ? "months" : "days";
  const title = h("button", { type: "button", class: "ctl-cal-title", "aria-live": "polite",
    onclick: () => { if (!monthly) { view = view === "days" ? "months" : "days"; draw(true); } } });
  const arrow = (label, sign, text) => h("button", { type: "button", class: "ctl-cal-arrow", "aria-label": label,
    onclick: () => { cursor = shift(cursor, sign * (view === "days" ? 1 : 12)); draw(false); } }, text);
  const grid = h("div", { class: "ctl-cal-grid" });
  const foot = h("div", { class: "ctl-cal-foot" },
    h("button", { type: "button", class: "ctl-link", disabled: !allowed(stamp(today())),
      onclick: () => choose(stamp(today())) }, monthly ? "Этот месяц" : "Сегодня"),
    !input.required && h("button", { type: "button", class: "ctl-link", onclick: () => choose("") }, "Очистить"));
  const panel = h("div", { class: "ctl-cal", role: "dialog",
    "aria-label": input.getAttribute("aria-label") || input.labels?.[0]?.querySelector("span")?.textContent || "Выбор даты" },
    h("div", { class: "ctl-cal-head" }, arrow("Назад", -1, "‹"), title, arrow("Вперёд", 1, "›")), grid, foot);
  let replace = () => {};

  function choose(value) {
    const changed = input.value !== value;
    input.value = value;
    closePopup(true);
    if (!changed) return;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function cell(value, text, label, extra) {
    const focused = value === stamp(cursor).slice(0, value.length);
    return h("button", { type: "button", class: "ctl-cell" + extra, "data-value": value, "aria-label": label,
      "aria-pressed": String(value === input.value), disabled: !allowed(value), tabIndex: focused ? 0 : -1,
      onclick: () => {
        if (value.length === length) return choose(value);
        cursor = clamp(parse(value));
        view = "days";
        draw(true);
      } }, text);
  }

  function draw(focus) {
    const year = cursor.getUTCFullYear(), month = cursor.getUTCMonth();
    title.textContent = view === "days" ? MONTHS[month] + " " + year : String(year);
    grid.dataset.view = view;
    if (view === "months") {
      grid.replaceChildren(...MONTHS.map((name, i) => {
        const value = iso(utc(year, i, 1)).slice(0, 7);
        const node = cell(value, name.slice(0, 3), name + " " + year,
          value === iso(today()).slice(0, 7) ? " now" : "");
        if (!monthly) node.disabled = Boolean((low && value < low.slice(0, 7)) || (high && value > high.slice(0, 7)));
        return node;
      }));
    } else {
      const first = utc(year, month, 1);
      const start = first.getTime() - ((first.getUTCDay() + 6) % 7) * DAY;
      grid.replaceChildren(...WEEKDAYS.map(name => h("span", { class: "ctl-weekday" }, name)),
        ...Array.from({ length: 42 }, (_, i) => {
          const date = new Date(start + i * DAY), value = iso(date);
          const other = date.getUTCMonth() === month ? "" : " other";
          return cell(value, String(date.getUTCDate()), date.getUTCDate() + " " + MONTHS[date.getUTCMonth()] +
            " " + date.getUTCFullYear(), other + (value === iso(today()) ? " now" : ""));
        }));
    }
    replace();
    if (focus) grid.querySelector('[tabindex="0"]')?.focus({ preventScroll: true });
  }

  panel.addEventListener("keydown", event => {
    const key = event.key;
    if (key === "Tab") return;
    event.stopPropagation();
    if (key === "Escape") { event.preventDefault(); closePopup(true); return; }
    if (!event.target.classList.contains("ctl-cell")) return;
    const across = view === "days" ? 7 : 3;
    const move = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -across, ArrowDown: across }[key];
    let next = null;
    if (move !== undefined) next = view === "days" ? new Date(cursor.getTime() + move * DAY) : shift(cursor, move);
    else if (key === "PageUp" || key === "PageDown") {
      next = shift(cursor, (key === "PageUp" ? -1 : 1) * (view === "days" && !event.shiftKey ? 1 : 12));
    } else if (view === "days" && (key === "Home" || key === "End")) {
      const weekday = (cursor.getUTCDay() + 6) % 7;
      next = new Date(cursor.getTime() + (key === "Home" ? -weekday : 6 - weekday) * DAY);
    }
    if (!next) return;
    event.preventDefault();
    cursor = clamp(next);
    draw(true);
  });

  draw(false);
  replace = openPopup(input, panel);
  grid.querySelector('[tabindex="0"]')?.focus({ preventScroll: true });
}

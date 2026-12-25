/** Сколько времени осталось карточкам колонки: «(15 мин — 2 ч)» в её заголовке.
 * Только готовые данные карточек: оценка остатка работы и срок ожидания. */
import { duration, hoursLabel, utcMs } from "../format.js";

const known = (values) => values.filter(Number.isFinite);

/** Число то же, что в «Осталось ≈» на карточке; меньше часа — в минутах. */
function workLabel(hours) {
  if (hours <= 0) return "сейчас";
  return hours < 1 ? duration(Math.max(60, Math.round(hours * 3600))) : hoursLabel(hours);
}

const waitLabel = (ms) => ms <= 0 ? "сейчас" : duration(Math.max(60, ms / 1000));

function range(values, label) {
  if (!values.length) return "";
  const from = label(Math.min(...values)), to = label(Math.max(...values));
  return from === to ? `(${from})` : `(${from} — ${to})`;
}

export const RANGES = {
  work: (items) => range(known(items.map((item) => item.remaining_hours)), workLabel),
  waiting: (items, now = Date.now()) => range(
    known(items.map((item) => utcMs(item.waiting_until))).map((at) => at - now), waitLabel),
};

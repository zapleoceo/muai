/** Время на Ганте: разбор, подписи и промежутки словами. */
import { parseUtc, when } from "../format.js";

export const clock = new Intl.DateTimeFormat("ru-RU", {hour:"2-digit",minute:"2-digit"});
export const date = new Intl.DateTimeFormat("ru-RU", {day:"2-digit",month:"2-digit"});
export const stamp = value => +parseUtc(value);
const sameDay = (a, b) => new Date(a).toDateString() === new Date(b).toDateString();

/** «с 10:12 по 11:40», «24.12 с 10:12 по 11:40» или «с 24.12, 10:12 по 25.12, 03:00». Идущее сейчас без конца. */
export function span(bar, now) {
  const start = stamp(bar.start), end = stamp(bar.end);
  const day = sameDay(start, now) ? "" : date.format(start) + " ";
  if (bar.kind !== "plan" && end >= now) return "с " + day + clock.format(start);
  if (sameDay(start, end)) return `${day}с ${clock.format(start)} по ${clock.format(end)}`;
  return `с ${when(bar.start)} по ${when(bar.end)}`;
}

/** «10:12» или «10:12–10:40» для нескольких одинаковых событий, для другого дня с датой. */
export function hours(mark, now) {
  const at = stamp(mark.at), until = stamp(mark.until), day = sameDay(at, now) ? "" : date.format(at) + " ";
  const from = day + clock.format(at), to = clock.format(until);
  return clock.format(at) === to && sameDay(at, until) ? from : `${from}–${sameDay(at, until) ? "" : date.format(until) + " "}${to}`;
}

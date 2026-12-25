/** Слова для карты людей: кольца, давность, краткое имя. Кольцо — расчёт по общению, а не оценка отношений. */
import { plural } from "../ui.js";

export const RING_NAMES = ["Чаще всего", "Часто", "Регулярно", "Иногда", "Редко"];
/** Родных карта держит ближе, чем вышло бы по переписке: о частоте общения их место не говорит. */
export const KIN_NAME = "Родные, переписки мало";
export const ringText = person => person.lifted ? KIN_NAME : `Общение: ${RING_NAMES[person.ring].toLowerCase()}`;
export const typeNames = { person: "Человек", group: "Группа", supergroup: "Группа", channel: "Канал",
  organization: "Организация", project: "Проект" };
const DAY = 86400000;

export const daysText = n => `${n} ${plural(n, "день", "дня", "дней")} общения`;
export const dateText = iso => new Date(iso.slice(0, 10) + "T12:00:00")
  .toLocaleDateString("ru", { day: "numeric", month: "long", year: "numeric" });

/** Полных дней с даты; без даты — Infinity. */
export const ageDays = iso => iso ? Math.max(0, Math.floor((Date.now() - new Date(iso)) / DAY)) : Infinity;

export function agoText(iso) {
  const days = ageDays(iso);
  if (days === Infinity) return "переписки нет";
  if (days < 1) return "сегодня";
  if (days < 2) return "вчера";
  if (days < 31) return `${days} ${plural(days, "день", "дня", "дней")} назад`;
  if (days < 365) { const n = Math.floor(days / 30.5); return `${n} ${plural(n, "месяц", "месяца", "месяцев")} назад`; }
  const years = Math.floor(days / 365);
  return `${years} ${plural(years, "год", "года", "лет")} назад`;
}

export const initials = name => name.trim().split(/\s+/).slice(0, 2).map(w => Array.from(w)[0] || "").join("").toUpperCase() || "?";

/** «Имя Ф.» для тесных мест; одно слово возвращается как есть. */
export function shortName(name) {
  const [first, second] = name.trim().split(/\s+/);
  return second ? `${first} ${Array.from(second)[0]}.` : first;
}

/** Одна строка о человеке для подсказки и для чтения с экрана. */
export const summary = (person, circle) => [ringText(person), circle,
  person.days > 0 && daysText(person.days), agoText(person.last_at)].filter(Boolean).join(" · ");

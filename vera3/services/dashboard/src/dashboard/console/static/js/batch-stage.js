/** Карточку выдали исполнителю вместе с другими: её настоящий этап словами. Правило считает сервер
 * (docs/office-batches.md), здесь только подписи. Аренда сама по себе не значит, что работа началась. */
import { when } from "./format.js";

const WORDS = {
  given: { word: "выдана, не начата", tone: "neutral", group: "work" },
  next: { word: "начало не подтверждено", tone: "neutral", group: "work" },
  waiting: { word: "ждёт очереди", tone: "neutral", group: "work" },
  returned: { word: "вернули в очередь", tone: "warning", group: "new", since: true },
};
const HELD = ["in_progress", "stale_progress"];

/** Ждёт у исполнителя, пока он занят другой карточкой. Молчание о ней не застой. */
export const queued = (item) => ["given", "waiting"].includes(item.batch?.stage)
  && HELD.includes(item.state) && !item.waiting_until;

/** Подпись вместо «в работе», «нет движения» и «никто не взял» или null, если обычная подпись верна. */
export function batchStatus(item) {
  const stage = item.batch?.stage;
  const fits = queued(item) || (stage === "next" && item.state === "in_progress")
    || (stage === "returned" && item.state === "unassigned" && !item.waiting_until);
  return fits ? { ...WORDS[stage], at: item.batch.since } : null;
}

function ahead({ after, after_hidden: hidden }) {
  if (!after.length) return "другую карточку";
  return (after.length > 1 ? "карточки " : "карточку ") + after.join(", ") + (hidden ? " и ещё одну" : "");
}

/** Что произошло и когда, одной фразой. */
export function batchText(item) {
  const b = item.batch;
  if (!b) return null;
  const at = b.since ? " " + when(b.since) : "";
  switch (b.stage) {
    case "given": return `Выдана${at} вместе с другими, отчётов ещё нет`;
    case "next": return `Первая на очереди у исполнителя${at && " с" + at}, отчётов ещё нет`;
    case "active": return `Начата, первый отчёт${at}`;
    case "waiting": return `Выдана${at}, ждёт ${ahead(b)}`;
    case "parked": return `Отложена исполнителем${at}`;
    case "blocked": return `Остановлена${at}`;
    case "returned": return `Вернули в очередь${at}` + (b.reported ? "" : ", отчётов о работе не было");
    default: return null;
  }
}

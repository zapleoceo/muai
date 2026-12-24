/** Карточку выдали исполнителю вместе с другими: её настоящий этап словами. Правило считает сервер
 * (docs/office-batches.md), здесь только подписи. Аренда сама по себе не значит, что работа началась. */
import { when } from "./format.js";

const WORDS = {
  given: { word: "выдана, не начата", tone: "neutral", group: "waiting" },
  next: { word: "начало не подтверждено", tone: "neutral", group: "waiting" },
  waiting: { word: "ждёт очереди", tone: "neutral", group: "waiting" },
  returned: { word: "вернули в очередь", tone: "warning", group: "new", since: true },
};
const HELD = ["in_progress", "stale_progress"];

/** Держатель есть, а начало работы ничем не подтверждено. Ни одно число не считает такую карточку работой. */
export const notStarted = (item) => ["given", "next", "waiting"].includes(item.batch?.stage)
  && HELD.includes(item.state) && !item.waiting_until;

/** Другой вопрос: молчание о карточке ещё не застой. У той, чья очередь давно подошла, это уже проблема. */
export const mayBeSilent = (item) => notStarted(item) && !item.batch.overdue;

/** Название столбца со ждущими: срока у выданных и не начатых нет. */
export const waitingTitle = (items = []) => (items.some(notStarted) ? "Ждут" : "Ждут срока");

/** Подпись вместо «в работе», «нет движения» и «никто не взял» или null, если обычная подпись верна. */
export function batchStatus(item) {
  const stage = item.batch?.stage;
  const fits = mayBeSilent(item) || (stage === "returned" && item.state === "unassigned" && !item.waiting_until);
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
    case "active": return `Начата${at}` + (b.reported ? "" : ", отчётов ещё нет")
      + (b.after.length || b.after_hidden ? `, но сначала нужно закончить ${ahead(b)}` : "");
    case "waiting": return `Выдана${at}, ждёт ${ahead(b)}`;
    case "parked": return `Отложена исполнителем${at}`;
    case "blocked": return `Остановлена${at}`;
    case "returned": return `Вернули в очередь${at}` + (b.reported ? "" : ", отчётов о работе не было");
    default: return null;
  }
}

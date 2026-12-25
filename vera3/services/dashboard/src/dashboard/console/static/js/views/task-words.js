/** Записи журнала простыми словами: служебное отсеивается по правилам, текст не сочиняется. */
import { plain } from "../ui.js";

const LIMIT = 200;
/** Номера прогонов, версии, код, пути, таблицы: по ним вывода не сделать. */
const TECHNICAL = [
  /\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b/i, /https?:\/\//, /#\d{2,}/, /\d{6,}/, /[|{}<>=]/,
  /\b(?:PR|CI|SHA|run|job)\s*[#№:]?\s*\d/i, /прогон\p{L}*\s*[#№:]?\s*\d/iu, /\b[a-z0-9]+(?:_[a-z0-9]+)+\b/i, /[a-z][\w.-]*\/[\w.-]+/i,
  // Путь от корня и Windows, имя файла, ключ командной строки, JSON без фигурных скобок.
  /(?:^|[\s"'(:])[/~]\/?[a-z]/i, /[a-z]:\\|\\\w/i, /\b[a-z][\w-]*\.(?:py|js|ts|css|html|json|ya?ml|toml|md|sh|sql|log|txt|env|conf|db)\b/,
  /(?:^|\s)--[a-z]/i, /"[\w-]+"\s*:|\[\s*["\d[\]]/,
];
const technical = (text) => TECHNICAL.some((rule) => rule.test(text));

/** Отметки инструментов и прогонов: их пишет система, а не исполнитель. */
export const service = ({text, data}) => Boolean(data?.broker_run || data?.session_run) || /^\s*(?:(?:broker|status)\s*:|изменений в репозитории нет)/i.test(text ?? "");

/** Без разметки и без скобок, в которых только версии и номера. */
function clean(text) {
  return (text ?? "").replace(/^\s*(?:#+|[-*•]|\d+[.)])\s+/gm, "").replace(/\*\*|__|`/g, "")
    .replace(/\s*\([^()]*\)/g, (part) => technical(part) ? "" : part).trim();
}

/** Одна строка простыми словами или null: технический текст целиком не показываем и не переписываем. */
export function human(text) {
  const words = clean(plain(text));
  return /[\p{L}\p{N}]/u.test(words) && !technical(words) ? words : null;
}

const sentences = (text) => clean(text).split(/(?<=[.!?…])\s+|\n+/).map((part) => part.trim()).filter(Boolean);

/** Короткий понятный текст целиком или null. */
export function gist(text) {
  const parts = sentences(text), whole = parts.join(" ");
  return whole && parts.length <= 2 && whole.length <= LIMIT && !technical(whole) ? whole : null;
}

/** Первая целая понятная фраза длинного текста или null. Обрезков не бывает. */
export const lead = (text) => sentences(text).find((part) => part.length > 11 && part.length <= LIMIT && !technical(part)) ?? null;

const letters = (text) => plain(text).toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
/** Повтор уже показанного текста не несёт нового. */
export const repeats = (text, shown) => Boolean(text && shown) && ` ${letters(shown)} `.includes(` ${letters(text)} `);

/** Последняя запись о сделанном, понятная человеку: `{short, full, at}` или null. */
export function lastDone(events) {
  for (const event of [...events].reverse()) {
    if (!["progress", "done"].includes(event.kind) || service(event)) continue;
    const short = gist(event.text) ?? lead(event.text);
    if (short) return {short, full: event.text, at: event.at};
  }
  return null;
}

/** Записи журнала простыми словами: служебное отсеивается по правилам, текст не сочиняется. */
import { plain } from "../ui.js";

const LIMIT = 200;
/** Хеши, код, пути, таблицы, `ключ=значение`: владельцу это не читать нигде. */
const CODE = [
  /\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b/i, /https?:\/\//, /[|{}<>=]/, /\b[a-z0-9]+(?:_[a-z0-9]+)+\b/i, /[a-z][\w.-]*\/[\w.-]+/i,
  // Путь от корня и Windows, имя файла, ключ командной строки, JSON без фигурных скобок.
  /(?:^|[\s"'(:])[/~]\/?[a-z]/i, /[a-z]:\\|\\\w/i, /\b[a-z][\w-]*\.(?:py|js|ts|css|html|json|ya?ml|toml|md|sh|sql|log|txt|env|conf|db)\b/,
  /(?:^|\s)--[a-z]/i, /"[\w-]+"\s*:|\[\s*["\d[\]]/,
];
/** Номера PR, прогонов и версий: в отчёте о сделанном по ним вывода не сделать, а в ожидании номер и есть событие. */
const TECHNICAL = [...CODE, /#\d{2,}/, /\d{6,}/, /\b(?:PR|CI|SHA|run|job)\s*[#№:]?\s*\d/i, /прогон\p{L}*\s*[#№:]?\s*\d/iu];
const technical = (text, rules = TECHNICAL) => rules.some((rule) => rule.test(text));

/** Отметки инструментов и прогонов: их пишет система, а не исполнитель. */
export const service = ({text, data}) => Boolean(data?.broker_run || data?.session_run) || /^\s*(?:(?:broker|status)\s*:|изменений в репозитории нет)/i.test(text ?? "");

/** Без разметки и без скобок, в которых только версии и номера. */
function clean(text, rules) {
  return (text ?? "").replace(/^\s*(?:#+|[-*•]|\d+[.)])\s+/gm, "").replace(/\*\*|__|`/g, "")
    .replace(/\s*\([^()]*\)/g, (part) => technical(part, rules) ? "" : part).trim();
}

/** Строка об ожидании без кода или null: такой текст не показываем и не переписываем. Номер PR остаётся. */
export function human(text) {
  const words = plain(clean(text, CODE));
  return /[\p{L}\p{N}]/u.test(words) && !technical(words, CODE) ? words : null;
}

const sentences = (text, rules) => clean(text, rules).split(/(?<=[.!?…])\s+|\n+/).map((part) => part.trim()).filter(Boolean);

/** Короткий понятный текст целиком или null. */
function whole(text, rules) {
  const parts = sentences(text, rules), joined = parts.join(" ");
  return joined && parts.length <= 2 && joined.length <= LIMIT && !technical(joined, rules) ? joined : null;
}
export const gist = (text) => whole(text, TECHNICAL);
export const waitGist = (text) => whole(text, CODE);

/** Первая целая понятная фраза длинного текста или null. Обрезков не бывает. */
const phrase = (text, rules) => sentences(text, rules)
  .find((part) => part.length > 11 && part.length <= LIMIT && !technical(part, rules)) ?? null;
export const lead = (text) => phrase(text, TECHNICAL);
export const waitLead = (text) => phrase(text, CODE);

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

/** Книга имён исполнителей: правило одно и живёт на сервере (`office/agent_names.py`), здесь только поиск. */
import { api } from "./api.js";

const FRESH_MS = 60_000;
let book = {}, loadedAt = 0, reading = null, missed = false;
const shown = new Map();  // что экран уже получил: метка → имя или undefined

/** Имя или undefined. О каждой неизвестной метке книга перечитывается один раз. */
export function knownName(key) {
  if (!key) return undefined;
  const id = String(key).toLowerCase(), name = Object.hasOwn(book, id) ? book[id] : undefined;
  if (name === undefined && !shown.has(id)) missed = true;
  shown.set(id, name);
  return name;
}

/** Перечитать, если книга устарела или в ней кого-то не нашлось. Сбой оставляет прежние имена.
 * `true` — на экране остались прежние имена: его пора перерисовать. */
export function refreshNames() {
  if (!missed && Date.now() - loadedAt < FRESH_MS) return Promise.resolve(false);
  missed = false;
  reading ??= api.names().then((data) => {
    book = data ?? {};
    if (!loadedAt) missed = false;  // спрошенное до первой книги с ней уже сверено
    loadedAt = Date.now();
    const changed = [...shown.keys()].filter((id) => Object.hasOwn(book, id) && book[id] !== shown.get(id));
    for (const id of changed) shown.set(id, book[id]);
    return changed.length > 0;
  }, () => false).finally(() => { reading = null; });
  return reading;
}

/** Книга имён исполнителей: правило одно и живёт на сервере (`office/agent_names.py`), здесь только поиск. */
import { api } from "./api.js";

const FRESH_MS = 60_000;
let book = {}, loadedAt = 0, reading = null, missed = false;
const asked = new Set();

/** Имя или undefined. О каждой неизвестной метке книга перечитывается один раз. */
export function knownName(key) {
  if (!key) return undefined;
  const id = String(key).toLowerCase(), name = Object.hasOwn(book, id) ? book[id] : undefined;
  if (name === undefined && !asked.has(id)) {
    asked.add(id);
    missed = true;
  }
  return name;
}

/** Перечитать, если книга устарела или в ней кого-то не нашлось. Сбой оставляет прежние имена. */
export function refreshNames() {
  if (!missed && Date.now() - loadedAt < FRESH_MS) return Promise.resolve();
  missed = false;
  reading ??= api.names().then((data) => {
    book = data ?? {};
    loadedAt = Date.now();
  }, () => {}).finally(() => { reading = null; });
  return reading;
}

/** Карточка задачи после записи: перечитать и узнать исход. Здесь же последнее показанное событие карточки. */
import { invalidate } from "../store.js";
import { awaitOutcome } from "../view.js";

/** Прошла ли запись, неизвестно: карточка перечитывается, `done` узнаёт исход по ней. */
export function reread(block, done, reload, sent, settle) {
  awaitOutcome(block, done, undefined, sent, settle);
  invalidate();
  return reload(true);
}

// последнее событие показанной карточки: запись владельца ищем после него
export const newest = new Map();

/** Запись прошла: отправленное поле пустеет, карточка перечитывается через keepDrafts в view.js.
 * Недописанное в других полях, фокус и прокрутка остаются. */
export function sentAndReread(form, raw, reload) {
  const field = form.querySelector("input, textarea");
  if (field.value === raw) {
    field.value = "";
    if (field === document.activeElement) field.blur();
  }
  invalidate();
  return reload(true);
}

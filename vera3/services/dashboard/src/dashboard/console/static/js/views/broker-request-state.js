/** Когда открытую запись экрана «Запросы» Брокера больше не нужно перечитывать по таймеру. */

/** Итоговые статусы запроса и задания: успех, ошибка, отмена. */
export const FINAL_STATES = new Set(["ok", "done", "failed", "error", "cancelled"]);

/** Запрос завершён: итоговый статус у самого запроса и у его задания, если оно есть.
 * Неизвестный или пустой статус считается незавершённым — такую запись читаем дальше. */
export function requestSettled(data) {
  if (!FINAL_STATES.has(data?.summary?.state)) return false;
  return !data.job || FINAL_STATES.has(data.job.status);
}

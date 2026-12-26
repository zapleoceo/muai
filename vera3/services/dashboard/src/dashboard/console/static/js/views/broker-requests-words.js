// Экран «Запросы» Брокера: подписи, форматы значений и столбцы таблицы. Состояния здесь нет.
import { number, stamp } from "../kit.js";

export const periods = [["all", "Всё"], ["today", "Сегодня"], ["7d", "7 дней"], ["30d", "30 дней"]];
export const modes = {
  job: ["Фоновое задание", "Задание обрабатывается в очереди Брокера."],
  direct: ["Запрос без очереди", "Прямой вызов Брокера с ответом в том же запросе."],
  agent: ["Запуск агента", "Запуск агента обрабатывается в очереди Брокера."],
};
export const requestMode = kind => Object.hasOwn(modes, kind) ? modes[kind] : [kind ? "Другой режим" : "—"];
const statuses = { ok: "Успешно", done: "Готово", pending: "В очереди", running: "В работе",
  failed: "Ошибка", error: "Ошибка", cancelled: "Отменён" };
export const states = value => statuses[value] || value || "—";
export const shown = value => value ?? "—";
export const duration = value => value == null ? "—" : number(value) + " мс";
const dollars = new Intl.NumberFormat("ru", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
export const cost = value => value == null ? "—" : dollars.format(value);
const tokens = row => row.tokens_in == null && row.tokens_out == null ? null : (row.tokens_in ?? 0) + (row.tokens_out ?? 0);
export const columns = [
  ["time", "Время", row => stamp(row.created_at)],
  ["id", "ID запроса", row => row.request_id || row.ref],
  ["project", "Проект", row => row.project],
  ["type", "Режим запуска", row => requestMode(row.kind)[0]],
  ["status", "Статус", row => states(row.state)],
  ["provider", "Провайдер", row => row.provider],
  ["model", "Модель", row => row.model_served || row.model],
  ["latency", "Время ответа", row => duration(row.latency_ms)],
  ["tokens", "Токены", row => number(tokens(row))],
  ["cost", "Стоимость", row => cost(row.cost_usd)],
];

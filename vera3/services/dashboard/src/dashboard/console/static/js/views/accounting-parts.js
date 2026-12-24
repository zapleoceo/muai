/** Общие подписи и таблицы учёта времени и токенов: в карточке и на дашборде. */
import { h, number, table, usd } from "../kit.js";
import { spell } from "../format.js";

export const PARTS = {
  work: "Подтверждённая работа", ci: "Проверка CI", closed: "Была закрыта", paused: "Пауза",
  blocked: "Блокировка или вопрос", handoff: "Передача", waiting: "Ожидание", review: "Проверка ОТК",
  check: "Ждала CI и ОТК", release: "Выпуск после одобрения", held: "У исполнителя, работа не подтверждена",
  queue: "Очередь", intake: "Приём до карточки", unknown: "Неизвестно",
};
export const STAGES = {
  intake: "Распознавание и диспетчер", pm: "PM", work: "Разработка", rework: "Повтор", qa: "ОТК",
};
export const BILLING = { paid: "API", free: "Бесплатно", subscription: "Подписка", unknown: "Тариф неизвестен" };
export const TOKEN_HEADS = ["Запросы", "Вход", "из них кэш", "Выход", "Списано"];

export const time = (seconds) => seconds == null ? "нет данных" : spell(seconds);
export const signed = (seconds) => seconds == null ? "не сравнить"
  : seconds === 0 ? "точно по плану" : (seconds > 0 ? "больше на " : "меньше на ") + spell(Math.abs(seconds));
/** Неизвестное не равно нулю: прочерк, а у неполной суммы знак «не меньше». */
export const atLeast = (value, partial) => value == null ? "—" : (partial ? "≥ " : "") + number(value);
/** Сумма, часть которой могла попасть и в соседнюю карточку, — не нижняя граница, а приближение. */
export const amount = (value, uncertain, partial) => uncertain && value != null ? "≈ " + number(value) : atLeast(value, partial);
export const total = (tokens) => amount(tokens.total, tokens.uncertain, tokens.partial || tokens.input_min || tokens.counted < tokens.calls);
export const REPORTED = "Время сессии в приложении — её собственный отчёт от отмеченного начала до конца, а не точное время вычислений.";

export function tokenCells(row) {
  const partial = row.counted < row.calls;
  const failed = row.failed ? `, сбоев ${number(row.failed)}` : "";
  return [number(row.calls) + failed, amount(row.input, row.uncertain, partial || row.input_min),
    amount(row.cache, row.uncertain, false), amount(row.output, row.uncertain, partial), usd(row.usd)];
}

export const billing = (row) => BILLING[row.billing] ?? row.billing;
export const model = (row) => row.model ?? "Модель не записана";
export const account = (row) => row.account ?? "не записан";

export function partsTable(name, parts, share) {
  return table(name, ["Часть срока", "Время", "Доля"], parts.map((part) => [
    PARTS[part.id] ?? part.id, spell(part.seconds), (share(part) * 100).toLocaleString("ru-RU", {maximumFractionDigits: 1}) + " %"]),
  "Нет записанных отметок");
}

export const facts = (pairs) => h("dl", {class: "facts"}, ...pairs.filter(([, value]) => value != null && value !== false)
  .flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)]));

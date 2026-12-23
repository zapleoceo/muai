/** Оценка собственной работы агента на карточке: остаток, готовность, ожидание и история. */
import { h } from "../dom.js";
import { duration, hoursLabel, spell, when } from "../format.js";
import { agentName } from "../ui.js";

const WAIT = {
  waiting: "тесты, выкладка и другие события", blocked: "ответ или помощь",
  review: "проверка", paused: "пауза",
};

const left = (estimate) => estimate.remaining_seconds > 0
  ? "≈ " + spell(estimate.remaining_seconds) : "по оценке время вышло, нужна новая";

export function estimateFacts(card) {
  const estimate = card.estimate;
  if (!estimate) return [];
  const spent = card.work_seconds == null ? "ещё не измерено" : spell(card.work_seconds);
  return [
    ["Оценка работы агента", !estimate.closed && (card.estimate_hours == null ? "без оценки" : hoursLabel(card.estimate_hours))],
    ["Первая оценка", estimate.history.length > 0 && !estimate.closed && hoursLabel(estimate.first_hours)],
    ["Осталось", estimate.remaining_seconds != null && left(estimate)],
    ["Готовность ожидаем", estimate.ready_at && when(estimate.ready_at)],
    ["Ожидание, не работа", estimate.waits.length > 0 &&
      estimate.waits.map((w) => `${WAIT[w.kind] ?? w.kind} — ${duration(w.seconds)}`).join("; ")],
    ["Оценка и владение", estimate.closed && `первая оценка ${estimate.first_hours == null ? "не дана" : hoursLabel(estimate.first_hours)}, владение без пауз ${spent}`],
  ];
}

export function estimateHistory(card) {
  const history = card.estimate?.history ?? [];
  if (!history.length) return null;
  return h("details", {"data-key": "estimate-history", "data-local": JSON.stringify(history)},
    h("summary", {}, "Как менялась оценка"),
    h("ul", {class: "bare"}, ...history.map((point) => h("li", {},
      h("span", {class: "muted"}, `${when(point.at)} · ${point.agent ? agentName(point.agent) : "система"}: `),
      (point.previous == null ? "" : hoursLabel(point.previous) + " → ") + hoursLabel(point.hours),
      point.reason ? h("div", {class: "story-text"}, point.reason) : null))));
}

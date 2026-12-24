/** Оценка собственной работы агента на карточке: остаток, готовность, ожидание и история. */
import { h } from "../dom.js";
import { duration, hoursLabel, spell, when } from "../format.js";
import { agentName } from "../ui.js";

const WAIT = {
  waiting: "тесты, выкладка и другие события", blocked: "ответ или помощь",
  review: "проверка", paused: "пауза",
};

const unmarked = (seconds) => seconds ? `, не отмечено ${spell(seconds)}` : "";

/** Остаток считается только от отмеченной работы. Неотмеченное время неизвестно, а не равно нулю. */
function left(estimate) {
  if (estimate.remaining_seconds == null) return "не сравнить: законченной работы не отмечено" + unmarked(estimate.unmarked_seconds);
  if (!estimate.remaining_seconds) return "по оценке время вышло, нужна новая";
  return (estimate.unmarked_seconds ? "не больше " : "≈ ") + spell(estimate.remaining_seconds) + unmarked(estimate.unmarked_seconds);
}

/** Время у исполнителя это не работа: рядом видно, сколько из него отмечено и сколько нет. */
export function workFacts(card) {
  const held = card.holding;
  const least = (seconds) => seconds == null ? "неизвестно сколько" : (held.at_least ? "не меньше " : "") + spell(seconds);
  return [
    ["Подтверждённая работа", (held || card.work_seconds != null) && work(card)],
    ["Пауза во время прогона", card.work_paused > 0 && `${spell(card.work_paused)}, это время входит в работу`],
    ["Была у исполнителя", held && least(held.seconds)],
    ["Из них ожидание", held?.waited > 0 && spell(held.waited)],
    ["Из них не отмечено", held && held.unmarked !== 0 && least(held.unmarked)],
  ];
}

const work = (card) => card.work_seconds == null ? "не отмечена"
  : (card.work_partial ? "не меньше " : "") + spell(card.work_seconds);

export function estimateFacts(card) {
  const estimate = card.estimate;
  if (!estimate) return [];
  const compared = card.work_seconds != null && !card.work_partial;
  return [
    ["Оценка работы агента", !estimate.closed && (card.estimate_hours == null ? "без оценки" : hoursLabel(card.estimate_hours))],
    ["Первая оценка", estimate.history.length > 0 && !estimate.closed && hoursLabel(estimate.first_hours)],
    ["Осталось", !estimate.closed && card.estimate_hours != null && left(estimate)],
    ["Готовность ожидаем", estimate.ready_at && when(estimate.ready_at)],
    ["Ожидание, не работа", estimate.waits.length > 0 &&
      estimate.waits.map((w) => `${WAIT[w.kind] ?? w.kind} — ${duration(w.seconds)}`).join("; ")],
    ["Оценка и работа", estimate.closed && `первая оценка ${estimate.first_hours == null ? "не дана" : hoursLabel(estimate.first_hours)}, работа ${work(card)}${compared ? "" : ", не сравнить"}`],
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

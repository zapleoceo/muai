/** Оценка собственной работы агента на карточке: время, остаток, готовность, ожидание и история. */
import { h } from "../dom.js";
import { duration, hoursLabel, spell, when } from "../format.js";
import { agentName } from "../ui.js";
import { amount } from "./accounting-parts.js";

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

/** Время с карточкой: работа и ожидание. О чём записей нет, то ни работа, ни простой, а «нет данных». */
function share(card) {
  const held = card.holding, unknown = held && held.unmarked !== 0;
  return [
    ["work", "работа", card.work_seconds != null && spell(card.work_seconds), held ? held.marked : card.work_seconds],
    ["wait", "ожидание", held?.waited > 0 && spell(held.waited), held?.waited],
    ["rest", "нет данных", unknown && (held.unmarked == null ? "часть времени" : (held.at_least ? "от " : "") + spell(held.unmarked)), held?.unmarked],
  ].filter(([, , text]) => text);
}

/** Одно число: сколько осталось, а если сравнить не с чем, сама оценка. Остальное даёт `estimateFacts` в служебном. */
function plan(card) {
  const {estimate, estimate_hours: hours} = card;
  if (!estimate || (estimate.closed ? estimate.first_hours : hours) == null) return null;
  if (estimate.closed) return ["Оценка", hoursLabel(estimate.first_hours)];
  if (estimate.remaining_seconds) return ["Осталось", (estimate.unmarked_seconds ? "не больше " : "примерно ") + spell(estimate.remaining_seconds)];
  return ["Оценка", hoursLabel(hours) + (estimate.remaining_seconds === 0 ? ", время вышло" : "")];
}

export function timeBlock(card) {
  const known = card.holding || card.work_seconds != null, parts = share(card), bar = parts.filter(([, , , seconds]) => seconds > 0);
  const totals = [
    known && ["Потрачено времени", card.work_seconds == null ? "нет данных" : work(card)],
    plan(card),
    card.tokens != null && ["Токены", amount(card.tokens, card.tokens_uncertain, card.tokens_partial)],
  ].filter(Boolean);
  if (!totals.length) return null;
  return h("div", {class: "task-time", "data-key": "time"},
    h("dl", {class: "task-totals"}, ...totals.map(([name, value]) => h("div", {"data-key": name}, h("dt", {}, name), h("dd", {}, value)))),
    bar.length ? h("div", {role: "img", "aria-label": "Время с карточкой: " + parts.map(([, name, text]) => `${name} ${text}`).join(", ")},
      // data-local: полоса меняется целиком, правку атрибута style запрещает CSP
      h("div", {class: "task-bar", "data-local": JSON.stringify(bar)},
        ...bar.map(([id, , , seconds]) => h("i", {"data-part": id, style: `flex-grow:${seconds}`}))),
      h("div", {class: "task-legend"}, ...parts.map(([id, name, text]) =>
        h("span", {"data-key": id}, h("i", {"data-part": id}), name + " ", h("b", {}, text))))) : null);
}

export const pauseFact = (card) =>
  ["Пауза во время прогона", card.work_paused > 0 && `${spell(card.work_paused)}, это время входит в работу`];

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
    ["Чего ждал исполнитель", estimate.waits.length > 0 &&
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

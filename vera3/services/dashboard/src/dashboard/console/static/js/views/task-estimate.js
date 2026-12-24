/** Оценка собственной работы агента на карточке: полоса времени, остаток, готовность, ожидание и история. */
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

const least = (held, seconds, sign) => seconds == null ? "неизвестно сколько" : (held.at_least ? sign : "") + spell(seconds);

/** Время у исполнителя это не работа: полоса делит его на работу, ожидание и неотмеченное.
 * На экране «≥», для чтения с экрана та же мысль словами. */
function share(card, sign) {
  const held = card.holding;
  return [
    ["work", "Работа", work(card, sign), held ? held.marked : card.work_seconds],
    ["wait", "Ожидание", held?.waited > 0 && spell(held.waited), held?.waited],
    ["rest", "Не отмечено", held && held.unmarked !== 0 && least(held, held.unmarked, sign), held?.unmarked],
  ].filter(([, , text]) => text);
}

/** Короткая строка об оценке. Подробности и оговорки дают `estimateFacts`. */
function plan(card) {
  const {estimate, estimate_hours: hours} = card;
  if (!estimate) return null;
  if (estimate.closed) return estimate.first_hours == null ? null : "Оценка " + hoursLabel(estimate.first_hours);
  if (hours == null) return null;
  if (estimate.remaining_seconds === 0) return `Оценка ${hoursLabel(hours)} вышла, нужна новая`;
  const rest = estimate.remaining_seconds && `Осталось ${estimate.unmarked_seconds ? "≤" : "≈"} ${spell(estimate.remaining_seconds)} · `;
  return `${rest || ""}${rest ? "оценка" : "Оценка"} ${hoursLabel(hours)}`;
}

export function timeBlock(card) {
  const held = card.holding, known = held || card.work_seconds != null;
  const note = [plan(card), card.tokens != null && "Токены " + amount(card.tokens, card.tokens_uncertain, card.tokens_partial)].filter(Boolean);
  if (!known && !note.length) return null;
  const parts = share(card, "≥ ");
  const words = share(card, "не меньше ").map(([, name, text]) => `${name}: ${text}`).join(", ");
  return h("div", {class: "task-time", "data-key": "time"},
    known ? h("div", {role: "img", "aria-label": (held ? `Была у исполнителя ${least(held, held.seconds, "не меньше ")}. ` : "") + words},
      h("div", {class: "task-label"}, "Время", held ? h("span", {}, "у исполнителя " + least(held, held.seconds, "≥ ")) : null),
      // data-local: полоса меняется целиком, правку атрибута style запрещает CSP
      h("div", {class: "task-bar", "data-local": JSON.stringify(parts.map(([, , , seconds]) => seconds))},
        ...parts.filter(([, , , seconds]) => seconds > 0).map(([id, , , seconds]) => h("i", {"data-part": id, style: `flex-grow:${seconds}`}))),
      h("div", {class: "task-legend"}, ...parts.map(([id, name, text]) =>
        h("span", {"data-key": id}, h("i", {"data-part": id}), name + " ", h("b", {}, text))))) : null,
    ...note.map((text) => h("small", {}, text)));
}

export const pauseFact = (card) =>
  ["Пауза во время прогона", card.work_paused > 0 && `${spell(card.work_paused)}, это время входит в работу`];

const work = (card, sign = "не меньше ") => card.work_seconds == null ? "не отмечена"
  : (card.work_partial ? sign : "") + spell(card.work_seconds);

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

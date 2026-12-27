/** Что с карточкой сейчас и какие этапы записаны в её журнале. Чистые функции, без DOM. */
import { batchStatus, batchText } from "../batch-stage.js";
import { duration, parseUtc, when } from "../format.js";
import { actorName, plain, since, statusOf } from "../ui.js";
import { gist, lead } from "./task-words.js";
import { statedWait, waitFacts } from "./wait-facts.js";

const FINAL = ["done", "cancelled"];
const EXPLAINED = ["answered", "handoff_pending", "needs_owner", "recovery_hold"];
const DISPATCHERS = new Set(["Server_Dispatcher", "Acer_Dispatcher"]);
const UNCLEAR = "Причина записана технически, полный текст внутри";

export const finished = (item) => FINAL.includes(item.state);
const capital = (text) => text[0].toUpperCase() + text.slice(1);
/** «Ждёт» уже сказано словом состояния. */
const bare = (reason) => reason && reason.replace(/^жд[её][тм]\s+/i, "");

export function moment(value) {
  const at = parseUtc(value);
  return at.toDateString() === new Date().toDateString()
    ? at.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"}) : when(value).replace(",", "");
}

function deadline(value) {
  if (!value) return null;
  const left = (parseUtc(value) - Date.now()) / 1000;
  return left > 0 ? `до ${moment(value)}, ещё ${duration(left)}` : `срок был ${moment(value)}`;
}

const last = (card, ...kinds) => card.events.findLast((event) => kinds.includes(event.kind));
const lasts = (at) => at ? "уже " + duration(since(at)) : null;

/** Причина простыми словами: строка «Ждёт:» или готовый короткий текст, иначе другое поле карточки, иначе целая фраза.
 * Полный текст рядом. Строку «Ждёт:» берёт и доска (wait-facts.js), так причина везде одна. */
function why(card, item, ...texts) {
  const full = texts.find(Boolean);
  if (!full) return {text: null};
  const next = gist(item.next_step);
  const given = [...texts, card.waiting_reason].filter(Boolean);
  const ready = given.map(statedWait).find(Boolean) || given.map(gist).find(Boolean);
  const text = ready || (next ? "Дальше: " + next : lead(full) || UNCLEAR);
  return {text: bare(text), full};
}

/** Кто и когда записал причину. Чужой записи автора не приписываем. */
function author(event) {
  return event?.agent ? `Записал ${actorName(event)}, ${moment(event.at)}` : null;
}

function blockedBy(card) {
  const event = last(card, "blocked", "released", "unblocked", "resumed");
  return event?.kind === "blocked" || (event?.kind === "released" && event.data?.status === "blocked") ? event : null;
}

function check(item) {
  const at = item.next_checkpoint_at;
  if (!at || finished(item) || item.waiting_until || item.state === "in_progress") return null;
  return (parseUtc(at) > Date.now() ? "следующая проверка " : "срок проверки был ") + moment(at);
}

function ownerAnswer(card, item) {
  if (card.questions.some((q) => q.status === "open")) return {text: "ответ Дмитрия"};  // сам вопрос стоит сразу ниже
  const {text, full} = why(card, item, card.waiting_reason);
  return {text: /дмитри|владел/i.test(text) ? text : "ответ Дмитрия" + (text ? ": " + text : ""), full};
}

function current(card, item, status) {
  if (batchStatus(item)) return {text: batchText(item)};
  if (item.state === "in_progress") {
    return {text: item.progress_text ? `последний отчёт ${duration(item.progress_age_s)} назад` : "отчётов ещё нет"};
  }
  if (item.attention_reason) return why(card, item, item.attention_reason, item.state === "blocked" && blockedBy(card)?.text);
  if (item.state === "unassigned" && DISPATCHERS.has(card.responsible)) return {text: "требуется назначение PM"};
  return {text: EXPLAINED.includes(item.state) && item.state_label !== status.word ? item.state_label : null};
}

/** Главная строка карточки: чего ждём или что происходит. Порядок условий тот же, что у `statusOf`.
 * `full` это полный текст причины, `by` кто и когда её записал. */
export function headline(card, item) {
  const status = statusOf(item);
  const {tone} = status;
  if (item.owner_signal === "question" || item.asks_owner) {
    return {tone, word: "Ждёт", ...ownerAnswer(card, item), side: deadline(card.waiting_until)};
  }
  if (item.owner_signal === "deferred") {
    const word = item.state === "paused" && !item.snoozed_until ? "На паузе" : "Отложено", event = last(card, "paused");
    return {tone, word, ...why(card, item, item.attention_reason, event?.text), by: author(event), side: deadline(item.snoozed_until)};
  }
  if (item.question_with) {
    const text = item.question_with === "Jira" ? "решение в Jira" : "ответ " + item.question_with;
    return {tone, word: "Ждёт", text, side: lasts(item.state_since)};
  }
  if (item.waits_for?.kind === "external") {
    const facts = waitFacts(item);
    return {tone, word: "Ждёт", text: facts.waits, full: facts.full, by: author(last(card, "waiting")), side: facts.next};
  }
  if (item.waiting_until) {
    const late = item.wait_elapsed ?? item.state === "stale_progress", event = last(card, "waiting");
    return {tone: late ? "serious" : tone, word: late ? "Срок ожидания вышел" : "Ждёт",
      ...why(card, item, card.waiting_reason, item.attention_reason, !card.waiting_reason && item.wait_obstacle), by: author(event), side: deadline(item.waiting_until)};
  }
  if (finished(item)) {
    const event = item.state === "cancelled" ? last(card, "cancelled") : null;
    return {tone, word: capital(status.word), ...why(card, {}, event?.text), side: item.state_since && moment(item.state_since)};
  }
  const block = item.state === "blocked" ? blockedBy(card) : null;
  const side = block ? lasts(block.at) : status.since ? lasts(status.at ?? item.state_since)
    : item.state === "in_progress" && card.estimate?.ready_at ? "готовность " + moment(card.estimate.ready_at) : null;
  return {tone, word: capital(status.word), ...current(card, item, status), side,
    by: [author(block), check(item)].filter(Boolean).join(" · ")};
}

const STAGES = [["created", "Поставлена"], ["work", "В работе"], ["check", "Проверка"], ["release", "Выпуск"], ["done", "Готово"]];
const MOVES = {
  claimed: "work", handoff_accept: "work", qa_rejected: "work",
  qa_submitted: "check", qa_running: "check", qa_fallback: "check", qa_passed: "release", qa_deployed: "release",
};

/** Этап пройден только по записи: `unknown` значит, что карточка ушла дальше, а записи об этапе нет.
 * Выдача вместе с другими ещё не работа, а одобрение проверки ещё не выпуск. */
export function path(card, item) {
  const seen = new Set(["created"]);
  let now = "created";
  for (const {kind, data} of card.events) {
    const stage = MOVES[kind];
    if (!stage || (kind === "claimed" && data?.batch)) continue;
    now = stage;
    if (kind !== "qa_passed") seen.add(stage);
  }
  if (card.performers?.length) {
    seen.add("work");
    if (now === "created") now = "work";
  }
  if (batchStatus(item) || (now === "work" && !item.holder && item.state === "unassigned")) now = "created";
  if (finished(item)) now = "done";
  const at = STAGES.findIndex(([id]) => id === now);
  return STAGES.map(([id, name], i) => ({
    id, name: id === "done" && item.state === "cancelled" ? "Отменена" : name,
    mark: i === at ? "now" : i > at ? "next" : seen.has(id) ? "past" : "unknown",
  }));
}

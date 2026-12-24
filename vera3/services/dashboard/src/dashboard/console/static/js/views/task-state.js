/** Что с карточкой сейчас и какие этапы записаны в её журнале. Чистые функции, без DOM. */
import { batchStatus, batchText } from "../batch-stage.js";
import { duration, parseUtc, when } from "../format.js";
import { plain, since, statusOf } from "../ui.js";

const FINAL = ["done", "cancelled"];
const EXPLAINED = ["answered", "handoff_pending", "needs_owner", "recovery_hold"];
export const DISPATCHER = "Server_Dispatcher";
export const PICKING = "диспетчер подбирает исполнителя";

export const finished = (item) => FINAL.includes(item.state);
const capital = (text) => text[0].toUpperCase() + text.slice(1);
/** «Ждёт» уже сказано словом состояния. */
const bare = (reason) => plain(reason).replace(/^жд[её][тм]\s+/i, "");

function moment(value) {
  const at = parseUtc(value);
  return at.toDateString() === new Date().toDateString()
    ? at.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"}) : when(value).replace(",", "");
}

function deadline(value) {
  if (!value) return null;
  const left = (parseUtc(value) - Date.now()) / 1000;
  return left > 0 ? `до ${moment(value)}, ещё ${duration(left)}` : `срок был ${moment(value)}`;
}

const said = (card, kind) => card.events.findLast((event) => event.kind === kind)?.text;
const lasts = (at) => at ? "уже " + duration(since(at)) : null;

function ownerAnswer(card) {
  if (card.questions.some((q) => q.status === "open")) return "ответ Дмитрия";  // сам вопрос стоит сразу ниже
  const reason = bare(card.waiting_reason);
  if (/дмитри|владел/i.test(reason)) return reason;
  return "ответ Дмитрия" + (reason ? ": " + reason : "");
}

function current(card, item, status) {
  if (batchStatus(item)) return batchText(item);
  if (item.state === "in_progress") {
    return item.progress_text ? `последний отчёт ${duration(item.progress_age_s)} назад` : "отчётов ещё нет";
  }
  if (item.attention_reason) return plain(item.attention_reason);
  if (item.state === "unassigned" && card.responsible === DISPATCHER) return PICKING;
  return EXPLAINED.includes(item.state) && item.state_label !== status.word ? item.state_label : null;
}

/** Главная строка карточки: чего ждём или что происходит. Порядок условий тот же, что у `statusOf`. */
export function headline(card, item) {
  const status = statusOf(item);
  const {tone} = status;
  if (item.owner_signal === "question" || item.asks_owner) {
    return {tone, word: "Ждёт", text: ownerAnswer(card), side: deadline(card.waiting_until)};
  }
  if (item.owner_signal === "deferred") {
    const word = item.state === "paused" && !item.snoozed_until ? "На паузе" : "Отложено";
    return {tone, word, text: plain(item.attention_reason || said(card, "paused")), side: deadline(item.snoozed_until)};
  }
  if (item.question_with) {
    const text = item.question_with === "Jira" ? "решение в Jira" : "ответ " + item.question_with;
    return {tone, word: "Ждёт", text, side: lasts(item.state_since)};
  }
  if (item.waiting_until) {
    const late = item.wait_elapsed ?? item.state === "stale_progress";
    return {tone: late ? "serious" : tone, word: late ? "Срок ожидания вышел" : "Ждёт",
      text: bare(card.waiting_reason || item.attention_reason), side: deadline(item.waiting_until)};
  }
  if (finished(item)) {
    const reason = item.state === "cancelled" && said(card, "cancelled");
    return {tone, word: capital(status.word), text: plain(reason), side: item.state_since && moment(item.state_since)};
  }
  const side = status.since ? lasts(status.at ?? item.state_since)
    : item.state === "in_progress" ? card.estimate?.ready_at && "готовность " + moment(card.estimate.ready_at)
      : item.next_checkpoint_at && "контроль " + moment(item.next_checkpoint_at);
  return {tone, word: capital(status.word), text: current(card, item, status), side};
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

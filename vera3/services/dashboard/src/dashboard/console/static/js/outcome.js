/** Прошла ли запись владельца, на которую не пришёл ответ. Ищем в свежей карточке именно её:
 * вопрос закрыл другой или сменились кнопки — это не наша запись, текст терять нельзя.
 * true — прошла, false — уже не пройдёт, undefined — пока не видна. */
const OWNER = "owner";
// Дольше сервер запись не держит. Ответ он принимает и после чужого ответа, пока исполнитель его не подтвердил.
const LATE_MS = 120000;
// Чем действие записано в истории.
const TRACE = {
  continue: ["unblocked", "resumed", "wait_resolved"], snooze: ["watchdog_action"], pause: ["paused"],
  resume: ["resumed"], wait_resolve: ["wait_resolved"], cancel: ["cancelled"],
};

const seen = (card, own) => card.events.some(own) || undefined;

export function answered(card, qid, text, lostAt) {
  const question = card.questions.find((q) => q.qid === qid);
  if (question?.answers.some((a) => a.by === OWNER && a.text === text)) return true;
  if (question?.status === "open" || (question?.status === "answered" && Date.now() - lostAt < LATE_MS)) return undefined;
  return false;
}

export const questionClosed = (card, qid, reason) => seen(card, (e) =>
  e.kind === "question_closed" && e.agent === OWNER && e.data?.qid === qid && e.text === reason);

/** `after` — последнее событие до нажатия. Пустую причину сервер пишет своими словами, черновика в ней нет. */
export const acted = (card, { action, after, reason, requestId }) => seen(card, (e) =>
  e.id > after && e.agent === OWNER && TRACE[action].includes(e.kind)
  && (action === "snooze" ? e.data?.request_id === requestId : !reason || e.text === reason));

export const noted = (card, noteId) => seen(card, (e) => e.data?.owner_note_id === noteId);

export const handedOff = (card, to, after) => seen(card, (e) =>
  e.id > after && e.kind === "handoff_offer" && e.data?.action === "offer" && e.data.initiated_by === OWNER && e.data.to === to);

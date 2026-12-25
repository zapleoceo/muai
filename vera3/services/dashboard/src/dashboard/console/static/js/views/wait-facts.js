/** Почему ждёт карточка доски: чего ждём, кто или что снимет ожидание, когда смотреть снова.
 * Чистые функции без DOM (docs/office-wait-reason.md). Опора — поля сервера: `waits_for`, `wait_basis`,
 * причина `attention_reason`, сроки. Переходов состояний здесь нет, дат, людей и зависимостей не дописываем. */
import { when } from "../format.js";
import { agentName, plain } from "../ui.js";
import { gist } from "./task-words.js";

const LIMIT = 160;
/** Строки, которыми исполнитель сам называет главное в длинной причине. */
const MARKS = {
  waits: /^\s*(?:жд[её][тм]|ожидает)\s*:\s*(.+)$/im,
  unblocks: /^\s*(?:кто(?:\s*\/\s*что)?\s+)?(?:разблокирует|снимет ожидание)\s*:\s*(.+)$/im,
  next: /^\s*(?:следующая\s+)?проверка\s*:\s*(.+)$/im,
};
const MISSING = "Причина не указана";
const REVIEW = "Нужен разбор: исполнитель не записал, чего ждёт карточка";
const QUOTA = "Записан только лимит исполнителя. Он не причина ожидания задачи, нужен разбор";
const NOT_SHORT = "Коротко не записано, полная причина ниже";
const PLACEHOLDER = "Причина ожидания не указана";  // подставляет сервер, когда причины нет
const LEADING_MARKS = /^(?:\s*(?:depends_on|question)=[^\s,;]+[\s,;]*)+/;  // как `_MARK` в wait_link.py

const clip = (text) => {
  const clean = plain(text).replace(/\s+/g, " ").trim();
  return clean.length > LIMIT ? clean.slice(0, LIMIT - 1) + "…" : clean;
};
const marked = (text, kind) => {
  const found = (text || "").match(MARKS[kind])?.[1];
  return found && clip(found) || null;
};

/** Строка «Ждёт: …», которой исполнитель сам назвал главное, или null. */
export const statedWait = (text) => marked(text, "waits");

/** Короткая причина: строка «Ждёт: …», иначе весь текст, если он короткий, иначе его первая строка. */
export function shortReason(text) {
  if (!text) return null;
  const line = statedWait(text);
  if (line) return line;
  const whole = gist(text);
  if (whole) return clip(whole);
  const first = text.split("\n").map((part) => part.trim()).find(Boolean);
  return first && first !== text.trim() && gist(first) ? clip(first) : null;
}

/** Есть ли у карточки ожидание, о котором говорит сервер. Ответ получен — ход за исполнителем, ожидания нет. */
export function waiting(item) {
  return Boolean(item.owner_signal || item.asks_owner || item.question_with || item.waits_for || item.waiting_until);
}

function deadline(item) {
  if (!item.waiting_until) return null;
  return (item.wait_elapsed ? "Срок вышел " : "Срок ") + when(item.waiting_until);
}

function checkpoint(item) {
  const at = item.next_checkpoint_at;
  return at && at !== item.waiting_until ? "Следующая проверка " + when(at) : null;
}

/** Событие по виду из `waits_for`: [чего ждём, кто или что снимет]. Имя только то, что отдал сервер. */
function event(wait, stated) {
  if (wait?.kind === "agent") {
    const who = wait.agent ? agentName(wait.agent) : "другого исполнителя";
    return ["ответа " + who, "Ответ " + who];
  }
  if (wait?.kind === "task") {
    const card = wait.task_id ? "карточки " + wait.task_id : "связанной карточки";
    return ["закрытия " + card, "Закрытие " + card];
  }
  if (wait?.kind === "owner") return ["решения Дмитрия", "Решение Дмитрия"];
  return [MISSING, stated || "Событие не привязано: снимет срок или шаг исполнителя"];
}

/**
 * @returns {null | {kind:string, waits:string, unblocks:string, next:string|null, full:string|null,
 *   review:string|null}}
 * kind: owner (ответ владельца), pause (пауза или отложено владельцем), agent, task, decision, time, missing.
 */
export function waitFacts(item) {
  if (!waiting(item)) return null;
  const given = item.attention_reason && item.attention_reason !== PLACEHOLDER ? item.attention_reason : null;
  // Метки события (`depends_on=`, `question=`) служебные: их смысл уже назван в «Разблокирует».
  const reason = given?.replace(LEADING_MARKS, "").trim() || null;
  const short = shortReason(reason);
  const full = given && clip(given) !== short ? given : null;  // короткая причина целиком — раскрывать нечего
  const next = [marked(reason, "next"), checkpoint(item), deadline(item)].filter(Boolean).join(" · ") || null;
  const facts = (kind, waits, unblocks, extra = {}) => ({kind, waits, unblocks, next, full, review: null, ...extra});
  const own = (what) => what + (short ? ": " + short : "");

  if (item.owner_signal === "question" || item.asks_owner) {
    return facts("owner", own("ответа Дмитрия"), "Ответ Дмитрия на вопрос в карточке");
  }
  if (item.owner_signal === "deferred") {
    const until = item.snoozed_until;
    return facts("pause", own(until ? "срока, до которого карточку отложили" : "снятия паузы"),
      until ? "Срок " + when(until) + " или решение Дмитрия" : "Дмитрий снимает паузу в карточке",
      {next: until ? "До " + when(until) : next});
  }
  if (item.question_with) {
    const jira = item.question_with === "Jira";
    return facts("agent", short || (jira ? "решения в Jira" : "ответа " + item.question_with),
      jira ? "Решение в Jira" : "Ответ " + item.question_with);
  }
  if (item.wait_basis) {
    return facts("missing", MISSING, "Неизвестно", {review: item.wait_basis === "quota" ? QUOTA : REVIEW});
  }
  const wait = item.waits_for;
  const kind = wait?.kind === "owner" ? "decision" : wait?.kind ?? "time";
  const [what, unblocks] = event(wait, kind === "time" ? marked(reason, "unblocks") : null);
  // Длинная причина без строки «Ждёт:» не режется на полуслове: суть смотрят в полном тексте.
  const waits = short || (reason ? NOT_SHORT : what);
  return facts(waits === MISSING ? "missing" : kind, waits, unblocks, waits === MISSING ? {review: REVIEW} : {});
}

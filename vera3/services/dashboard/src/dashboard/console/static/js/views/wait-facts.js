/** Почему ждёт карточка доски: чего ждём, кто или что снимет ожидание, когда смотреть снова.
 * Чистые функции без DOM (docs/office-wait-reason.md). Опора — поля сервера: `waits_for`, `wait_basis`,
 * причина `attention_reason`, сроки. Переходов состояний здесь нет, дат, людей и зависимостей не дописываем. */
import { when } from "../format.js";
import { agentName, plain } from "../ui.js";
import { human, waitGist, waitLead } from "./task-words.js";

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
const IN_CODE = "Записано служебным текстом, он ниже в раскрытии";
const MARK_ONLY = "Записана только служебная метка, а события по ней не видно. Нужен разбор";
const SOME_OBSTACLE = "Есть другая помеха, она описана ниже в раскрытии";
const LEADING_MARKS = /^(?:\s*(?:depends_on|question)=[^\s,;]+[\s,;]*)+/;  // как `_MARK` в wait_link.py
const DEPENDENCY_STATUS = new Map([["open", "Открыта"], ["in_progress", "В работе"], ["blocked", "Заблокирована"]]);

const clip = (text) => {
  const clean = plain(text).replace(/\s+/g, " ").trim();
  return clean.length > LIMIT ? clean.slice(0, LIMIT - 1) + "…" : clean;
};
/** Метка простыми словами. Пути, JSON и `ключ=значение` на лицевую сторону не выходят, они остаются в раскрытии. */
const say = (text) => {
  const words = human(text);
  return words && clip(words);
};
const marked = (text, kind) => {
  const found = (text || "").match(MARKS[kind])?.[1];
  return say(found);
};

/** Строка «Ждёт: …», которой исполнитель сам назвал главное, или null. */
export const statedWait = (text) => marked(text, "waits");

/** Метки рядом со строкой «Ждёт: …»: она и соседние строки-метки подряд. Без «Ждёт:» меток нет,
 * иначе «Проверка:» из обычного отчёта попала бы в блок. */
export function statedMarks(text) {
  const lines = (text || "").split("\n");
  const take = (line, kind) => new RegExp(MARKS[kind].source, "i").exec(line)?.[1];
  const mark = (line) => Object.keys(MARKS).some((kind) => take(line, kind));
  const at = lines.findIndex((line) => take(line, "waits"));
  if (at < 0) return {};
  let from = at, to = at;
  while (from > 0 && mark(lines[from - 1])) from -= 1;
  while (to < lines.length - 1 && mark(lines[to + 1])) to += 1;
  const found = {};
  for (const line of lines.slice(from, to + 1)) {
    for (const kind of Object.keys(MARKS)) found[kind] ??= say(take(line, kind)) ?? undefined;
  }
  return found;
}

/** The actual waiting clause can follow completed milestones or precede a checkpoint.
 * Undefined = not written; null = written but not safe/short enough to show intact. */
function naturalWait(text) {
  const clauses = (text || "").split(/(?<=[.!?…])\s+|;\s*|\n+/)
    .map(part => part.trim().replace(/^(?:[-*•]\s+|\*\*)/, ""))
    .filter(part => /^(?:жд[её](?:м|т)|ожида(?:ем|ет|ется))(?=\s)/iu.test(part));
  return clauses.length ? clauses.map(waitGist).find(Boolean) ?? null : undefined;
}

/** Короткая причина: метка, весь короткий текст, первая строка или целая фраза. */
export function shortReason(text, allowLead = false) {
  if (!text) return null;
  // Строка «Ждёт:» со служебным текстом не подменяется соседней фразой отчёта.
  if (MARKS.waits.test(text)) return statedWait(text);
  if (allowLead) {
    const condition = naturalWait(text);
    if (condition !== undefined) return condition && plain(condition);
  }
  const whole = waitGist(text);
  if (whole) return plain(whole);
  const first = text.split("\n").map((part) => part.trim()).find(Boolean);
  const line = first && first !== text.trim() && waitGist(first);
  // Only when the server has no stronger event: show a complete phrase, not an arbitrary slice.
  return plain(line || (allowLead ? waitLead(text) : null)) || null;
}

/** Помеха после срока: короткий текст или первая понятная фраза. `full` есть, если показано не всё. */
function obstacle(text) {
  if (!text) return {now: null, full: null};
  const now = clip(waitGist(text) ?? waitLead(text) ?? SOME_OBSTACLE);
  return {now, full: clip(text) === now ? null : text};
}

/** Есть ли у карточки ожидание, о котором говорит сервер. Ответ получен — ход за исполнителем, ожидания нет. */
export function waiting(item) {
  return Boolean(item.board_stage === "waiting" || item.state === "paused" || item.owner_signal || item.asks_owner || item.question_with || item.waits_for || item.waiting_until);
}

function deadline(item) {
  if (!item.waiting_until) return null;
  if (item.waits_for?.kind === "external") return (item.wait_elapsed ? "Контроль был " : "Контроль ") + when(item.waiting_until);
  return (item.wait_elapsed ? "Срок вышел " : "Срок ") + when(item.waiting_until);
}

function checkpoint(item) {
  const at = item.next_checkpoint_at;
  return at && at !== item.waiting_until ? "Следующая проверка " + when(at) : null;
}

/** Событие по виду из `waits_for`: [чего ждём, кто или что снимет]. Имя только то, что отдал сервер. */
function event(wait, stated, elapsed, dependency) {
  if (wait?.kind === "agent") {
    const who = wait.agent ? agentName(wait.agent) : "другого исполнителя";
    return ["ответа " + who, "Ответ " + who];
  }
  if (wait?.kind === "task") {
    const card = dependency ? "карточки №" + dependency.number : "другой карточки";
    return ["закрытия " + card, "Закрытие " + card];
  }
  if (wait?.kind === "ci") {
    const check = wait.check ? "CI " + wait.check : "зафиксированной проверки CI";
    return ["успешного результата " + check, "Успешный результат " + check];
  }
  if (wait?.kind === "owner") return ["решения Дмитрия", "Решение Дмитрия"];
  return [MISSING, stated || (elapsed ? "Событие не привязано, срок вышел: нужен шаг исполнителя"
    : "Событие не привязано: снимет срок или шаг исполнителя")];
}

function dependencyOf(wait) {
  if (wait?.kind !== "task" || !wait.task_room || !wait.task_id
      || !Number.isSafeInteger(wait.task_number) || wait.task_number <= 0) return null;
  return {href: `#task:${encodeURIComponent(wait.task_room)}:${encodeURIComponent(wait.task_id)}`,
    number: wait.task_number, title: wait.task_title, status: DEPENDENCY_STATUS.get(wait.task_status) || "Статус неизвестен"};
}

/**
 * @returns {null | {kind:string, waits:string, unblocks:string, next:string|null, full:string|null,
 *   review:string|null, now:string|null, dependency?:{href:string, number:number, title:string|null, status:string}}}
 * now: помеха, которая держит карточку после вышедшего срока (`wait_obstacle`).
 * kind: owner (ответ владельца), pause (пауза или отложено владельцем), agent, task, ci, decision, time, missing.
 */
export function waitFacts(item) {
  if (!waiting(item)) return null;
  const given = item.attention_reason && item.attention_reason !== PLACEHOLDER ? item.attention_reason : null;
  // Метки события (`depends_on=`, `question=`) служебные: их смысл уже назван в «Разблокирует».
  const reason = given?.replace(LEADING_MARKS, "").trim() || null;
  const wait = item.waits_for;
  const paused = item.owner_signal === "deferred" || item.state === "paused";
  const short = shortReason(reason, paused || (!wait || ["time", "external"].includes(wait.kind)));
  const {now, full: hidden} = obstacle(item.wait_obstacle);
  // В раскрытии всё, что не поместилось на лицевую сторону: причина и помеха.
  const unfold = (text) => [text, hidden && "Сейчас: " + hidden].filter(Boolean).join("\n\n") || null;
  const full = unfold(reason && reason !== short ? given.replace(LEADING_MARKS, "") : null);
  const marks = statedMarks(reason);
  // next_step may retain an earlier external condition when the server now waits for a different event.
  const explicit = MARKS.waits.test(reason) ? undefined : naturalWait(reason);
  const current = item.board_stage === "waiting" && wait?.kind === "external" && explicit === undefined
    ? statedMarks(item.next_step) : {};
  const next = [current.next || marks.next, checkpoint(item), deadline(item)].filter(Boolean).join(" · ") || null;
  const facts = (kind, waits, unblocks, extra = {}) => ({kind, waits, unblocks, next, full, now, review: null, ...extra});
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
  if (item.state === "paused") {
    return facts("pause", own("снятия паузы"), "Снятие паузы");
  }
  if (item.question_with) {
    const jira = item.question_with === "Jira";
    return facts("agent", short || (jira ? "решения в Jira" : "ответа " + item.question_with),
      jira ? "Решение в Jira" : "Ответ " + item.question_with);
  }
  if (wait?.kind === "external") {
    const condition = current.waits || marks.waits || short;
    const actor = wait.agent && agentName(wait.agent);
    const unblocks = current.unblocks || marks.unblocks || (actor ? "Условие подтверждает " + actor : "Подтверждение условия");
    return condition ? facts("external",condition,unblocks) :
      facts("missing",MISSING,actor ? "Нужен разбор · "+actor : "Неизвестно",{review:REVIEW});
  }
  // Известное серверу событие (агент, карточка, решение) сильнее пустого текста или одного лимита.
  const known = wait && wait.kind !== "time";
  if (item.wait_basis && !known) {
    return facts("missing", MISSING, "Неизвестно", {review: item.wait_basis === "quota" ? QUOTA : REVIEW});
  }
  const kind = wait?.kind === "owner" ? "decision" : wait?.kind ?? "time";
  const dependency = dependencyOf(wait);
  const [what, unblocks] = event(wait, kind === "time" ? marks.unblocks : null, item.wait_elapsed, dependency);
  if (!reason && given && !known) {
    return facts("missing", MISSING, "Неизвестно", {review: MARK_ONLY, full: unfold(given.trim())});
  }
  // Целая понятная фраза видна без раскрытия; служебный текст и длинные фразы без неё остаются ниже.
  // Текст без основания (`wait_basis`) событие не заменяет: в «Ждёт» тогда событие с сервера.
  const coded = reason && (MARKS.waits.test(reason) || reason.length <= LIMIT && !human(reason));
  const waits = item.wait_basis ? what : short || (reason && !known ? coded ? IN_CODE : NOT_SHORT : what);
  if (waits === MISSING) return facts("missing", MISSING, "Неизвестно", {review: REVIEW});
  return facts(kind, waits, unblocks, dependency ? {dependency} : {});
}

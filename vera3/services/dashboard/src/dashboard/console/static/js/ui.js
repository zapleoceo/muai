/** Как задача выглядит для человека: статус словами, кто делает, проект, короткая фраза. */
import { knownName } from "./names.js";
import { batchStatus, batchText, mayBeSilent } from "./batch-stage.js";
import { h } from "./dom.js";
import { duration, parseUtc, when } from "./format.js";

const SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6", "--s7", "--s8"];

/** Группа решает, где задача стоит на экране: сверху то, что требует владельца. */
export const STATUS = {
  needs_owner: { word: "ждёт тебя", tone: "accent", group: "me" },
  recovery_hold: { word: "проверка запуска", tone: "warning", group: "stuck" },
  stale_progress: { word: "нет движения", tone: "serious", group: "stuck", since: true },
  lease_expired: { word: "исполнитель пропал", tone: "serious", group: "stuck", since: true },
  unassigned: { word: "никто не взял", tone: "warning", group: "new", since: true },
  in_progress: { word: "в работе", tone: "good", group: "work" },
  answered: { word: "ответ получен", tone: "neutral", group: "work" },
  handoff_pending: { word: "передаётся", tone: "neutral", group: "work" },
  waiting: { word: "ждёт", tone: "wait", group: "work" },
  paused: { word: "На паузе", tone: "neutral", group: "work" },
  blocked: { word: "заблокирована", tone: "critical", group: "stuck" },
  done: { word: "готово", tone: "good", group: "done" },
  cancelled: { word: "отменена", tone: "neutral", group: "done" },
};

export const GROUPS = [
  ["new", "Новые"],
  ["work", "В работе"],
  ["check", "На проверке"],
  ["release", "На выпуске"],
  ["waiting", "Ждут"],
  ["stuck", "Проблемные"],
  ["paused", "На паузе"],
  ["done", "Готово"],
];

/** Вопросы владельцу и внешние события видны в одной колонке доски. */
export const boardColumn = (stage) => stage === "me" ? "waiting" : stage;

// у постоянных исполнителей цвет закреплён, чтобы двое никогда не совпали
const AGENT_SLOTS = { claude: "--s7", dot: "--s2", codex: "--s4", vera: "--s3", owner: "--s1" };

const CHECK = { word: "нужна проверка", tone: "warning", group: "stuck" };

export function checkpointText(item) {
  if (item.owner_signal || !["blocked", "stale_progress", "lease_expired", "recovery_hold", "paused"].includes(item.state)) return "";
  const at = item.next_checkpoint_at || item.checkpoint;
  if (!at && mayBeSilent(item)) return "";  // о ждущей карточке никого не спрашивают
  return at ? "Контроль " + when(at) : "Контроль не назначен";
}

export function statusOf(item) {
  if (item.owner_signal === "question" || item.asks_owner) return { ...STATUS.needs_owner, word: "? Нужен ваш ответ" };
  if (item.owner_signal === "deferred") {
    if (item.state === "paused" && !item.snoozed_until) return STATUS.paused;
    return { ...STATUS.paused, word: "◷ Отложено вами" };
  }
  if (item.state === "needs_owner") return CHECK;
  if (item.question_with && item.state === "blocked") return { ...STATUS.blocked, word: item.state_label };
  if (item.question_with) return { ...STATUS.waiting, word: "вопрос у " + item.question_with };
  if (item.state === "answered" && !item.holder) return { ...STATUS.answered, group:"new" };
  // A recorded external condition can remain after its control date or need no timer at all.
  if (item.board_stage === "waiting" && item.state === "unassigned" && item.waits_for?.kind === "external")
    return { ...STATUS.waiting, word: "Ждёт внешнего условия" };
  if (["waiting","unassigned","lease_expired"].includes(item.state) && item.waiting_until && !item.wait_elapsed) {
    return { ...STATUS.waiting, group:"waiting" };
  }
  return batchStatus(item) ?? STATUS[item.state] ?? { word: item.state_label, tone: "neutral", group: "work" };
}
/** Имя из книги имён сервера по учётке, метке сессии или подписи. Для сверок не годится. */
export const agentName = (agent) => knownName(agent) ?? agent?.replaceAll("_", " ");
const PROGRAM = { dot: "codex", "claude-duet": "claude" };
/** Метка сессии, которой ещё нет в книге, на экран не попадает: до её обновления видна программа, а не Дот или Дуэт. */
export const actorName = ({ agent, session }) => session
  ? knownName(agent + "/" + session) || agentName(PROGRAM[agent] ?? agent) : agentName(agent);
export const executorName = (e) => e.name || (e.agent ? actorName(e) : agentName(e.session || e.label));

export function executorLabels(executors) {
  const shared = new Set(executors.filter((e) => e.session).map((e) => e.agent));
  return executors.map((e) => ({
    ...e, label: executorName(e) + (!e.session && shared.has(e.agent) ? " · без сессии" : ""),
  }));
}

function hash(text) {
  let value = 0;
  for (const ch of text.toLowerCase()) value = (value * 31 + ch.codePointAt(0)) >>> 0;
  return value;
}

/** Цвет следует за сущностью: один проект или исполнитель — всегда один цвет. */
const colorOf = (name) => `var(${SERIES[hash(name) % SERIES.length]})`;
export const agentColor = (agent) => (AGENT_SLOTS[agent] ? `var(${AGENT_SLOTS[agent]})` : colorOf(agent));

export function since(value) {
  if (!value) return null;
  const at = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
  return Math.max((Date.now() - at.getTime()) / 1000, 0);
}

function waitStatus(item) {
  if (!item.waiting_until || !Number.isFinite(parseUtc(item.waiting_until).getTime())) return null;
  const elapsed = item.wait_elapsed ?? item.state === "stale_progress";
  const label = elapsed ? (item.waits_for?.kind === "external" ? "Срок проверки вышел" : "Срок ожидания вышел") : "Ждёт до срока";
  return `${label} · ${when(item.waiting_until)}`;
}

export function statusTitle(item) {
  return item.owner_signal ? statusText(item) : waitStatus(item) || (batchStatus(item) ? batchText(item) : item.state_label);
}

export function statusText(item) {
  if (item.owner_signal === "question" || item.asks_owner) return statusOf(item).word;
  if (item.owner_signal === "deferred") return statusOf(item).word + (item.snoozed_until ? " до " + when(item.snoozed_until) : "");
  const wait = waitStatus(item);
  if (wait) return wait;
  const s = statusOf(item);
  const age = s.since ? since(s.at ?? item.state_since) : null;
  return age !== null ? `${s.word} ${duration(age)}` : s.word;
}

export function statusPill(item) {
  return h("span", { class: `status tone-${statusOf(item).tone}`, title: statusTitle(item) }, statusText(item));
}

/** Длинные хэши, SHA и номера запусков — служебные: в списке они только шумят. */
export function plain(text) {
  if (!text) return "";
  return text
    .replace(/\b[0-9a-f]{7,40}\b/gi, "")
    .replace(/https?:\/\/\S+/g, "")
    .replace(/\(\s*[,;]?\s*\)/g, "")
    .replace(/\s{2,}/g, " ")
    .trim();
}

/** Русское множественное число: 1 задача, 2 задачи, 5 задач. */
export function plural(n, one, few, many) {
  const tens = Math.abs(n) % 100;
  const ones = tens % 10;
  if (tens > 10 && tens < 20) return many;
  if (ones === 1) return one;
  return ones >= 2 && ones <= 4 ? few : many;
}

export function firstSentence(text, limit = 140) {
  const clean = plain(text);
  const cut = clean.split(/(?<=[.!?])\s/)[0];
  return cut.length > limit ? `${cut.slice(0, limit - 1)}…` : cut;
}

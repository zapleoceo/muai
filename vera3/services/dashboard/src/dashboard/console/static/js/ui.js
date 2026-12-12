/** Как задача выглядит для человека: статус словами, кто делает, проект, короткая фраза. */
import { h } from "./dom.js";
import { duration } from "./format.js";
import { icon } from "./icons.js";

const SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6", "--s7", "--s8"];

/** Группа решает, где задача стоит на экране: сверху то, что требует владельца. */
export const STATUS = {
  needs_owner: { word: "ждёт тебя", tone: "accent", icon: "hand", group: "me" },
  recovery_hold: { word: "ждёт твоего решения", tone: "accent", icon: "hand", group: "me" },
  stale_progress: { word: "нет движения", tone: "serious", icon: "alert", group: "stuck", since: true },
  lease_expired: { word: "исполнитель пропал", tone: "serious", icon: "alert", group: "stuck", since: true },
  unassigned: { word: "никто не взял", tone: "warning", icon: "clock", group: "stuck", since: true },
  in_progress: { word: "в работе", tone: "good", icon: "play", group: "work" },
  answered: { word: "ответ получен", tone: "neutral", icon: "message", group: "work" },
  handoff_pending: { word: "передаётся", tone: "neutral", icon: "arrow", group: "work" },
  waiting: { word: "ждёт", tone: "neutral", icon: "clock", group: "work" },
  paused: { word: "на паузе", tone: "neutral", icon: "pause", group: "work" },
  blocked: { word: "заблокирована", tone: "critical", icon: "lock", group: "work" },
  done: { word: "готово", tone: "good", icon: "check", group: "done" },
  cancelled: { word: "отменена", tone: "neutral", icon: "x", group: "done" },
};

export const GROUPS = [
  ["me", "Ждёт тебя"],
  ["stuck", "Застряло"],
  ["work", "Идёт"],
  ["done", "Сделано за сутки"],
];

const NAMES = { claude: "Claude", dot: "Dot", codex: "Codex", vera: "Вера", owner: "Дима" };
// у постоянных исполнителей цвет закреплён, чтобы двое никогда не совпали
const AGENT_SLOTS = { claude: "--s7", dot: "--s2", codex: "--s4", vera: "--s3", owner: "--s1" };

const CHECK = { word: "нужна проверка", tone: "accent", icon: "alert", group: "me" };

export function statusOf(item) {
  if (item.state === "needs_owner" && item.asks_owner === false) return CHECK;
  return STATUS[item.state] ?? { word: item.state_label, tone: "neutral", icon: "clock", group: "work" };
}
export const agentName = (agent) => NAMES[agent] ?? agent;

function hash(text) {
  let value = 0;
  for (const ch of text.toLowerCase()) value = (value * 31 + ch.codePointAt(0)) >>> 0;
  return value;
}

/** Цвет следует за сущностью: один проект или исполнитель — всегда один цвет. */
export const colorOf = (name) => `var(${SERIES[hash(name) % SERIES.length]})`;
export const agentColor = (agent) => (AGENT_SLOTS[agent] ? `var(${AGENT_SLOTS[agent]})` : colorOf(agent));

export function since(value) {
  if (!value) return null;
  const at = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
  return Math.max((Date.now() - at.getTime()) / 1000, 0);
}

export function statusPill(item) {
  const s = statusOf(item);
  const age = s.since ? since(item.state_since) : null;
  const text = age !== null ? `${s.word} ${duration(age)}` : s.word;
  return h("span", { class: `status tone-${s.tone}`, title: item.state_label }, icon(s.icon), text);
}

export function avatar(agent, { big = false } = {}) {
  if (!agent) return h("span", { class: `avatar none${big ? " big" : ""}`, title: "никто" }, "?");
  const node = h("span", { class: `avatar${big ? " big" : ""}`, title: agentName(agent) },
    agentName(agent).slice(0, 1).toUpperCase());
  node.style.background = agentColor(agent);
  return node;
}

export function projectBadge(project) {
  const name = project || "Без проекта";
  const dot = h("i", {});
  dot.style.background = colorOf(name);
  return h("span", { class: "project" }, dot, name);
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

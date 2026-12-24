/** Модель раздела «Сейчас» (docs/agents-now.md): склейка ответов API по комнате и номеру карточки.
 * Чистые функции: ни DOM, ни сети, ни часов — время приходит параметром. */
import { mayBeSilent, notStarted } from "../batch-stage.js";
import { parseUtc } from "../format.js";
import { actorName, agentName, executorName, statusOf } from "../ui.js";
import { archived } from "./agent-data.js";

export const LANES = ["stuck", "wait", "work", "none"];
const STUCK_AFTER_S = 3600;
// Шаг давнее этого помечается знаком, но карточка ещё не считается застрявшей.
const STEP_WARN_S = 900;
const TRANSFERS = new Set(["handoff_offer", "handoff_accept", "offer_accepted"]);
const TRANSFER_LIMIT = 6;
// Событие пишет сам держатель: по нему узнаём, у кого карточка была до потери аренды.
const OWN_STEPS = new Set(["claimed", "progress", "blocked", "unblocked", "resumed", "waiting", "handoff_accept"]);
// Какие источники нужны разделу: сбой одного не гасит остальные.
const NEEDS = {
  stuck: ["stuck", "board"], wait: ["board"], work: ["agents", "overview", "board"],
  people: ["agents"], transfers: ["activity"],
};
const WAIT_ORDER = ["owner", "agent", "task", "time", "other"];

export const cardKey = (room, id) => JSON.stringify([room, id]);

export function utcMs(value) {
  const ms = value ? parseUtc(value).getTime() : NaN;
  return Number.isFinite(ms) ? ms : null;
}

/** «2 ч 10 мин», «1 д 3 ч»: две старшие единицы, числа с единицами не разрываются. */
export function lasting(ms) {
  const minutes = Math.max(0, Math.floor(ms / 60000));
  if (minutes < 1) return "меньше минуты";
  const parts = [[Math.floor(minutes / 1440), "д"], [Math.floor(minutes / 60) % 24, "ч"], [minutes % 60, "мин"]];
  const first = parts.findIndex(([n]) => n > 0);
  return parts.slice(first, first + 2).filter(([n]) => n > 0).map(([n, unit]) => n + "\u00a0" + unit).join(" ");
}

function people(agents, overview) {
  const sessions = new Map();
  const byCard = new Map();
  for (const account of agents?.accounts ?? []) {
    for (const session of account.sessions ?? []) {
      sessions.set(session.reference, { ...session, windows: account.windows ?? [], account: account.label });
      const task = session.current_task;
      if (task) byCard.set(cardKey(task.room, task.task_id), { ref: session.reference });
    }
  }
  const executors = overview?.executors ?? [];
  const uses = new Map();
  for (const { registration_reference: ref } of executors) if (ref) uses.set(ref, (uses.get(ref) ?? 0) + 1);
  for (const person of executors) {
    // Одна ссылка у двоих не доказывает, кто из них держит карточку.
    const ref = uses.get(person.registration_reference) === 1 ? person.registration_reference : null;
    for (const task of [...(person.tasks ?? []), ...(person.reserved ?? [])]) {
      const key = cardKey(task.room, task.task_id);
      byCard.set(key, { ref: byCard.get(key)?.ref ?? ref, name: executorName(person), person, task });
    }
  }
  return { sessions, byCard };
}

/** Карточки доски; без неё — застрявшие и карточки исполнителей, что известно из других ответов. */
function cards({ board, stuck, overview }, now) {
  const found = new Map();
  if (board) {
    const base = utcMs(board.generated_at) ?? now;
    for (const item of board.items) found.set(cardKey(item.room, item.task_id), { item, base });
    return found;
  }
  for (const person of overview?.executors ?? []) {
    const held = [...(person.tasks ?? []).map(t => [t]), ...(person.reserved ?? []).map(t => [t, {stage: "given", after: []}])];
    for (const [t, batch] of held) {
      const step = batch ? null : utcMs(t.last_progress_at);
      found.set(cardKey(t.room, t.task_id), { base: now, item: { batch, room: t.room, task_id: t.task_id, title: t.title,
        state: "in_progress", holder: { agent: person.agent, session: person.session },
        progress_age_s: step === null ? null : (now - step) / 1000 } });
    }
  }
  for (const item of stuck?.areas?.all?.items ?? []) found.set(cardKey(item.room, item.task_id), { item, base: now });
  return found;
}

function journal(activity) {
  const offers = new Map();
  const last = new Map();
  for (const event of activity?.items ?? []) {
    const key = cardKey(event.room, event.task_id);
    if (event.kind === "handoff_offer") {
      if (!offers.has(key)) offers.set(key, event);
    } else if (OWN_STEPS.has(event.kind) && !last.has(key)) last.set(key, event.source);
  }
  return { offers, last };
}

const named = (actor) => (actor?.agent ? actorName(actor) : null);

/** Открытое ожидание карточки или null. `since` — с какого времени, `until` — до какого.
 * `late` — очередь карточки давно подошла, а начала нет: это уже не ожидание. */
function waitOf(item, titles, offer, late) {
  const w = item.waits_for;
  const since = utcMs(w?.since);
  if (item.asks_owner) {
    return { kind: "owner", target: "владельца", reason: "вопрос",
      since: since ?? (item.state === "needs_owner" ? utcMs(item.state_since) : null) };
  }
  if (item.owner_signal === "deferred") {
    return { kind: "other", target: "владельца", reason: "отложено вами", since, until: utcMs(item.snoozed_until) };
  }
  const handoff = item.state === "handoff_pending";
  if (w?.kind === "owner") return { kind: "owner", target: "владельца", reason: "ваше решение", since };
  if (w?.kind === "agent" || (!w && handoff)) {
    return { kind: "agent", target: named(w ?? offer?.target) ?? "другого агента",
      reason: handoff ? "передача не принята" : "ждёт ответа", since: since ?? (handoff ? utcMs(offer?.at) : null) };
  }
  const titled = (id) => "карточку «" + (titles.get(cardKey(item.room, id)) || id) + "»";
  if (mayBeSilent(item) && !late) {
    const { stage, since: given, after } = item.batch;
    return { kind: "task", target: stage === "given" ? "свою очередь" : stage === "next" ? "начало работы"
      : after.length ? titled(after[0]) : "другую карточку",
      reason: statusOf(item).word, since: utcMs(given) };
  }
  if (w?.kind === "task") {
    return { kind: "task", target: w.task_id ? titled(w.task_id) : "другую карточку",
      reason: w.agent ? "её ведёт " + named(w) : "ещё не закрыта", since: since ?? utcMs(item.state_since),
      until: item.wait_elapsed ? null : utcMs(item.waiting_until) };
  }
  if (w?.kind === "time" || (item.waiting_until && !item.wait_elapsed)) {
    return { kind: "time", target: "срок", reason: "ждёт до срока", since, until: utcMs(item.waiting_until) };
  }
  if (item.state === "paused") return { kind: "other", target: "исполнителя", reason: "на паузе", since };
  if (item.state === "waiting") return { kind: "other", target: "подтверждение", reason: item.state_label, since };
  return null;
}

/** Почему карточка застряла, или null. `weight` ставит пропавших первыми. */
function stuckOf(item, session, step, listed, afterMs, now) {
  const state = utcMs(item.state_since);
  // Первую на очереди ждут с её очереди, а не с выдачи: до этого исполнитель вёл другую.
  const still = notStarted(item) ? utcMs(item.batch.since) : step ?? utcMs(item.held_since);
  if (item.state === "lease_expired") return { reason: "исполнитель пропал", since: state, weight: 0 };
  // Живая аренда и свежий шаг важнее молчания связи: длинная работа без опроса — не пропажа.
  const quiet = still === null || now - still > STEP_WARN_S * 1000;
  if (item.holder && session?.alive === false && quiet) return { reason: "исполнитель пропал", since: null, weight: 0 };
  if (item.state === "stale_progress" || (item.state === "in_progress" && still !== null && now - still > afterMs)) {
    return { reason: "нет движения", since: still ?? state, weight: 1 };
  }
  if (["blocked", "recovery_hold", "needs_owner"].includes(item.state)) {
    return { reason: statusOf(item).word, since: state, weight: 1 };
  }
  return listed ? { reason: statusOf(item).word, since: state, weight: 1 } : null;
}

function limitOf(session) {
  const known = (session?.windows ?? []).filter((w) => w.percent_used != null);
  return known.length ? known.reduce((a, b) => (b.percent_used > a.percent_used ? b : a)) : null;
}

const oldest = (a, b) => (a.since ?? Infinity) - (b.since ?? Infinity) || a.key.localeCompare(b.key);

/**
 * @param {{agents?, overview?, board?, stuck?, activity?}} data последние удачные ответы, null — ответа не было
 * @param {{now: number, failed?: string[]}} clock время сервера в мс и источники, которые сейчас не ответили
 */
export function buildNow(data, { now, failed = [] }) {
  const { sessions, byCard } = people(data.agents, data.overview);
  const found = cards(data, now);
  const titles = new Map([...found].map(([key, { item }]) => [key, item.title]));
  const { offers, last } = journal(data.activity);
  const listed = new Set((data.stuck?.areas?.all?.items ?? []).map((i) => cardKey(i.room, i.task_id)));
  const afterMs = (data.stuck?.after_s ?? STUCK_AFTER_S) * 1000;
  const rows = { stuck: [], wait: [], work: [], none: [] };
  const seen = new Set();

  for (const [key, { item, base }] of found) {
    if (item.state === "done" || item.state === "cancelled") continue;
    const link = byCard.get(key);
    const session = sessions.get(link?.ref);
    const step = item.progress_age_s == null ? null : base - item.progress_age_s * 1000;
    const holder = item.holder ? actorName(item.holder) : null;
    const former = item.state === "lease_expired" ? named(last.get(key)) : null;
    const row = {
      key, room: item.room, taskId: item.task_id, title: item.title || item.task_id,
      ref: session ? link.ref : null, name: session?.label || link?.name || holder || former || (item.responsible && agentName(item.responsible)) || null,
      holder: link?.ref || holder, status: statusOf(item).word, step, stepLate: step !== null && now - step > STEP_WARN_S * 1000,
      control: utcMs(item.next_checkpoint_at), model: session?.model ?? null, limit: limitOf(session),
      // Нет ни одного отчёта — не «устарел»: такие сессии работают без самоотчёта.
      reportedAt: session?.stale ? utcMs(session.reported_at) : null, since: null, more: [],
    };
    if (link?.ref) seen.add(link.ref);
    // Идущую работу не прячем в ожидания из-за незакрытой зависимости: шаги важнее связи карточек.
    const moving = !notStarted(item) && item.waits_for?.kind === "task" && item.state === "in_progress" && item.holder
      && step !== null && now - step <= afterMs;
    const free = !item.holder && ["unassigned", "answered"].includes(item.state);
    const turn = notStarted(item) && item.batch.stage === "next" ? utcMs(item.batch.since) : null;
    const late = turn !== null && (item.batch.overdue || now - turn > afterMs);
    const wait = moving ? null : waitOf(item, titles, offers.get(key), late);
    const stuck = wait || free ? null : stuckOf(item, session, step, listed.has(key), afterMs, now);
    if (wait) rows.wait.push({ ...row, ...wait });
    else if (stuck) rows.stuck.push({ ...row, ...stuck });
    else if (free) {
      rows.none.push({ ...row, reason: row.status, since: utcMs(item.state_since) });
    } else rows.work.push({ ...row, reason: row.status, since: utcMs(item.batch?.since ?? item.held_since) });
  }

  rows.work = byHolder(rows.work, sessions);
  const free = [];
  const away = [];
  for (const s of sessions.values()) {
    if (seen.has(s.reference)) continue;
    const person = { ref: s.reference, name: s.label, status: s.status, model: s.model ?? null };
    if (!s.alive) {
      if (!archived(s.label, s.reported_at, now)) away.push(person);
    } else if (s.current_task || s.cards_in_work > 0 || s.status === "busy") {
      rows.work.push(reported(s));
    } else free.push(person);
  }
  rows.stuck.sort((a, b) => a.weight - b.weight || oldest(a, b));
  rows.wait.sort((a, b) => WAIT_ORDER.indexOf(a.kind) - WAIT_ORDER.indexOf(b.kind) || oldest(a, b));
  // Дольше всех без шага — выше.
  rows.work.sort((a, b) => (a.step ?? Infinity) - (b.step ?? Infinity) || a.key.localeCompare(b.key));
  rows.none.sort(oldest);

  return {
    now, rows, free, away, sessions,
    counts: Object.fromEntries(LANES.map((lane) => [lane, rows[lane].length])),
    dispatcher: dispatcher(data.agents?.dispatcher),
    transfers: (data.activity?.items ?? []).filter((e) => TRANSFERS.has(e.kind) && e.target).slice(0, TRANSFER_LIMIT)
      .map((e) => ({ key: e.id, at: utcMs(e.at), room: e.room, taskId: e.task_id, title: e.title,
        from: e.source.agent === "dispatcher" ? "Диспетчер" : named(e.source), to: named(e.target) })),
    missing: Object.fromEntries(Object.entries(NEEDS).map(([part, names]) =>
      [part, names.filter((name) => failed.includes(name))])),
  };
}

/** Одна строка на исполнителя: главная карточка и остальные под ней. */
function byHolder(rows, sessions) {
  const groups = new Map();
  for (const row of rows) {
    const id = row.holder ?? row.key;
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(row);
  }
  return [...groups.values()].map((group) => {
    const task = sessions.get(group[0].ref)?.current_task;
    const current = task && cardKey(task.room, task.task_id);
    group.sort((a, b) => (b.key === current) - (a.key === current) || (b.step ?? 0) - (a.step ?? 0));
    const [main, ...more] = group;
    return { ...main, more };
  });
}

/** Сессия занята, но её карточки нет среди карточек доски. */
function reported(s) {
  const task = s.current_task;
  return {
    key: "session:" + s.reference, room: task?.room ?? null, taskId: task?.task_id ?? null,
    title: task?.label ?? "Карточка на доске не найдена", ref: s.reference, name: s.label, holder: s.reference,
    status: "занят", reason: "занят", step: null, stepLate: false, control: null, model: s.model ?? null, limit: limitOf(s),
    reportedAt: s.stale ? utcMs(s.reported_at) : null, since: null, more: [],
  };
}

const MODES = { live: "рабочий", paused: "на паузе", off: "выключен", legacy: "прежний разбор",
  shadow: "теневой расчёт", fallback: "резервный разбор" };

function dispatcher(d) {
  if (!d) return null;
  return { down: d.alive === false || d.available === false, since: utcMs(d.pulse_at),
    text: (MODES[d.mode] || "режим неизвестен") + " · очередь " + (d.queue ?? 0) };
}

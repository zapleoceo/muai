/** Кто сейчас в Офисе: сессии и карточки в одной строке на участника. Чистые функции, время приходит параметром. */
import { executorName } from "../ui.js";
import { sessionKey } from "../portraits.js";
import { accountView } from "../views/agent-accounts.js";
import { workers } from "../views/agent-directory.js";
import { cardKey, lasting, utcMs } from "../views/agents-now-model.js";
import { identity } from "../views/agents-participants.js";
import { registryStatus } from "../views/executors.js";
import { cardLoad, cardView, keysOf, leased, openCards, zoneOf } from "./virtual-office-model.js";

const HOUR = 3600_000, BINS = 12;
const LOW_LIMIT = 85;
const ORDER = ["stuck", "asks", "work", "waiting", "free", "unknown"];
const ROLE_ZONE = {secretary:"dispatch", pm:"pm", developer:"dev", otk:"otk", finance:"finance",
  transcriber:"vera", investigator:"vera", translator:"vera", analyst:"vera"};
const SENT = new Set(["handoff_offer", "offer_sent"]), ACCEPTED = new Set(["handoff_accept", "offer_accepted"]);

/** Вопрос и запрос — не передача. */
const transfer = e => SENT.has(e.kind) || ACCEPTED.has(e.kind);

const accepted = events => new Set(events.filter(e => ACCEPTED.has(e.kind)).map(e => e.offer_id));

/** Передача состоялась, только если есть принятие с тем же номером предложения (taken).
 * Предложения без принятия и записи без номера считаются отдельно. */
function moves(events, taken) {
  const ids = [...new Set(events.map(e => e.offer_id).filter(Boolean))], done = ids.filter(id => taken.has(id)).length;
  return {done, offered:ids.length - done, loose:events.filter(e => !e.offer_id).length};
}

/** Чем запись не дотягивает до состоявшейся передачи; у принятия с номером и у прочих событий — пусто. */
export const doubtOf = e => transfer(e)
  ? [SENT.has(e.kind) && "предложено", !e.offer_id && "без номера"].filter(Boolean).join(", ") : "";

/** Повторный вход без возобновления оставляет две живые регистрации одной сессии: остаётся последняя. */
function latest(rows) {
  const last = new Map(), seen = r => utcMs(r.last_seen_at) ?? 0;
  const named = ({registration:r}) => r?.alive && r.session_name ? identity({agent:r.principal, session:r.session_name}) : null;
  for (const row of rows) {
    const name = named(row);
    if (name && (!last.has(name) || seen(row.registration) > seen(last.get(name).registration))) last.set(name, row);
  }
  return rows.filter(row => !named(row) || last.get(named(row)) === row);
}

/** «Собрать отчёт по сверке…»: первые слова названия, чтобы действие читалось с одного взгляда. */
export function brief(title, limit = 5) {
  const words = (title || "").split(/\s+/).filter(Boolean);
  const cut = words.slice(0, limit).join(" ").replace(/[\s·–—:,.-]+$/, "");
  return words.length > limit ? cut + "…" : cut;
}

export const ago = (at, now) => at === null ? null : now - at < 60_000 ? "только что" : lasting(now - at) + " назад";

/** Отметки за последний час по пять минут. Без единой отметки графика нет. */
export function pulse(points, now) {
  const bins = Array(BINS).fill(0);
  for (const point of points ?? []) {
    const at = utcMs(point.at), age = now - at;
    if (at !== null && age >= 0 && age < HOUR) bins[BINS - 1 - Math.floor(age / HOUR * BINS)]++;
  }
  return bins.some(Boolean) ? bins : null;
}

/** «Свободен» только при свежих данных, живой связи и паспорте сессии. */
export function stateOf({cards, alive, reported, busy, status, sources}) {
  if (cards?.length) {
    const main = mainCard(cards);
    return {state:main.stage, word:main.stage === "work" ? "в работе" : main.word.replace(/^[^\p{L}]+/u, "")};
  }
  if (sources !== "fresh") return {state:"unknown", word:"неизвестно"};
  if (status === "quota") return {state:"stuck", word:"пауза по квоте"};
  if (busy) return {state:"work", word:"занят"};
  if (["sleeping", "disabled"].includes(status)) return {state:"waiting", word:registryStatus[status].toLowerCase()};
  return alive && reported ? {state:"free", word:"свободен"} : {state:"unknown", word:"неизвестно"};
}

/** Главная карточка: сначала работа, затем вопрос владельцу, проблема и ожидание. */
export const mainCard = cards => cards.find(c => c.stage === "work") ?? cards.find(c => c.stage === "asks") ?? cards.find(c => c.stage === "stuck") ?? cards[0];

function sessionsOf(agents) {
  return new Map((agents?.accounts ?? []).flatMap(account =>
    (account.sessions ?? []).map(s => [s.reference, {...s, windows:accountView(account).windows}])));
}

/** Держателя называет только доска: его регистрация, иначе точная пара «агент + сессия».
 * Карточки участников из сводки не учитываются: сводка могла устареть после передачи. */
function holdings(board, rows, now) {
  const byReference = new Map(), byName = new Map(), held = new Map(), loose = new Map();
  for (const row of rows) {
    const r = row.registration;
    if (r) byReference.set(r.reference, row.id);
    const name = identity(r ? {agent:r.principal, session:r.session_name} : row.person);
    // Старые регистрации с тем же именем не спорят с той, что на связи. Две на связи: держатель не доказан.
    const known = byName.get(name), alive = Boolean(r?.alive);
    if (!known || alive && !known.alive) byName.set(name, {id:row.id, alive});
    else if (alive) known.id = undefined;
  }
  for (const item of openCards(board)) {
    if (!leased(item, now)) continue;
    const {reference, session} = item.holder, name = identity(item.holder);
    // Без имени сессии чужую регистрацию того же агента от своей не отличить.
    const id = byReference.get(reference) ?? (reference && !session ? undefined : byName.get(name)?.id);
    if (id === undefined && !loose.has(name)) loose.set(name, {holder:item.holder, cards:[]});
    const cards = id === undefined ? loose.get(name).cards : held.get(id) ?? held.set(id, []).get(id);
    cards.push(cardView(item));
  }
  return {held, loose};
}

function lastEvent(events, actor) {
  const name = identity(actor);
  return events.find(e => e.source && identity(e.source) === name) ?? null;
}

/**
 * Все участники на связи или с действующей арендой. Без сводки сессий остаются держатели карточек с доски.
 * @param {{board?, agents?, overview?}} data свежие и полные ответы текущей области; без ответа — undefined
 * @param {{now:number, sources:"fresh"|"stale"|"unknown", events:object[]}} context
 */
export function officePeople({board, agents, overview}, {now, sources, events}) {
  const sessions = sessionsOf(agents);
  const rows = latest(workers({people:overview?.executors, registrations:overview?.registrations}));
  const {held, loose} = holdings(board, rows, now), onBoard = keysOf(board);
  const people = [];
  for (const {id, registration:r, person:e, label} of rows) {
    const cards = held.get(id) ?? [], session = sessions.get(r?.reference);
    const alive = Boolean(r ? r.alive : e.online && e.confirmed);
    if (!alive && !cards.length) continue;
    const actor = r ? {agent:r.principal, session:r.session_name} : {agent:e.agent, session:e.session};
    people.push(person({
      id, actor, name:label, face:sessionKey(r ?? e), cards, alive, reported:Boolean(session), link:r ? {reference:r.reference} : {actor},
      busy:session?.status === "busy" || e?.tasks?.some(t => !onBoard.has(cardKey(t.room, t.task_id))), status:session?.status ?? r?.status,
      model:session?.model ?? r?.configured_model, effort:session?.effort,
      runtime:r?.runtime ?? e?.runtime, machine:r?.machine ?? e?.machine,
      seenAt:utcMs(r?.last_seen_at ?? e?.last_seen_at), reportedAt:utcMs(session?.reported_at),
      oldReport:Boolean(session?.stale && session.reported_at), windows:session?.windows ?? [],
      done7d:e?.done_7d, activity:pulse(r?.activity, now), points:r?.activity,
    }));
  }
  for (const {holder, cards} of loose.values()) {
    people.push(person({id:"holder:" + identity(holder), actor:holder, name:executorName(holder), face:sessionKey(holder), cards,
      alive:null, windows:[]}));
  }
  function person(p) {
    const last = lastEvent(events, p.actor) ?? p.points?.findLast(point => point.task_id) ?? null;
    const limit = p.windows.filter(w => w.percent_used != null).sort((a, b) => b.percent_used - a.percent_used)[0];
    const load = cardLoad(p.cards);
    const problems = [
      load.stuck > 0 && "проблемных карточек: " + load.stuck,
      p.alive === false && "нет сигнала связи",
      limit?.percent_used >= LOW_LIMIT && "лимит использован на " + Math.round(limit.percent_used) + "%",
      p.oldReport && "отчёт сессии устарел",
    ].filter(Boolean);
    const known = {board:Boolean(board), agents:Boolean(agents), overview:Boolean(overview)};
    return {...p, known, ...stateOf({...p, sources}), zone:zoneOf(p.actor) ?? "dev", last, problems, limit};
  }
  return people.sort((a, b) => ORDER.indexOf(a.state) - ORDER.indexOf(b.state) || a.name.localeCompare(b.name, "ru") || a.id.localeCompare(b.id));
}

/** Последнее обращение роли к модели: у серверных ролей это единственный след работы. */
export function roleCalls(overview) {
  const calls = {};
  for (const role of overview?.role_activity ?? []) {
    const zone = ROLE_ZONE[role.role], point = role.activity?.at(-1), at = utcMs(point?.at);
    if (!zone || at === null) continue;
    const points = [...(calls[zone]?.points ?? []), ...role.activity];
    calls[zone] = calls[zone]?.at >= at ? {...calls[zone], points}
      : {at, points, title:point.title, failed:point.kind === "error", model:role.model ?? null};
  }
  return calls;
}

/** Передачи за час по парам отделов: последняя запись и счётчик в каждую сторону. */
export function handoffs(events, now) {
  const pairs = new Map(), taken = accepted(events);
  for (const e of events.filter(transfer)) {
    const from = zoneOf(e.source), to = zoneOf(e.target), at = utcMs(e.at);
    if (!from || !to || from === to || at === null || now - at > HOUR || at > now) continue;
    const key = from + ">" + to, pair = pairs.get(key) ?? {from, to, all:[]};
    pair.all.push(e);
    pairs.set(key, pair);
  }
  return [...pairs.values()].map(({from, to, all}) => ({from, to, ...moves(all, taken), last:all[0]}));
}

/** Передачи участника за час: отдал и получил, у каждой стороны состоявшиеся, предложенные и без номера. */
export function exchanged(events, actor, now) {
  const name = identity(actor), taken = accepted(events), recent = events.filter(e => transfer(e) && e.target && now - utcMs(e.at) <= HOUR);
  return {sent:moves(recent.filter(e => identity(e.source) === name), taken),
    got:moves(recent.filter(e => identity(e.target) === name), taken)};
}

export const eventText = (e, name) => [SENT.has(e.kind) && e.target ? "Предлагает → " + name(e.target) : e.label, brief(e.title)]
  .filter(Boolean).join(": ");

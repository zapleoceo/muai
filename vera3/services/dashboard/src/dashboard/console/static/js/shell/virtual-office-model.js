import { utcMs } from "../format.js";
import { statusOf } from "../ui.js";
import { identity } from "../views/agents-participants.js";

const held = i => i.holder && (i.holder.agent !== "vera" || i.holder.session) && !["done","cancelled"].includes(i.state);
const ACTOR = new Map([
  ["dispatcher","dispatch"],["office-dispatcher","dispatch"],["pm","pm"],["finance","finance"],
  ["financier","finance"],["otk","otk"],["office_executor","dev"],["vera","vera"],
  ["office-qa","otk"],["claude","dev"],["codex","dev"],["broker-claude","dev"],["broker-codex","dev"],
  ["dot","dot"],["duet","duet"],["claude-duet","duet"],["janitor","watch"],["watchdog","watch"],
]);
export const zoneOf = actor => ACTOR.get(actor?.agent);
export const cardKey = (room, id) => JSON.stringify([room, id]);
export const keysOf = board => new Set((board?.items ?? []).map(i => cardKey(i.room,i.task_id)));

// Без этих полей ответ неполный: пустой список из него означал бы «ничего нет».
const WHOLE = {
  board:d => Array.isArray(d.items), inbox:d => Number.isInteger(d.undecided) && d.undecided >= 0,
  agents:d => Array.isArray(d.accounts), overview:d => Array.isArray(d.registrations) && Array.isArray(d.executors),
  activity:d => Array.isArray(d.items) && Array.isArray(d.handoffs),
};

export function dataState(key, record, now) {
  if (!record?.data || WHOLE[key] && !WHOLE[key](record.data)) return "unknown";
  const at = record.at ?? record.readAt;
  return record.failed || !Number.isFinite(at) || Math.abs(now - at) > 120_000 ? "stale" : "fresh";
}

/** Чем занята открытая карточка. Одно правило для чисел сводки и для списков за ними. */
export function waitsOnBoard(item) {
  if (item.board_stage != null) return ["waiting","me"].includes(item.board_stage);
  // Legacy card: keep pending handoffs and dependencies, but not paused or blocked cards.
  const {group} = statusOf(item);
  if (item.state === "paused" || item.owner_signal === "deferred" || group === "stuck") return false;
  return ["waiting","me"].includes(group) || ["waiting","handoff_pending"].includes(item.state);
}

export function flowStage(item) {
  if (waitsOnBoard(item)) return "wait";
  return statusOf(item).group === "stuck" ? "problems" : null;
}

export function mapData(board, inbox) {
  const whole = Array.isArray(board?.items), open = whole ? openCards(board) : [];
  const count = n => Number.isInteger(n) && n >= 0 ? n : null, stage = key => whole ? open.filter(i => flowStage(i) === key).length : null;
  return {total:whole ? open.length : null, wait:stage("wait"), problems:stage("problems"),
    closed:count(board?.done_day?.all), inbox:inbox?.more && inbox.pending===0?null:count(inbox?.pending), questions:count(inbox?.questions)};
}

/** Обращения агентов друг к другу и закрытие: закрытая карточка с доски просто исчезает.
 * Остальные переходы показывает сама доска, поэтому принятий здесь нет. */
const TALK = new Set(["request","question","offer_sent","handoff_offer"]);
const told = e => e.source && (e.kind === "done" || TALK.has(e.kind) && e.target);

/** Только новые записи журнала: то, что было до открытия экрана или пока он был скрыт, не повторяется. */
export function talkTracker() {
  let started = false, newest = 0;
  const seen = new Set();
  return {
    reset() { started = false; newest = 0; seen.clear(); },
    next(items, now) {
      const valid = (items ?? []).filter(e => typeof e.id === "string" && e.id && utcMs(e.at) !== null && utcMs(e.at) <= now);
      const fresh = started ? valid.filter(e => told(e) && !seen.has(e.id)
        && utcMs(e.at) >= newest && now - utcMs(e.at) <= 90_000) : [];
      started = true;
      for (const e of valid) { seen.add(e.id); newest = Math.max(newest, utcMs(e.at)); }
      while (seen.size > 128) seen.delete(seen.values().next().value);
      return fresh;
    },
  };
}

/** Сравнивает два ответа доски: карточка, сменившая место, переходит между столами. */
export function moveTracker() {
  let before = null;
  return {
    reset() { before = null; },
    next(places) {
      const moves = before ? [...places].flatMap(([key, now]) => {
        const old = before.get(key);
        return old?.place === now.place && old.who === now.who ? [] : [{...now, key, from:old?.place ?? null, to:now.place}];
      }) : [];
      before = places;
      return moves;
    },
  };
}

/** Держателя называет сервер: у истёкшей аренды он отдаёт карточку без него. Срок аренды по часам браузера не сверяется:
 * её продление событием доски не считается, и живая карточка казалась бы брошенной. */
export const leased = item => Boolean(held(item));

const STAGE_OF_GROUP = {me:"asks", work:"work", stuck:"stuck", done:"done"};
export function cardView(item) {
  const status = statusOf(item);
  return {room:item.room, id:item.task_id, title:item.title, word:status.word,
    stage:status.group !== "me" && (item.state === "waiting" || item.state === "paused") ? "waiting" : STAGE_OF_GROUP[status.group] ?? "waiting"};
}
export const openCards = board => (board?.items ?? []).filter(i => !["done","cancelled"].includes(i.state));

// Участки, где работает сам Пульт. Остальные держатели сидят за столами исполнителей.
const AT = {dispatch:"dispatch", pm:"pm", otk:"check", finance:"finance", vera:"vera", watch:"watch"};
export const stationOf = actor => AT[zoneOf(actor)] ?? null;
export const seatOf = actor => stationOf(actor) ?? "person:" + identity(actor);

/** Где карточка сейчас, только по доске: сдана на проверку, принята, у держателя или ни у кого. */
export function placeOf(item) {
  if (["done","cancelled"].includes(item.state)) return null;
  if (item.review) return item.review === "passed" ? "release" : "check";
  return leased(item) ? seatOf(item.holder) : "queue";
}

export function placesOf(board) {
  return new Map((board?.items ?? []).flatMap(i => {
    const place = placeOf(i);
    // Аренда без имени сессии: одного держателя от другого отличает только номер регистрации.
    const who = i.holder?.session ? null : i.holder?.reference ?? null;
    return place ? [[cardKey(i.room, i.task_id), {place, who, title:i.title || i.task_id, room:i.room, id:i.task_id}]] : [];
  }));
}

/** Карточки участка. Сторож показывает все проблемные, поэтому они видны и у него, и на своём месте. */
export function cardsAt(board, place) {
  const here = place === "watch" ? i => statusOf(i).group === "stuck" : i => placeOf(i) === place;
  return openCards(board).filter(here).map(cardView);
}

export function cardLoad(cards) {
  const load = {work:0, waiting:0, asks:0, stuck:0};
  for (const card of cards) load[card.stage]++;
  return load;
}

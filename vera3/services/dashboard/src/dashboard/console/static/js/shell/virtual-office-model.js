import { inArea } from "../area.js";
import { queued } from "../batch-stage.js";
import { statusOf } from "../ui.js";
import { cardKey, utcMs } from "../views/agents-now-model.js";

const held = i => i.holder && (i.holder.agent !== "vera" || i.holder.session) && !["done","cancelled"].includes(i.state);
const ROUTED = new Set(["handoff_offer","handoff_accept","offer_sent","offer_accepted"]);
const STEPS = new Set(["claimed","blocked","unblocked","done"]);
const ACTOR = new Map([
  ["dispatcher","dispatch"],["office-dispatcher","dispatch"],["pm","pm"],["finance","finance"],
  ["financier","finance"],["otk","otk"],["office_executor","dev"],["owner","owner"],["vera","vera"],
  ["office-qa","otk"],["claude","dev"],["codex","dev"],["broker-claude","dev"],["broker-codex","dev"],
  ["dot","dot"],["duet","duet"],["claude-duet","duet"],["janitor","watch"],
]);
export const zoneOf = actor => ACTOR.get(actor?.agent);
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

/** Место открытой карточки в потоке. Одно правило для чисел сводки и для списков за ними. */
export function flowStage(item) {
  const {group} = statusOf(item);
  if (group === "new") return "new";
  if (group === "stuck") return "problems";
  if (group === "waiting" || queued(item) || ["waiting","handoff_pending","paused"].includes(item.state)) return "wait";
  return group === "work" && item.state === "in_progress" && item.holder ? "work" : null;
}

export function mapData(board, inbox, area) {
  const scoped = Array.isArray(board?.items) ? {...board, items:board.items.filter(i => inArea(i,area))} : null;
  const keys = ["total","work","new","wait","problems","owner"];
  const metrics = Object.fromEntries(keys.map(k=>[k,scoped ? 0 : null]));
  for (const item of scoped?.items ?? []) {
    if (["done","cancelled"].includes(item.state)) continue;
    metrics.total++;
    const stage = flowStage(item);
    if (item.asks_owner) metrics.owner++;
    if (stage) metrics[stage]++;
  }
  metrics.closed = Number.isInteger(board?.done_day?.[area]) ? board.done_day[area] : null;
  metrics.inbox = Number.isInteger(inbox?.undecided) && inbox.undecided >= 0 ? inbox.undecided : null;
  metrics.questions = Number.isInteger(inbox?.questions) ? inbox.questions : null;
  return {scoped, metrics};
}

/** Historical rows do not animate on first load or after a reset. Unknown actors never gain a role. */
export function routeTracker() {
  let started = false, newest = 0;
  const seen = new Set();
  return {
    reset() { started = false; newest = 0; seen.clear(); },
    next(items, scope, now) {
      const valid = (items ?? []).flatMap(e => {
        const at = utcMs(e.at);
        return typeof e.id === "string" && e.id && at !== null && at <= now ? [{...e, ms:at}] : [];
      }).sort((a,b)=>b.ms-a.ms);
      const match = started && valid.find(e => {
        const from = zoneOf(e.source), to = zoneOf(e.target);
        const moved = ROUTED.has(e.kind) ? to && from !== to : STEPS.has(e.kind);
        return moved && from && !seen.has(e.id) && e.ms >= newest && now - e.ms <= 90_000 &&
          e.room && e.task_id && scope.has(cardKey(e.room,e.task_id));
      });
      started = true;
      newest = Math.max(newest,valid[0]?.ms ?? 0);
      for (const e of valid) seen.add(e.id);
      while (seen.size > 128) seen.delete(seen.values().next().value);
      return match ? {...match, from:zoneOf(match.source), to:ROUTED.has(match.kind) ? zoneOf(match.target) : null} : null;
    },
  };
}

/** Cross-area or personal sources never enter the Work model, even if a late response exists. */
export function permitsOfficeSource(key, area) {
  if (key === "inbox" || key === "board") return true;
  if (key === "hub") return area === "all";
  return area !== "work" && ["agents","overview","activity","finance"].includes(key);
}

export const leased = (item, now) => Boolean(held(item)) && (utcMs(item.holder.lease_until) ?? 0) > now;

/** Только точный принципал и действующая аренда. Имя, модель или проект роль не доказывают. */
function roleOfLease(item, now) {
  return leased(item,now) ? zoneOf(item.holder) ?? null : null;
}

const DEPT_HOLDERS = new Set(["pm","finance","otk","dev","dispatch","vera"]);

/** Отдел карточки для суженного канбана. */
export function departmentOfLease(item, now) {
  const role = roleOfLease(item,now);
  return DEPT_HOLDERS.has(role) ? role : null;
}

const STAGE_OF_GROUP = {work:"work", stuck:"stuck", done:"done"};
export function cardView(item) {
  const status = statusOf(item);
  return {room:item.room, id:item.task_id, title:item.title, word:status.word,
    stage:queued(item) || item.state === "waiting" || item.state === "paused" ? "waiting" : STAGE_OF_GROUP[status.group] ?? "waiting"};
}
export const openCards = board => (board?.items ?? []).filter(i => !["done","cancelled"].includes(i.state));

/** Карточки агента: у Владельца вопросы к нему, у Сторожа все проблемные, у остальных действующие аренды. */
export function agentCards(board, id, now) {
  const mine = {owner:i=>i.asks_owner, watch:i=>statusOf(i).group === "stuck"}[id] ?? (i=>roleOfLease(i,now) === id);
  return openCards(board).filter(mine).map(cardView);
}

export function cardLoad(cards) {
  const load = {work:0, waiting:0, stuck:0};
  for (const card of cards) load[card.stage]++;
  return load;
}

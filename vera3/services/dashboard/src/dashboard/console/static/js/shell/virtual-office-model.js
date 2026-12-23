import { inArea } from "../area.js";
import { statusOf } from "../ui.js";
import { buildNow, cardKey, utcMs } from "../views/agents-now-model.js";

const held = i => i.holder && (i.holder.agent !== "vera" || i.holder.session) && !["done","cancelled"].includes(i.state);
const ROUTED = new Set(["handoff_offer","handoff_accept","offer_sent","offer_accepted"]);
const ACTOR = new Map([
  ["dispatcher","dispatch"],["office-dispatcher","dispatch"],["pm","pm"],["finance","finance"],
  ["financier","finance"],["otk","otk"],["office_executor","dev"],["owner","owner"],["vera","vera"],
  ["dot","dot"],["duet","duet"],["claude-duet","duet"],["janitor","watch"],
]);
export const zoneOf = actor => ACTOR.get(actor?.agent);
export const keysOf = board => new Set((board?.items ?? []).map(i => cardKey(i.room,i.task_id)));

export function dataState(record, now) {
  if (!record?.data) return "unknown";
  const at = record.at ?? record.readAt;
  return record.failed || !Number.isFinite(at) || Math.abs(now - at) > 120_000 ? "stale" : "fresh";
}

export function mapData(board, inbox, area) {
  const scoped = Array.isArray(board?.items) ? {...board, items:board.items.filter(i => inArea(i,area))} : null;
  const keys = ["total","work","new","wait","problems","owner"];
  const metrics = Object.fromEntries(keys.map(k=>[k,scoped ? 0 : null]));
  for (const item of scoped?.items ?? []) {
    if (["done","cancelled"].includes(item.state)) continue;
    metrics.total++;
    const {group} = statusOf(item);
    if (item.asks_owner) metrics.owner++;
    if (group === "new") metrics.new++;
    else if (group === "stuck") metrics.problems++;
    else if (group === "waiting" || ["waiting","handoff_pending","paused"].includes(item.state)) metrics.wait++;
    else if (group === "work" && item.state === "in_progress" && item.holder) metrics.work++;
  }
  metrics.inbox = Number.isInteger(inbox?.undecided) && inbox.undecided >= 0 ? inbox.undecided : null;
  metrics.questions = Number.isInteger(inbox?.questions) ? inbox.questions : null;
  return {scoped, metrics};
}

/** Join by room/task ID via the existing model, then verify principal and exact session against the lease. */
export function linkedCards(board, agents, overview, now) {
  const output = new Map();
  if (!board || !agents || !overview) return output;
  const refs = new Map((overview.registrations ?? []).map(r=>[r.reference,r]));
  const cards = new Map(board.items.filter(i => held(i) && (utcMs(i.holder.lease_until) ?? 0) > now).map(i=>[cardKey(i.room,i.task_id),i]));
  const result = buildNow({board,agents,overview},{now});
  for (const row of Object.values(result.rows).flat(1).flatMap(r=>[r,...r.more])) {
    const item = cards.get(row.key), r = refs.get(row.ref);
    if (!item || !r || item.holder.agent !== r.principal || (item.holder.session ?? null) !== (r.session_name ?? null)) continue;
    const list = output.get(r.reference) ?? [];
    list.push(item); output.set(r.reference,list);
  }
  return output;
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
        return ROUTED.has(e.kind) && !seen.has(e.id) && e.ms >= newest && now - e.ms <= 90_000 && from && to && from !== to &&
          e.room && e.task_id && scope.has(cardKey(e.room,e.task_id));
      });
      started = true;
      newest = Math.max(newest,valid[0]?.ms ?? 0);
      for (const e of valid) seen.add(e.id);
      while (seen.size > 128) seen.delete(seen.values().next().value);
      return match ? {...match, from:zoneOf(match.source), to:zoneOf(match.target)} : null;
    },
  };
}

/** Cross-area or personal sources never enter the Work model, even if a late response exists. */
export function permitsOfficeSource(key, area) {
  if (key === "inbox" || key === "board") return true;
  if (key === "hub") return area === "all";
  return area !== "work" && ["agents","overview","activity","finance"].includes(key);
}

const DEPT_HOLDERS = new Set(["pm","finance","otk","dev","dispatch","vera"]);

/** Only exact role principals and active leases. A name, model or project is not a role. */
function roleOfLease(item, now) {
  return held(item) && (utcMs(item.holder.lease_until) ?? 0) > now ? zoneOf(item.holder) ?? null : null;
}

export function departmentOfLease(item, now) {
  const role = roleOfLease(item,now);
  return DEPT_HOLDERS.has(role) ? role : null;
}

const cardView = item => ({room:item.room, id:item.task_id, title:item.title, state:statusOf(item).group,
  until:utcMs(item.holder?.lease_until)});

export const cardsHeldBy = (board, role, now) =>
  (board?.items ?? []).filter(i => roleOfLease(i,now) === role).map(cardView);

export const ownerQuestions = board =>
  (board?.items ?? []).filter(i => i.asks_owner && !["done","cancelled"].includes(i.state)).map(cardView);

export function departmentLoad(board, now) {
  if (!Array.isArray(board?.items)) return { groups:new Map(), unattributed:null };
  const groups = new Map();
  let unattributed = 0;
  for (const item of new Map(board.items.map(i=>[cardKey(i.room,i.task_id),i])).values()) {
    if (["done","cancelled"].includes(item.state)) continue;
    const role = departmentOfLease(item,now);
    if (!role) {
      unattributed++;
      continue;
    }
    const count = groups.get(role) ?? {held:0, work:0, problems:0, cards:[]};
    count.held++;
    count.cards.push(cardView(item));
    if (item.state === "in_progress" && statusOf(item).group === "work") count.work++;
    else if (statusOf(item).group === "stuck") count.problems++;
    groups.set(role, count);
  }
  return {groups, unattributed};
}

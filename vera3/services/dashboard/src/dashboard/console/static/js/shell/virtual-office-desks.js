/** Снимок рабочих мест. Вызовы относятся к должностям, аренды и предложения — к реальным участникам. */
import { utcMs } from "../format.js";
import { cardKey, leased, openCards, seatOf } from "./virtual-office-model.js";

const PHASE = {handoff_offer:"offered", offer_sent:"offered", handoff_accept:"accepted", offer_accepted:"accepted", done:"done"};
const LAST = new Set(["done", "error", "cancelled"]);
const WORD = {work:"Работает", waiting:"В очереди", free:"Свободен", unknown:"Нет данных"};
const list = items => Array.isArray(items) ? items : [];
const seat = role => "role:" + role;
const recent = (at, now) => at !== null && at <= now && now - at <= 90_000;
const newest = (a, b) => utcMs(b.at) - utcMs(a.at);
const fresh = (response, now) => !response?.generated_at ||
  Math.abs(now - (utcMs(response.generated_at) ?? -Infinity)) <= 120_000;

function roleDesks(activity, overview, now) {
  const runtime = activity?.runtime;
  const catalogue = Array.isArray(runtime?.roles) ? runtime.roles :
    list(overview?.role_activity).map(row => ({id:row.role, name:row.label, tracked:false}));
  const byId = new Map(catalogue.filter(r=>r?.id && r.name).map(({id,name,tracked})=>
    [id, {id, name, tracked:tracked ?? id !== "developer", seat:seat(id), running:[], queued:[], last:null}]));
  const runs = [], seen = new Set();
  const available = runtime?.available === true && Array.isArray(runtime.jobs) && fresh(activity, now);
  let complete = available && runtime.complete === true && Array.isArray(runtime.roles);
  for (const job of list(runtime?.jobs)) {
    if (!job?.id || !job.role) { complete = false; continue; }
    if (seen.has(job.id)) continue;
    seen.add(job.id);
    const {id, role, status, created_at, started_at, completed_at} = job;
    const done = LAST.has(status);
    if (!done && !available) continue;
    const at = done ? completed_at : status === "running" ? started_at : created_at;
    const ms = utcMs(at);
    if (!done && (!["pending", "running"].includes(status) || completed_at || (at && ms === null))) {
      complete = false;
      continue;
    }
    if (ms !== null && ms > now) { complete = false; continue; }
    // Один вызов с редактурой — одна запись и одно движение, даже если видны два участника.
    const seats = [], action = job.action || "Обработка запроса";
    for (const key of new Set(job.editor === true ? [role, "editor"] : [role])) {
      const desk = byId.get(key);
      if (!desk) continue;
      seats.push(desk.seat);
      const embedded = key !== role;
      const item = {id, status, at:ms === null ? null : at, embedded,
        action:embedded ? "Стиль текста · " + action : action};
      if (!done) (status === "running" ? desk.running : desk.queued).push(item);
      else if (!desk.last || newest(item, desk.last) < 0) desk.last = item;
    }
    if (available && seats.length && status !== "pending" && recent(ms, now))
      runs.push({id:id + ":" + status, at, kind:done ? status : "started", seats, action});
  }
  const roles = [...byId.values()].map(desk => {
    const current = desk.running.sort(newest)[0] ?? desk.queued.sort(newest)[0];
    // Разработчики заняты и вне брокера. Их присутствие показывает отдельная сессия.
    const state = current ? (current.status === "running" ? "work" : "waiting") :
      complete && desk.tracked ? "free" : "unknown";
    return {...desk, state, word:WORD[state], action:current?.action ?? null, sleeping:state === "free"};
  });
  return {roles, runs:runs.sort(newest), complete};
}

function publicCard(item) {
  const c = item.public_route;
  return c && c.room === item.room && c.task_id === item.task_id
    ? {room:c.room, task_id:c.task_id, title:c.title} : null;
}

function mail(activity, board, now) {
  const trays = new Map(), offers = [], events = [], seen = new Set(), pending = new Map();
  const key = item => cardKey(item.room, item.task_id);
  const cards = new Map(list(board?.items).map(item=>[key(item), item]));
  const projected = item => {
    const row = cards.get(key(item)), card = publicCard(item);
    // После смены доступа журнал предыдущего чтения больше не раскрывает название.
    if (!card || row && !publicCard(row)) return null;
    return {...card, task_number:Number.isInteger(row?.task_number) ? row.task_number : null};
  };
  const tray = place => {
    if (!trays.has(place)) trays.set(place, {inbox:[], opened:[], outbox:[]});
    return trays.get(place);
  };
  const items = [...list(activity?.handoffs), ...list(activity?.items)].sort(newest);
  for (const event of items) {
    const kind = PHASE[event.kind], at = utcMs(event.at);
    if (!kind || !event.id || seen.has(event.id) || at === null || at > now || !event.source?.agent) continue;
    if (kind !== "done" && !event.target?.agent) continue;
    seen.add(event.id);
    const from = seatOf(event.source), to = kind === "done" ? "done" : seatOf(event.target);
    const active = kind === "offered" && event.active === true && Boolean(event.offer_id);
    const card = projected(event);
    if (card && recent(at, now))
      events.push({...card, id:event.id, at:event.at, kind, from, to, offer_id:event.offer_id ?? null, active});
    // Историческая выдача и исчезновение с доски не доказывают ни ожидания, ни завершения.
    if (!pending.has(key(event))) pending.set(key(event), {from, to, event, active, kind});
  }
  for (const item of openCards(board)) {
    const card = projected(item), offer = pending.get(key(item));
    if (offer?.active) {
      offers.push(key(item));
      const offered = card && publicCard(offer.event) ? {...card, offer_id:offer.event.offer_id} : {};
      tray(offer.from).outbox.push(offered);
      tray(offer.to).inbox.push(offered);
    } else if (leased(item)) {
      const holder = seatOf(item.holder);
      const accepted = offer?.kind === "accepted" && holder === offer.to && publicCard(offer.event);
      tray(holder).opened.push(card ? {...card, offer_id:accepted ? offer.event.offer_id : null} : {});
    }
  }
  return {trays, offers, events};
}

/** Источники из safeData. Неполный ответ и закрытая вкладка не свидетельствуют о простое. */
export function officeDesks({activity, board, people, overview}, now) {
  const current = Array.isArray(board?.items) && fresh(board, now) ? board : null;
  const known = Array.isArray(current?.items) && Array.isArray(overview?.registrations) &&
    fresh(overview, now) && Array.isArray(people) && people.every(p => p.known?.agents !== false);
  const sessions = list(people).map(p => {
    const live = known && p.alive === true && ["working", "free"].includes(p.presence) && p.state !== "unknown";
    const state = live ? p.state : "unknown";
    return {id:p.id, seat:seatOf(p.actor), live, state, word:live ? p.word : WORD.unknown,
      sleeping:state === "free" && p.presence === "free" && !p.busy && !p.cards?.length};
  });
  return {...roleDesks(activity, overview, now), sessions, known, at:utcMs(activity?.generated_at) ?? now,
    ...mail(fresh(activity, now) ? activity : null, current, now)};
}

/** Первый снимок после скрытия или потери источника задаёт начальное состояние без повторов. */
export function deskTracker() {
  const seen = new Map();
  let through = null, occupied = null;
  return {
    reset() { through = null; occupied = null; seen.clear(); },
    next(desks, now) {
      const runs = [], arrivals = [];
      if (desks.complete) {
        for (const run of desks.runs) {
          const at = utcMs(run.at);
          if (through !== null && at >= through && recent(at, now) && !seen.has(run.id)) runs.push(run);
          seen.set(run.id, at);
        }
        through = Math.max(through ?? 0, desks.at);
        for (const [id, at] of seen) if (!recent(at, now)) seen.delete(id);
      } else through = null;
      if (desks.known) {
        if (occupied) arrivals.push(...desks.sessions.filter(s => s.live && !occupied.has(s.seat)));
        occupied = new Set(desks.sessions.map(s => s.seat));
      } else occupied = null;
      return {runs, arrivals};
    },
  };
}

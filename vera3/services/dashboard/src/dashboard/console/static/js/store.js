/** Общие данные сводки и задач: один набор запросов на цикл обновления для всех экранов. */
import { api } from "./api.js";
import { GROUPS, statusOf } from "./ui.js";

const FRESH_MS = 5000;
let cached = null;
let pending = null;

function groups(items) {
  const out = Object.fromEntries(GROUPS.map(([id]) => [id, []]));
  for (const item of items) {
    const group = statusOf(item).group;
    // «закрыта за 24 ч» решает сервер (closed_24h): у сводки и доски одно окно и одни часы
    if (group !== "done" || item.closed_24h) out[group].push(item);
  }
  return out;
}

async function load() {
  const [work, me, done, overview, sla] = await Promise.all([
    api.queue("work"), api.queue("me"), api.queue("done"), api.overview(), api.sla(1),
  ]);
  return { groups: groups([...me.items, ...work.items, ...done.items]), overview, sla, doneDay: done.done_day };
}

/** Несколько экранов в одном цикле получают один ответ, а не по запросу каждый. */
export function snapshot({ force = false } = {}) {
  if (!force && cached && Date.now() - cached.at < FRESH_MS) return Promise.resolve(cached.data);
  pending ??= load().then((data) => {
    cached = { at: Date.now(), data };
    return data;
  }).finally(() => { pending = null; });
  return pending;
}

export const invalidate = () => { cached = null; };

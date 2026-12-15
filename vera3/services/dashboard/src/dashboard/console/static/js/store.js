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
  const [active, done, overview, sla] = await Promise.all([
    api.queue("active"), api.queue("done"), api.overview(), api.sla(1),
  ]);
  // A card can change state between reads. Use the newer observation of each room/task pair.
  const records = new Map();
  for (const batch of [active, done].sort((a, b) => Date.parse(a.generated_at) - Date.parse(b.generated_at))) {
    for (const item of batch.items) records.set(JSON.stringify([item.room, item.task_id]), item);
  }
  return { groups: groups(records.values()), overview, sla, doneDay: done.done_day, doneProjects: done.done_projects };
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

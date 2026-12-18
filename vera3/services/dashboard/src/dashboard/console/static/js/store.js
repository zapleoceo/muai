/** Общие чтения без хранения: одинаковый GET в полёте отдаёт один промис, а после ответа
 * (или отказа) запись удаляется — следующий читатель всегда идёт на сервер. */
import { api } from "./api.js";
import { GROUPS, statusOf } from "./ui.js";

const reads = new Map();

function read(key, load) {
  const current = reads.get(key);
  if (current) return current;
  const promise = load().finally(() => {
    if (reads.get(key) === promise) reads.delete(key);
  });
  reads.set(key, promise);
  return promise;
}

export const invalidate = () => reads.clear();
export const activeQueue = () => read("active", () => api.queue("active"));
export const overviewData = () => read("overview", api.overview);

/** Пути `api/*`, которые окна Studio (`studio/context.js`) читают через общий `read`:
 * одинаковый GET, пока он в полёте, отдаёт один и тот же промис. */
const SHARED = { "queue?tab=active": activeQueue, overview: overviewData };
export const sharedRead = (path) => SHARED[path]?.();
export const forget = (key) => reads.delete(key);
export const daySla = () => read("sla", () => api.sla(1));

/** Открытая карточка и вопросы на сводке могут запрашивать одну задачу одновременно. */
export const taskData = (room, id) => read(JSON.stringify([room, id]), () => api.task(room, id));

export async function snapshot({archive = false} = {}) {
  const [active, done] = await Promise.all([activeQueue(), read("done", () => api.queue("done"))]);
  // Между чтениями карточка может сменить колонку. Берём более свежую версию.
  const records = new Map();
  for (const batch of [active, done].sort((a, b) => Date.parse(a.generated_at) - Date.parse(b.generated_at))) {
    for (const item of batch.items) records.set(JSON.stringify([item.room, item.task_id]), item);
  }
  const groups = Object.fromEntries(GROUPS.map(([id]) => [id, []]));
  for (const item of records.values()) {
    const group = statusOf(item).group;
    if (group !== "done" || item.closed_24h || (archive && item.state === "done")) groups[group].push(item);
  }
  return { groups, doneDay: done.done_day, doneProjects: done.done_projects };
}

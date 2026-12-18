/** Общие чтения одного поколения. Устаревший ответ не заполняет новый кэш. */
import { api } from "./api.js";
import { GROUPS, statusOf } from "./ui.js";

const FRESH_MS = 5000;
const reads = new Map();

function read(key, load) {
  const current = reads.get(key);
  if (current && Date.now() < current.until) return current.promise;
  const entry = { until: Infinity };
  entry.promise = load().then((data) => {
    entry.until = Date.now() + FRESH_MS;
    return data;
  }, (error) => {
    if (reads.get(key) === entry) reads.delete(key);
    throw error;
  });
  reads.set(key, entry);
  return entry.promise;
}

export const invalidate = () => reads.clear();
export const activeQueue = () => read("active", () => api.queue("active"));
export const overviewData = () => read("overview", api.overview);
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

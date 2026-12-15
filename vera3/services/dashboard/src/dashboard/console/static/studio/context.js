/** Связка модулей Vera Studio со столом: кэш запросов `api/studio/*`, штат, карточка запуска,
 * черновик задачи и тихое обновление окон Брокера, Веры и Агентов (Офис обновляет поток `live.js`). */
import { invalidate } from "../js/store.js";
import { splitAgent } from "./agents.js";
import { jobCard } from "./broker.js";
import { newTask } from "./office.js";
import { inputSummary, profile, titles } from "./staff.js";
import { api, span } from "./ui.js";

const POLL_MS = 4000;
const LIVE_SECTIONS = ["log", "approvals", "schedule", "jobs", "flows", "people", "org", "dispatch", "department"];
const STILL_SECTIONS = ["models", "hublog", "access"];

/** Флаг общего планировщика сервера: в `studio/team` или в `studio/settings` (объектом или строкой списка).
 * Нет флага — планировщик считается выключенным, обещать «следующий запуск» нельзя. */
function schedulerEnabled(team, settings) {
  if (team?.scheduler_enabled !== undefined) return team.scheduler_enabled === true;
  if (Array.isArray(settings)) {
    const row = settings.find((s) => s.key === "scheduler_enabled");
    return row ? ["1", "true", true, 1].includes(row.value) : false;
  }
  return settings?.scheduler_enabled === true;
}

/**
 * @param {object} desk состояние стола (`desktop`): дополняется полями, которых ждут модули Studio
 * @param {{task: (room: string, taskId: string) => void}} office карточка задачи Офиса
 */
export function studioContext(desk, { task }) {
  const cache = new Map();
  function load(path) {
    const rec = cache.get(path);
    if (rec && Date.now() - rec.time < (path === "studio/models" ? 90000 : 14000)) return rec.value;
    const value = api(path).catch((err) => {
      if (cache.get(path)?.value === value) cache.delete(path);
      throw err;
    });
    cache.set(path, { time: Date.now(), value });
    return value;
  }

  async function teamData() {
    const data = await load("studio/team");
    const settings = data.scheduler_enabled === undefined ? await load("studio/settings").catch(() => null) : null;
    const catalog = data.agents.map(splitAgent);
    const hidden = data.templates || { agents: [], plans: [] };
    ctx.agents = catalog.filter(a => !hidden.agents.includes(a.agent_def_id));
    const plans = data.plans.filter(p => !hidden.plans.includes(p.id));
    ctx.team = { ...data, agents: ctx.agents, plans, catalog, allPlans: data.plans,
      scheduler_enabled: schedulerEnabled(data, settings) };
    const item = ctx.windows.get("team")?.side.querySelector('[data-section="approvals"]');
    if (item) {
      item.querySelector(".counter")?.remove();
      const n = data.runs.filter((r) => r.state === "review").length;
      if (n) item.append(span(n, "counter"));
    }
    return ctx.team;
  }

  const ctx = Object.assign(desk, {
    load, teamData, task, inputSummary, titles, agents: [],
    job: (id, attempt) => jobCard(ctx, id, attempt),
    draft: (title, text) => { ctx.open("office", "tasks"); newTask(ctx, { title, text }); },
    profile: (a, tab) => profile(ctx, a, tab),
    reload: async () => {
      cache.clear();
      invalidate();
      for (const w of ctx.windows.values()) w.updated = 0;
      await ctx.refresh(ctx.focus(), true, null, true);
    },
  });

  setInterval(() => {
    const id = ctx.focus();
    const w = ctx.windows.get(id);
    if (!w || id === "office" || document.hidden || w.panel.open || !document.getElementById("popover").hidden
      || w.body.contains(document.activeElement) || w.body.querySelector("details[open]")) return;
    const live = LIVE_SECTIONS.includes(w.section);
    if (Date.now() - w.updated < (live ? 7000 : 44000) || STILL_SECTIONS.includes(w.section)) return;
    if (id === "team") {
      cache.delete("studio/team");
      if (w.section === "people") cache.delete("overview");
      if (w.section === "org") cache.delete("queue?tab=active");
    }
    if (id === "broker") cache.delete("studio/jobs");
    ctx.refresh(id, true);
  }, POLL_MS);
  return ctx;
}

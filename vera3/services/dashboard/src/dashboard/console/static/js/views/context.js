/** Связка модулей Vera Studio со столом: кэш запросов `api/studio/*`, штат, карточка запуска,
 * черновик задачи и тихое обновление окон Брокера, Веры и Агентов (Офис обновляет поток `live.js`). */
import { style } from "../apps.js";
import { invalidate } from "../store.js";
import { inputSummary, splitAgent, titles } from "./agent-fields.js";
import { api, staleBuild, toast } from "../kit.js";

const POLL_MS = 4000;
const LIVE_SECTIONS = ["log", "approvals", "schedule", "jobs", "flows", "org", "dispatch", "department", "disconnected"];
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
    ctx.studioMenu(ctx.agents.some(a => a.active));
    const plans = data.plans.filter(p => !hidden.plans.includes(p.id));
    ctx.team = { ...data, agents: ctx.agents, plans, catalog, allPlans: data.plans,
      scheduler_enabled: schedulerEnabled(data, settings) };
    ctx.badge("team", "approvals", data.runs.filter((r) => r.state === "review").length);
    return ctx.team;
  }

  // Не открывать поздний ответ импорта в другом окне.
  // Сбой загрузки кода или стилей — старая вкладка после выкладки; ошибки render показываются как есть.
  async function show(module, render) {
    const id = desk.focus(), panel = desk.windows.get(id);
    const section = panel?.section;
    let view;
    try {
      [view] = await Promise.all([module, id === "team" && style("agents")]);
    } catch { staleBuild(); return; }
    try {
      if (panel && desk.focus() === id && panel.section === section) await render(view);
    } catch (err) { toast(err.message); }
  }

  const ctx = Object.assign(desk, {
    load, teamData, task, inputSummary, titles, agents: [],
    job: (id, attempt) => show(import("./broker.js"), m => m.jobCard(ctx, id, attempt)),
    draft: (title, text) => {
      if (!ctx.focus()) ctx.open("office", "tasks");
      return show(import("./office.js"), m => m.newTask(ctx, { title, text }));
    },
    profile: (a, tab) => show(import("./staff.js"), m => m.profile(ctx, a, tab)),
    /** Панель участника на карте. `search` — запасной поиск, если его записи уже нет. */
    openAgent: target => ctx.open("team", "agents-live", { ...target, routeKey: "agents-live" }),
    openExecutor: person => ctx.openAgent({ reference: person.reference || person.registration_reference,
      actor: person.agent && { agent: person.agent, session: person.session },
      search: person.label || person.session || person.agent }),
    reload: async ({keepInput = false} = {}) => {
      cache.clear();
      invalidate();
      for (const w of ctx.windows.values()) w.updated = 0;
      await ctx.refresh(ctx.focus(), true, null, !keepInput);
    },
  });

  setInterval(() => {
    const id = ctx.focus();
    const w = ctx.windows.get(id);
    if (!w || w.refreshing || id === "office" || document.hidden || w.panel.open || !document.getElementById("popover").hidden
      || w.body.contains(document.activeElement) || w.body.querySelector("details[open], [data-picking]")) return;
    const live = LIVE_SECTIONS.includes(w.section);
    if (Date.now() - w.updated < (live ? 7000 : 44000) || STILL_SECTIONS.includes(w.section)) return;
    if (id === "team") {
      cache.delete("studio/team");
      if (w.section === "org") cache.delete("queue?tab=active");
    }
    if (id === "broker") cache.delete("studio/jobs");
    w.refreshing = true;
    ctx.refresh(id, true).finally(() => { w.refreshing = false; });
  }, POLL_MS);
  return ctx;
}

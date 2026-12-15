/** Единый экран отдела. Назначение, решение и операция имеют разные источники. */
import { api, box, button, empty, face, form, h, icon, input, label, stamp, sub, toast } from "./ui.js";
import { editAgent } from "./agents.js";

export async function center(ctx) {
  const data = await api("department");
  async function openAgent(id) {
    try {
      const team = await ctx.teamData();
      const agent = team.agents.find(a => a.agent_def_id === id);
      if (!agent) return toast("Обновите список агентов");
      if (ctx.focus() === "team" && ctx.windows.get("team")?.section === "department") ctx.profile(agent);
    } catch (err) { toast(err.message); }
  }
  const waiting = data.events.filter(e => e.state === "unmatched").length;
  const busy = data.events.filter(e => ["queued", "sending", "running", "executing"].includes(e.state)).length;
  const navigate = section => {
    if (section === "dispatch") {
      ctx.dispatchSource = "";
      ctx.dispatchFilter = "";
      ctx.dispatchOpen = null;
    }
    ctx.open(section);
  };
  const route = (section, name, symbol, note) => button(
    box("stack", icon(symbol, 20), h("b", {}, name), sub(note)), () => navigate(section), "tile station");
  const agents = data.agents.map(agent => {
    const id = agent.agent_def_id;
    const duties = data.duties.filter(d => d.agent === id && d.enabled);
    const tools = data.grants.find(g => g.id === id)?.tools || [];
    return button(box("row", face(id), box("copy", h("b", {}, agent.name),
      sub(agent.role + " · " + (agent.active ? "включён" : "черновик")),
      sub("Обязанности · " + duties.length + "   Инструменты · " + tools.length)),
      icon("next", 17)), () => openAgent(id), "record");
  });
  const services = { office: "summary", broker: "usage", vera: "sources", knowledge: "knowledge" };
  return box("pad center", box("row between wrap", h("h1", {}, "ИИ-департамент"),
    button("Новый агент", () => editAgent(ctx), "primary", "plus")),
    box("stations",
      route("dispatch", "События", "jobs", "В работе · " + busy),
      route("tools", "Фабрики", "zones", "Систем · " + data.factories.length),
      route("duties", "Назначение", "links", "Правил · " + data.duties.filter(d => d.enabled).length),
      route("people", "Агенты", "team", "Включено · " + data.agents.filter(a => a.active).length),
      route("tools", "Инструменты", "settings", "Операций · " + data.factories.flatMap(f => f.tools).length)),
    waiting > 0 && button("Без исполнителя · " + waiting, () => {
      ctx.dispatchSource = ""; ctx.dispatchFilter = "unmatched"; ctx.open("dispatch");
    }, "plain", "jobs"),
    box("dual", box("tile", h("h2", {}, "Профили агентов"),
      ...agents, !agents.length && empty("Создайте агента, задайте инструкцию и назначьте обязанности.")),
    box("tile", h("h2", {}, "Подключённые системы"),
      ...data.factories.map(f => button(box("row", icon("links", 18), box("copy", h("b", {}, f.title),
        sub("Типы событий · " + (data.subscriptions[f.id] || []).length + "   Операции · " + f.tools.length)),
        icon("next", 16)), () => ctx.open(services[f.id] || "tools"), "record")))));
}

export function budget(ctx, a) {
  const p = a.policy;
  const limit = input("Без лимита", {type:"number", min:1, max:100, value:p.limit ?? ""});
  return form("Сохранить бюджет", async close => {
    const {id, at, ...policy} = p;
    await api("studio/policy/" + a.agent_def_id, {...policy, limit:limit.value ? Number(limit.value) : null});
    if (close()) { await ctx.reload(); toast("Бюджет сохранён"); }
  }, h("h3", {}, "Запросы к Брокеру"),
  box("tile stack", sub(a.model), h("h2", {}, String(a.used) + (p.limit ? " из " + p.limit : " за сегодня")),
    p.limit && h("progress", {value:a.used, max:p.limit})),
  label("Дневной бюджет запросов", limit, "Оставьте поле пустым для работы без лимита. Новый день начинается в полночь по UTC+7."),
  sub("Учитывается каждый вызов модели, включая повторный запрос после выполнения инструмента."),
  button("Расходы проекта", () => ctx.open("usage"), "text", "broker"));
}

export async function control(ctx, a) {
  const data = await api("department");
  const events = data.events.filter(e => e.agent === a.agent_def_id);
  return box("stack", h("h3", {}, "Последние решения"),
    ...events.slice(0, 8).map(e => box("tile stack", sub(stamp(e.at) + " · " + e.kind),
      h("b", {}, e.trace.at(-1)?.message || e.state), e.answer && box("note", e.answer))),
    !events.length && sub("В текущем журнале нет решений этого агента."),
    button("Все события", () => { ctx.dispatchFilter = ""; ctx.dispatchSource = ""; ctx.open("dispatch"); }, "plain","jobs"));
}

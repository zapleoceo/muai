/** Профили связаны руководителями, сессии — подключениями. Имена никогда не служат ключом объединения. */
import { overviewData } from "../js/store.js";
import { agentName, executorLabels } from "../js/ui.js";
import { registrationNode, sessionNode, weekChart } from "../js/views/executors.js";
import { editAgent } from "./agents.js";
import { editFlow } from "./flows.js";
import { box, button, empty, face, h, icon, input, select, span, sub } from "./ui.js";

function profileNode(ctx, agent) {
  const id = agent.agent_def_id;
  return h("button", {
    class: "ag-node", type: "button", "data-profile": id,
    "data-state": agent.active ? "enabled" : "draft", onclick: () => agent.local ? ctx.open("finance", "finance") : ctx.profile(agent),
  }, face(id), box("ag-name", h("b", {}, agent.name || agent.model),
    sub([agent.active ? "" : agent.local ? "Нет разрешённых источников" : "Черновик", agent.policy.role, agent.model].filter(Boolean).join(" · "))),
  icon("next", 14));
}

function branches(ctx, profiles) {
  const byId = new Map(profiles.map(a => [a.agent_def_id, a]));
  const children = new Map();
  const roots = [];
  for (const a of profiles) {
    const lead = a.policy.lead;
    if (!byId.has(lead)) roots.push(a);
    else {
      if (!children.has(lead)) children.set(lead, []);
      children.get(lead).push(a);
    }
  }
  const visited = new Set();
  function node(a) {
    const id = a.agent_def_id;
    if (visited.has(id)) return null;
    visited.add(id);
    const reports = (children.get(id) || []).map(node).filter(Boolean);
    return h("li", {}, profileNode(ctx, a), reports.length > 0 && h("ul", {}, ...reports));
  }
  const tree = roots.map(node);
  // Показать также старые профили с циклическими связями, без бесконечного обхода.
  for (const a of profiles) if (!visited.has(a.agent_def_id)) tree.push(node(a));
  return h("ul", { class: "ag-tree" }, ...tree);
}

function connections(ctx, sessions) {
  const groups = new Map();
  for (const e of sessions) {
    if (!groups.has(e.agent)) groups.set(e.agent, []);
    groups.get(e.agent).push(e);
  }
  return box("ag-groups", ...Array.from(groups, ([principal, members]) =>
    h("section", { class: "ag-group" },
      h("h3", {}, icon("links", 16), agentName(principal), span(String(members.length), "ag-count")),
      h("ul", { class: "ag-tree" }, ...members.map(e => h("li", {}, sessionNode(ctx, e, true)))))));
}

function registry(rows) {
  return h("section", { class: "stack" }, h("h2", {}, "Регистрации · " + rows.length),
    box("ag-grid", ...rows.map(registrationNode)));
}

function graph(ctx, profiles, sessions, registered) {
  const working = e => e.online || e.tasks.length || e.assigned?.length;
  const current = sessions.filter(working), past = sessions.filter(e => !working(e));
  return box("ag-graph",
    profiles.length > 0 && h("section", {}, h("h2", {}, "Связи агентов"), branches(ctx, profiles)),
    registered.length > 0 && registry(registered),
    sessions.length > 0 && h("section", {}, h("h2", {}, "Сессии по подключениям"),
      connections(ctx, current.length ? current : past),
      current.length > 0 && past.length > 0 && h("details", { class: "ag-week" },
        h("summary", {}, "Вне сети без задач · " + past.length), connections(ctx, past))));
}

function directory(ctx, profiles, sessions, registered) {
  const prefs = ctx.directory ||= {};
  const query = input("Найти исполнителя или задачу", { type: "search", "aria-label": "Поиск агентов", value: prefs.term || "" });
  const departments = [...new Set(profiles.map(a => a.policy.department).filter(Boolean))];
  const scope = select([["", "Все участники"], ["registry", "Регистрации"], ["office", "Сессии Офиса"], ["studio", "Профили Studio"],
    ...departments.map(d => ["dept:" + d, d])], prefs.scope || "");
  const filter = select([["", "Все статусы"], ["busy", "В работе"], ["online", "На связи"],
    ["offline", "Вне сети"], ["ready", "Готовы"], ["enrolling", "Ожидают пробы"],
    ["expired", "Проба устарела"], ["enabled", "Включены"], ["draft", "Черновики"]], prefs.filter || "");
  scope.setAttribute("aria-label", "Команда или отдел");
  filter.setAttribute("aria-label", "Статус участника");
  const results = box("ag-results");
  if (scope.selectedIndex < 0) scope.value = "";
  function paint() {
    const term = query.value.trim().toLowerCase();
    const matches = fields => fields.join(" ").toLowerCase().includes(term);
    const state = filter.value, group = scope.value;
    Object.assign(prefs, { term: query.value, scope: group, filter: state });
    const people = sessions.filter(e => (!group || group === "office") &&
      (!state || (state === "online" && e.online) || (state === "busy" && e.tasks.length) ||
        (state === "offline" && !e.online && !e.tasks.length)) &&
      matches([e.label, e.runtime, e.machine, ...[...e.tasks, ...(e.assigned || [])].flatMap(t => [t.title, t.task_id])]));
    const agents = profiles.filter(a => (!group || group === "studio" || group === "dept:" + a.policy.department) &&
      (!state || state === (a.active ? "enabled" : "draft")) &&
      matches([a.agent_def_id, a.name, a.model, a.zone, a.policy.role, a.policy.department]));
    const rows = registered.filter(r => (!group || group === "registry") && (!state || state === r.status) &&
      matches([r.label, r.principal, r.reference, r.account, r.machine, r.runtime,
        ...r.claimed_projects, ...r.verified_projects]));
    results.replaceChildren();
    if (rows.length) results.append(registry(rows));
    if (people.length) results.append(h("section", { class: "stack" }, h("h2", {}, "Активность Офиса"),
      box("ag-grid", ...people.map(e => sessionNode(ctx, e)))));
    if (agents.length) results.append(h("section", { class: "stack" }, h("h2", {}, "Профили Studio"),
      box("ag-grid", ...agents.map(a => profileNode(ctx, a)))));
    if (!results.childElementCount) results.append(empty("Нет совпадений"));
    const chart = weekChart(people);
    if (chart) results.append(chart);
  }
  filter.onchange = scope.onchange = query.oninput = paint;
  paint();
  return box("stack", box("ag-filters", box("find", icon("search", 16), query), scope, filter), results);
}

export async function teamMap(ctx, section) {
  const map = section === "department";
  const [office, studio, dispatch] = await Promise.allSettled([
    overviewData(), ctx.teamData(), map ? ctx.load("department") : null,
  ]);
  const profiles = [...(studio.value?.agents || []), ...(studio.value?.local_agents || [])];
  const sessions = executorLabels(office.value?.executors || []);
  const registered = office.value?.registrations || [];
  const warning = source => box("row between wrap ag-warning", source + " не отвечает. Данные недоступны.",
    button("Повторить", () => ctx.reload(), "text", "refresh"));
  const data = dispatch.value;
  const missing = data?.events.filter(e => e.state === "unmatched").length;
  const facts = [];
  if (office.value) facts.push("Регистрации · " + registered.length);
  if (office.value) facts.push("На связи · " + sessions.filter(e => e.online).length,
    "В работе · " + sessions.filter(e => e.tasks.length).length, "За 7 дней · " + sessions.length);
  if (studio.value) facts.push("Профили · " + profiles.length);
  return box("pad ag-team",
    box("row between wrap", h("h1", {}, map ? "Команда" : "Участники"),
      studio.value && box("row wrap", !map && profiles.length > 0 && button("Новый процесс", () => editFlow(ctx), "plain", "links"),
        button("Новый агент", () => editAgent(ctx), "primary", "plus"))),
    facts.length > 0 && box("ag-totals", ...facts.map(f => span(f)),
      missing > 0 && button("Без исполнителя · " + missing, () => {
        ctx.dispatchSource = ""; ctx.dispatchFilter = "unmatched"; ctx.dispatchOpen = null; ctx.open("dispatch");
      }, "text")),
    office.status === "rejected" && warning("Офис"),
    studio.status === "rejected" && warning("Studio"),
    dispatch.status === "rejected" && warning("Журнал"),
    !profiles.length && !sessions.length && !registered.length ? office.value && studio.value && empty("Участников пока нет. Создайте агента или подключите сессию Офиса.") :
      map ? graph(ctx, profiles, sessions, registered) : directory(ctx, profiles, sessions, registered));
}

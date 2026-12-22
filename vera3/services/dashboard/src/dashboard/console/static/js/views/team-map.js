/** Профили связаны руководителями, сессии — подключениями. Имена никогда не служат ключом объединения. */
import { overviewData } from "../store.js";
import { executorLabels } from "../ui.js";
import { registrationNode, sessionNode, weekChart } from "./executors.js";
import { activity } from "./activity.js";
import { ARCHIVE_DAYS, archived, utc } from "./agent-data.js";
import { memoryLink } from "./roles.js";
import { editAgent } from "./agents.js";
import { editFlow } from "./flows.js";
import { box, button, empty, face, h, icon, input, select, span, sub } from "../kit.js";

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

function registry(rows) {
  return h("section", { class: "stack" }, h("h2", {}, "Регистрации · " + rows.length),
    box("ag-grid", ...rows.map(registrationNode)));
}

function directory(ctx, profiles, sessions, everything, now) {
  const prefs = ctx.directory ||= {};
  const stale = everything.filter(r => archived(r.raw_label || r.label, r.last_seen_at, now));
  const archive = h("label", { class: "row check" }, h("input", { type: "checkbox", checked: !!ctx.showArchive,
    onchange: e => { ctx.showArchive = e.target.checked; paint(); } }),
  "Показать архив · " + stale.length + " (тестовые и без отметок дольше " + ARCHIVE_DAYS + " дней)");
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
      matches([e.label, e.session, e.runtime, e.machine, ...[...e.tasks, ...(e.assigned || [])].flatMap(t => [t.title, t.task_id])]));
    const agents = profiles.filter(a => (!group || group === "studio" || group === "dept:" + a.policy.department) &&
      (!state || state === (a.active ? "enabled" : "draft")) &&
      matches([a.agent_def_id, a.name, a.model, a.zone, a.policy.role, a.policy.department]));
    const registered = ctx.showArchive ? everything : everything.filter(r => !stale.includes(r));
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
  return box("stack", box("ag-filters", box("find", icon("search", 16), query), scope, filter),
    stale.length > 0 && archive, results);
}

export async function teamMap(ctx, section) {
  const list = section === "people";
  const [office, studio] = await Promise.allSettled([overviewData(), ctx.teamData()]);
  const profiles = studio.value?.agents || [];
  const sessions = executorLabels(office.value?.executors || []);
  const registered = office.value?.registrations || [];
  const warning = source => box("row between wrap ag-warning", source + " не отвечает. Данные недоступны.",
    button("Повторить", () => ctx.reload(), "text", "refresh"));
  const header = box("row between wrap", h("h1", {},
    list ? "Участники" : section === "department" ? "Команда" : "Отключились"),
    list ? studio.value && box("row wrap",
      profiles.length > 0 && button("Новый процесс", () => editFlow(ctx), "plain", "links"),
      button("Новый агент", () => editAgent(ctx), "primary", "plus")) : memoryLink(ctx));
  const page = box("pad ag-team", header,
    office.status === "rejected" && warning("Офис"),
    studio.status === "rejected" && warning("Studio"));
  if (list) {
    page.append(sub("Полный справочник, включая историю подключений. Активные исполнители показаны в команде."),
      directory(ctx, [...profiles, ...(studio.value?.local_agents || [])], sessions, registered,
        utc(office.value?.generated_at)));
  } else {
    if (office.value) page.append(activity(ctx, office.value, sessions, section === "disconnected"));
    // Локальная сверка доступна отдельно и не учитывается в числе живых сессий.
    const budget = studio.value?.local_agents?.find(a => a.agent_def_id === "office-budget" && a.active);
    if (section === "department" && budget) {
      page.append(h("button", { type: "button", class: "text", "data-profile": budget.agent_def_id,
        onclick: () => ctx.open("finance", "finance") }, icon("wallet"), "Бюджет · локальная сверка"));
    }
    const enabled = profiles.filter(a => a.active);
    if (section === "department" && enabled.length) {
      page.append(box("ag-graph", h("section", {}, h("h2", {}, "Включённые профили Studio"), branches(ctx, enabled))));
    }
  }
  return page;
}

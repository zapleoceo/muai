/** Профили связаны руководителями, сессии — подключениями. Имена никогда не служат ключом объединения. */
import { overviewData } from "../store.js";
import { executorLabels } from "../ui.js";
import { activity } from "./activity.js";
import { personalKeepers } from "./personal-keepers.js";
import { memoryLink } from "./roles.js";
import { box, button, face, h, icon, sub } from "../kit.js";

function profileNode(ctx, agent) {
  const id = agent.agent_def_id;
  return h("button", {
    class: "ag-node", type: "button", "data-profile": id,
    "data-state": "enabled", onclick: () => ctx.profile(agent),
  }, face(id), box("ag-name", h("b", {}, agent.name || agent.model),
    sub([agent.policy.role, agent.model].filter(Boolean).join(" · "))),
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

export async function teamMap(ctx, section) {
  const [office, studio] = await Promise.allSettled([overviewData(), ctx.teamData()]);
  const profiles = studio.value?.agents || [];
  const sessions = executorLabels(office.value?.executors || []);
  const warning = source => box("row between wrap ag-warning", source + " не отвечает. Данные недоступны.",
    button("Повторить", () => ctx.reload(), "text", "refresh"));
  const page = box("pad ag-team",
    box("row between wrap", h("h1", {}, section === "department" ? "Команда" : "Отключились"), memoryLink(ctx)),
    office.status === "rejected" && warning("Офис"),
    studio.status === "rejected" && warning("Studio"));
  if (office.value) page.append(activity(ctx, office.value, sessions, section === "disconnected"));
  if (section === "department") page.append(personalKeepers());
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
  return page;
}

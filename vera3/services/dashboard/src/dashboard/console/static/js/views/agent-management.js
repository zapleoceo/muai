/** Управление агентами внутри окна «Агенты». Редакторы монтируются только при раскрытии. */
import { style } from "../apps.js";
import { h } from "../dom.js";
import { button, icon, modal, sub, toast } from "../kit.js";
import { agentForm, rotateHubToken } from "./vera-hub-edit.js";
import { snifferChainState } from "./sniffer-overview.js";
import { inboxRulesEditor } from "./inbox-rules.js";

function editor(node, load) {
  if (!node || node.dataset.mounted) return;
  node.dataset.mounted = "1";
  node.textContent = "Загрузка…";
  load(node).catch(() => {
    delete node.dataset.mounted;
    node.replaceChildren(button("Повторить загрузку", () => editor(node, load), "plain"));
  });
}

export function queueEditor(name, saved, dispatcher = false) {
  const panel = h("div", {class:"ag-queue", "data-local":name});
  return h("details", {class:"ag-agent-queue", "data-key":"queue:" + name, ontoggle(event) {
    if (!event.currentTarget.open || !name) return;
    editor(panel, async root => {
      const [mod] = await Promise.all([import("./broker-queues.js"), style("broker-queues")]);
      if (root.isConnected) mod.brokerQueues(root, {fixedQueue:name, onQueueSaved:saved});
    });
  }}, h("summary", {class:"ag-node-head", role:"button"}, icon("broker", 18),
    h("span", {class:"ag-node-copy"}, h("strong", {}, dispatcher ? "Брокер" : "Настроить цепочку"),
      sub(name || "Цепочка не подтверждена")), icon("next", 14)),
    name === "agent.office" && sub("Общая цепочка диспетчера и Финансиста. Изменения применятся к обоим агентам."),
    panel);
}

export function dispatcherRules() {
  const title = "Промпт диспетчера";
  const action = button(title, () => modal(title, inboxRulesEditor("", {standalone:true})), "plain", "edit");
  action.dataset.dispatcherPrompt = "";
  return h("div", {class:"ag-rules"}, action);
}

function rulePanel(id) {
  return h("div", {class:"ag-rules", "data-local":"rules:" + id}, inboxRulesEditor(id));
}

function hubActions(hub, reload) {
  return h("div", {class:"toolbar", "data-key":JSON.stringify([hub.id, hub.enabled, hub.allow, hub.token_prefix])},
    button("Права и подключение", () => agentForm(hub, reload), "plain"),
    button("Новый токен", () => rotateHubToken(hub, reload), "plain"));
}

function agentCard(id, title, detail, children, mount) {
  return h("details", {class:"ag-node ag-managed", "data-key":id, ontoggle(event) {
    if (mount && event.currentTarget.open) editor(event.currentTarget.querySelector(".sniffer-inline"), mount);
  }}, h("summary", {class:"ag-node-head", role:"button"}, h("span", {class:"ag-route-icon"}, icon("team", 18)),
    h("span", {class:"ag-node-copy"}, h("strong", {}, title), sub(detail)), icon("next", 14)),
    h("div", {class:"ag-node-body"}, ...children));
}

export function connectedAgents(data, ctx, reload, saved, mounted, finance, registry) {
  const hubs = new Map((data.hubs || []).map(a => [a.name, a]));
  const system = [...(data.managed || [])];
  if (!system.some(a => a.id === "sniffer")) {
    system.push({id:"sniffer", name:"SnifferBot", queue_name:"agent.sniffer"});
  }
  // The service card predates the broker registry and keeps its existing deep link.
  const promptId = a => a.id === "session-parser" && !a.project ? "claude-session" : a.id;
  const existing = new Set(["vera:dispatcher", ...system.map(a => (a.id === "sniffer" ? "sniffer:" : "vera:") + promptId(a))]);
  for (const row of registry.entries()) {
    if (!existing.has(row.project + ":" + row.id)) {
      system.push({id:row.id, project:row.project, name:row.name, description:row.workflow, queue_name:row.queue});
    }
  }
  const cards = system.map(a => {
    const hub = hubs.get(a.hub_name);
    if (hub) hubs.delete(a.hub_name);
    const project = a.project || (a.id === "sniffer" ? "sniffer" : "vera");
    const sniffer = project === "sniffer" && a.id === "sniffer";
    const chain = data.sniffer;
    const detail = [sniffer ? snifferChainState(chain) : a.description,
      a.enabled === true ? "Включён" : a.enabled === false ? "Выключен" : null, a.queue_name];
    if (sniffer && chain.last_served_model) detail.push("Модель ответа · " + chain.last_served_model);
    if (sniffer && chain.jobs_24h != null) detail.push("Заданий за сутки · " + chain.jobs_24h);
    const identity = a.project ? project + ":" + a.id : a.id;
    const card = agentCard("managed:" + identity, a.name, [project, ...detail].filter(Boolean).join(" · "), [
      registry.editor(project, promptId(a)),
      sniffer && h("div", {class:"sniffer-inline", "data-local":"sniffer"}),
      project === "vera" && a.id === "finance" && finance,
      project === "vera" && a.id === "finance" && rulePanel(a.id),
      hub && hubActions(hub, reload),
      a.queue_name && queueEditor(a.queue_name, saved),
    ], sniffer && (async root => {
      const [mod] = await Promise.all([import("./sniffer.js"), style("sniffer")]);
      if (!root.isConnected) return;
      const view = mod.snifferSettings(root, ctx);
      mounted.set(root, view);
    }));
    card.hidden = !registry.visible(project);
    return card;
  });
  for (const a of data.profiles || []) {
    const prompt = a.persona?.trim();
    cards.push(agentCard("profile:" + a.agent_def_id, a.name,
      [a.active ? "Включён" : "Черновик", a.zone, a.model].filter(Boolean).join(" · "), [
        rulePanel(a.agent_def_id),
        prompt && h("section", {class:"stack", "data-key":"prompt:" + a.version},
          h("h3", {}, "Промпт агента"), h("p", {class:"note"}, prompt.length > 400 ? prompt.slice(0, 397) + "…" : prompt)),
        h("div", {class:"toolbar", "data-key":JSON.stringify([a.version, a.policy?.rev])},
          button("Изменить агента", () => edit(a), "plain"),
          button("Права и связи", () => ctx.studio.profile(a, "settings"), "plain"),
          button("Профиль и инструменты", () => ctx.studio.profile(a), "plain")),
      ]));
  }
  for (const a of hubs.values()) {
    const scope = a.allow?.includes("*") ? "Все подключения" : a.allow?.join(", ") || "Нет подключений";
    cards.push(agentCard("hub:" + a.id, a.name, [a.enabled ? "Включён" : "Выключен", "Хаб", scope].join(" · "),
      [hubActions(a, reload)]));
  }
  async function edit(a) {
    try {
      const [mod] = await Promise.all([import("./agents.js"), style("agents")]);
      mod.editAgent(ctx.studio, a, {stayInList:Boolean(a)});
    } catch (error) { toast(error.message); }
  }
  return h("section", {class:"ag-people ag-connected", "aria-label":"Подключённые агенты"},
    h("div", {class:"row between wrap"}, h("h2", {}, "Подключённые агенты"),
      ctx.studio && button("Создать агента", () => edit(), "plain"),
      data.hubs && button("Добавить агента Хаба", () => agentForm(null, reload), "plain")),
    registry.controls(),
    registry.visible("vera") && registry.entries().some(a => a.project === "vera" && a.id === "dispatcher") &&
      button("К системному шаблону диспетчера", event => {
        const field = event.currentTarget.closest(".ag-screen").querySelector('[data-key="prompt:vera:dispatcher"] textarea');
        const group = field?.closest("details");
        if (group) group.open = true;
        field?.focus();
      }, "text"),
    !data.hubs && sub("Не удалось обновить подключения Хаба"),
    !data.profiles && sub("Не удалось обновить список сотрудников"),
    ...cards.map(card => {
      if (!card.dataset.key.startsWith("managed:")) card.hidden = !registry.visible("vera");
      return card;
    }));
}

import { policyDetails } from "./studio-policies.js";
/** Управление агентами внутри окна «Агенты». Редакторы монтируются только при раскрытии. */
import { fullPersona } from "./agent-fields.js";
import { arrive, reloadPage } from "../apps.js";
import { h } from "../dom.js";
import { button, icon, modal, loadFailed, sub, toast } from "../kit.js";
import { agentForm, rotateHubToken } from "./vera-hub-edit.js";
import { snifferChainState } from "./sniffer-overview.js";
import { chainTitle } from "./broker-labels.js";
import { inboxRulesEditor } from "./inbox-rules.js";

function editor(node, load) {
  if (!node || node.dataset.mounted) return;
  node.dataset.mounted = "1";
  node.textContent = "Загрузка…";
  load(node).catch((error) => {
    node.replaceChildren(reloadPage(error));
  });
}

export function queueEditor(name, saved, dispatcher = false) {
  const panel = h("div", {class:"ag-queue", "data-local":name});
  return h("details", {class:"ag-agent-queue", "data-key":"queue:" + name, ontoggle(event) {
    if (!event.currentTarget.open || !name) return;
    editor(panel, async root => {
      const mod = await arrive(import("./broker-queues.js"), "broker-queues");
      if (root.isConnected) mod.brokerQueues(root, {fixedQueue:name, onQueueSaved:saved});
    });
  }}, h("summary", {class:"ag-node-head", role:"button"}, icon("broker", 18),
    h("span", {class:"ag-node-copy"}, h("strong", {}, dispatcher ? "Брокер" : "Настроить цепочку"),
      sub(name ? chainTitle(name) : "Цепочка не подтверждена")), icon("next", 14)),
    name === "agent.office" && sub("Общая цепочка диспетчера и Финансиста. Изменения применятся к обоим агентам."),
    panel);
}

export function dispatcherRules() {
  const title = "Правила диспетчера";
  const action = button(title, () => modal(title, inboxRulesEditor("", {standalone:true})), "plain", "edit");
  action.dataset.dispatcherPrompt = "";
  return h("div", {class:"ag-rules"}, action);
}

function rulePanel(id) {
  return h("div", {class:"ag-rules", "data-local":"rules:" + id}, inboxRulesEditor(id));
}

function hubActions(hub, reload, open) {
  return h("section", {class:"stack", "data-key":"hub-access:"+hub.id},
    h("h3", {}, "Доступы и коннекторы Хаба"),
    hub.allow?.length ? h("ul", {class:"bare"}, ...hub.allow.map(scope=>
      h("li", {"data-key":scope}, scope === "*" ? "Все подключения" : scope)))
      : sub("Список разрешений пуст"),
    h("div", {class:"toolbar", "data-key":JSON.stringify([hub.id, hub.enabled, hub.allow, hub.token_prefix])},
      button("Доступ к коннекторам", () => open("agent-access", {key:"client:" + hub.id}), "plain"),
      button("Имя и включение", () => agentForm(hub, reload), "plain"),
      button("Новый токен", () => rotateHubToken(hub, reload), "plain")));
}

function agentCard(id, title, detail, children, mount) {
  return h("details", {class:"ag-node ag-managed", "data-key":id, ontoggle(event) {
    if (mount && event.currentTarget.open) editor(event.currentTarget.querySelector(".sniffer-inline"), mount);
  }}, h("summary", {class:"ag-node-head", role:"button"}, h("span", {class:"ag-route-icon"}, icon("team", 18)),
    h("span", {class:"ag-node-copy"}, h("strong", {}, title), sub(detail)), icon("next", 14)),
    h("div", {class:"ag-node-body"}, ...children));
}

// Сбой загрузки кода или стилей разбирает loadFailed; ошибки самого действия показываются как есть.
async function studio(path, action) {
  let mod;
  try {
    mod = await arrive(import(path), "agents");
  } catch { loadFailed(); return; }
  try {
    action(mod);
  } catch (error) { toast(error.message); }
}

const edit = (ctx,a) => studio("./agents.js", mod => mod.editAgent(ctx.studio,a,{stayInList:Boolean(a)}));

export function createActions(data,ctx,reload) {
  return h("details",{class:"ag-create","data-key":"create"}, h("summary", {}, "Добавить"),h("div",{class:"ag-options"},
      ctx.studio && button("Создать агента", () => edit(ctx), "plain"),
      ctx.studio && data.profiles?.length > 0 && button("Новый процесс",
        () => studio("./flows.js", mod => mod.editFlow(ctx.studio)), "plain"),
      data.hubs && button("Добавить агента Хаба", () => agentForm(null, name => { reload(); ctx.open("agent-access", {name}); }), "plain")));
}

export function connectedAgents(data, ctx, reload, saved, mounted, finance, registry) {
  const hubs = new Map((data.hubs || []).map(a => [a.name, a]));
  const promptId = a => a.id === "session-parser" && !a.project ? "claude-session" : a.id;
  const cards = data.managed.map(a => {
    const hub = hubs.get(a.hub_name);
    if (hub) hubs.delete(a.hub_name);
    const project = a.project || (a.id === "sniffer" ? "sniffer" : "vera");
    const sniffer = project === "sniffer" && a.id === "sniffer";
    const chain = data.sniffer;
    const detail = [sniffer ? snifferChainState(chain) : a.description,
      a.enabled === true ? "Включён" : a.enabled === false ? "Выключен" : null, a.queue_name && chainTitle(a.queue_name)];
    if (sniffer && chain.last_served_model) detail.push("Модель ответа · " + chain.last_served_model);
    if (sniffer && chain.jobs_24h != null) detail.push("Заданий за сутки · " + chain.jobs_24h);
    const identity = a.project ? project + ":" + a.id : a.id;
    const card = agentCard("managed:" + identity, a.name, [project, ...detail].filter(Boolean).join(" · "), [
      registry.editor(project, promptId(a)),
      sniffer && h("div", {class:"sniffer-inline", "data-local":"sniffer"}),
      project === "vera" && a.id === "finance" && finance,
      project === "vera" && a.id === "finance" && rulePanel(a.id),
      hub && hubActions(hub, reload, ctx.open),
      a.queue_name && queueEditor(a.queue_name, saved),
    ], sniffer && (async root => {
      const mod = await arrive(import("./sniffer.js"), "sniffer");
      if (!root.isConnected) return;
      const view = mod.snifferSettings(root, ctx);
      mounted.set(root, view);
    }));
    card.hidden = !registry.visible(project);
    return card;
  });
  for (const a of data.profiles || []) {
    const prompt = fullPersona(a).trim();
    cards.push(agentCard("profile:" + a.agent_def_id, a.name,
      [a.active ? "Включён" : "Черновик", a.zone, a.model].filter(Boolean).join(" · "), [
        rulePanel(a.agent_def_id),
        policyDetails(ctx.studio,a),
        prompt && h("section", {class:"stack", "data-key":"prompt:" + a.version},
          h("h3", {}, "Промпт агента"), h("p", {class:"note"}, prompt)),
        h("div", {class:"toolbar", "data-key":JSON.stringify([a.version, a.policy?.rev])},
          a.active && button("Дать задание", () => studio("./agents.js", mod => mod.run(ctx.studio, a)), "plain"),
          button("Изменить агента", () => edit(ctx,a), "plain"),
          button("Права и связи", () => ctx.studio.profile(a, "settings"), "plain"),
          button("Профиль и инструменты", () => ctx.studio.profile(a), "plain")),
      ]));
  }
  for (const a of hubs.values()) {
    const scope = a.allow?.includes("*") ? "Все подключения" : a.allow?.join(", ") || "Нет подключений";
    cards.push(agentCard("hub:" + a.id, a.name, [a.enabled ? "Включён" : "Выключен", "Хаб", scope].join(" · "),
      [hubActions(a, reload, ctx.open)]));
  }
  return h("section", {class:"ag-people ag-connected", "aria-label":"Подключённые агенты"},
    registry.controls(),
    !data.roles?.length && registry.visible("vera") && registry.entries().some(a => a.project === "vera" && a.id === "dispatcher") &&
      button("К системному шаблону диспетчера", event => {
        const field = event.currentTarget.closest(".ag-screen").querySelector('[data-key="prompt:vera:dispatcher"] textarea');
        const group = field?.closest("details");
        if (group) group.open = true;
        field?.focus();
      }, "text"),
    !data.hubs && sub(data.hubs === undefined ? "Загружаем подключения Хаба…" : "Не удалось обновить подключения Хаба"),
    !data.profiles && sub(data.profiles === undefined ? "Загружаем список сотрудников…" : "Не удалось обновить список сотрудников"),
    ...cards.map(card => {
      if (!card.dataset.key.startsWith("managed:")) card.hidden = !registry.visible("vera");
      return card;
    }));
}

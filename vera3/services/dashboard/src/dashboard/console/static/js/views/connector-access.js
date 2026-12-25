/** Вкладка «Доступ агентов»: внешние клиенты хаба и внутренние агенты в одном списке.
 * Открытие экрана прав не меняет. Каждое нажатие — одно изменение, после него список читается заново. */
import { api as officeApi } from "../api.js";
import { api, box, button, h, sub, toast } from "../kit.js";
import { invalidate } from "../store.js";
import { agentForm, rotateHubToken } from "./vera-hub-edit.js";

const STATES = { ok: "На связи", down: "Недоступен", pending: "Идёт проверка", off: "Выключен",
  no_secret: "Нет подключения", needs_setup: "Нужна настройка" };
const GRANTABLE = new Set(["ok", "down", "pending"]);
const GROUPS = [["hub:", "Внешние агенты (хаб MCP)"], ["role:", "Должности"], ["persona:", "Профили Студии"],
  ["tool:vera:", "Инструменты Веры"], ["tool:sniffer:", "SnifferBot"], ["", "Другие"]];

const groupOf = id => GROUPS.find(([prefix]) => id.startsWith(prefix))[1];
const project = id => id.split("/")[0];

/** Внешний агент: право на сервер `проект/сервер` или на весь проект `проект`. */
export function hubGrant(allow, connector) {
  if (allow.includes(connector)) return "direct";
  if (allow.includes(project(connector))) return "project";
  return null;
}

/** Новый список прав внешнего агента после одного изменения. Право на весь проект здесь не трогается. */
export function hubAllowAfter(allow, connector, grant) {
  const rest = allow.filter(entry => entry !== connector);
  return grant ? [...rest, connector] : rest;
}

/** Общий справочник: агенты обоих видов и коннекторы хаба с их состоянием. */
export function accessModel(admin, internal) {
  const servers = new Map();
  for (const u of admin?.upstreams || []) {
    if (u.personal_hub === false) continue;
    const id = `${u.project}/${u.slug}`;
    servers.set(id, { id, title: u.title || u.slug, enabled: u.enabled, state: u.state, inner: null });
  }
  for (const c of internal?.connectors || []) {
    if (c.id.startsWith("source:")) continue;
    const known = servers.get(c.id);
    if (known) known.inner = c;
    else servers.set(c.id, { id: c.id, title: c.title, enabled: c.enabled, state: c.state, inner: c });
  }
  const agents = [
    ...(admin?.agents || []).map(a => ({ id: "hub:" + a.id, kind: "hub", label: a.name, enabled: a.enabled,
      allow: [...(a.allow || [])], record: a })),
    ...(internal?.subjects || []).filter(s => Array.isArray(s.allow) && Number.isSafeInteger(s.rev))
      .map(s => ({ id: s.id, kind: "inner", label: s.label || s.id, enabled: true, allow: s.allow, record: s })),
  ];
  return { servers: [...servers.values()], agents };
}

/** Что видно владельцу по паре «агент — коннектор» и какое действие доступно. */
export function accessCell(agent, server) {
  if (agent.kind === "hub") {
    const how = hubGrant(agent.allow, server.id);
    if (how === "project") return { allowed: true, source: "Весь проект " + project(server.id), action: null };
    if (how) return { allowed: true, source: "Напрямую", action: "revoke" };
    const ready = server.enabled === true && GRANTABLE.has(server.state);
    return { allowed: false, source: "Нет доступа", action: ready ? "grant" : null };
  }
  const subject = agent.record, inner = server.inner;
  if (!inner) return { allowed: false, source: "Не для внутренних агентов", action: null };
  if (subject.allow.includes(server.id)) {
    const direct = subject.direct?.includes(server.id), inherited = subject.inherited?.includes(server.id);
    const source = direct && inherited ? "Напрямую и по должности" : inherited ? "По должности" : "Напрямую";
    return { allowed: true, source, action: "revoke" };
  }
  const ready = inner.enabled === true && GRANTABLE.has(inner.state);
  return { allowed: false, source: "Нет доступа", action: ready ? "grant" : null, reason: inner.reason };
}

const stateOf = server => STATES[!server.enabled && server.state !== "needs_setup" ? "off" : server.state] || "Нет данных";

export function connectorAccessView(root, ctx) {
  const view = { mode: ctx.params?.connector ? "connector" : "agent", agent: ctx.params?.agent || "",
    connector: ctx.params?.connector || "", busy: false, notice: null };
  let model = null, failure = "", sequence = 0;

  async function load() {
    const current = ++sequence;
    root.setAttribute("aria-busy", "true");
    try {
      const [admin, internal] = await Promise.all([api("vera/hub/admin"),
        officeApi.agentConnectors(AbortSignal.timeout(13000)).catch(() => null)]);
      if (current !== sequence) return;
      model = accessModel(admin, internal);
      failure = internal ? "" : "Права внутренних агентов не получены. Обновите раздел.";
    } catch (error) {
      if (current !== sequence) return;
      model = null;
      failure = error.message || "Не удалось получить права.";
    } finally {
      if (current === sequence) {
        root.removeAttribute("aria-busy");
        render();
      }
    }
  }

  async function writeHub(agent, server, grant) {
    const fresh = await api("vera/hub/admin");
    const stored = fresh.agents.find(a => a.id === agent.record.id);
    if (!stored) throw new Error("Агент не найден");
    const allow = hubAllowAfter([...(stored.allow || [])], server.id, grant);
    await api("vera/hub/agent", { id: stored.id, enabled: stored.enabled, allow });
  }

  async function writeInner(agent, server, grant) {
    const result = await officeApi.setAgentConnector({ subject_id: agent.id, connector_id: server.id, grant,
      expected_rev: agent.record.rev });
    if (result?.subject?.allow?.includes(server.id) !== grant) throw new Error();
  }

  async function change(agent, server, grant) {
    if (view.busy) return;
    view.busy = true;
    view.notice = null;
    render();
    const what = `${agent.label} · ${server.title}`;
    try {
      await (agent.kind === "hub" ? writeHub : writeInner)(agent, server, grant);
      view.notice = { text: (grant ? "Доступ выдан: " : "Доступ отозван: ") + what, tone: "status" };
    } catch (error) {
      view.notice = { tone: "alert", text: error.status === 409
        ? "Права уже изменились. Сверьте доступ перед повтором."
        : "Изменение не подтверждено. Проверьте доступ: " + what };
    } finally {
      view.busy = false;
      invalidate();
      await load();
    }
  }

  function actionButton(agent, server, cell, label) {
    if (!cell.action) return null;
    const grant = cell.action === "grant";
    const text = grant ? "Разрешить" : "Отозвать";
    return h("button", { type: "button", class: grant ? "primary" : "plain", disabled: view.busy,
      "aria-label": `${text} · ${label}`, onclick: () => change(agent, server, grant) }, text);
  }

  function line(agent, server, label, detail) {
    const cell = accessCell(agent, server);
    return h("li", { "data-key": agent.id + "|" + server.id, "data-allowed": String(cell.allowed) },
      box("row between wrap", box("copy", h("b", {}, label),
        sub([cell.source, detail].filter(Boolean).join(" · ")),
        !cell.allowed && cell.reason && sub(cell.reason)),
      actionButton(agent, server, cell, label)));
  }

  function agentPicker() {
    const pick = h("select", { "aria-label": "Агент", onchange: () => { view.agent = pick.value; render(); } },
      h("option", { value: "", disabled: true }, "Выберите агента"),
      ...GROUPS.map(([, title]) => {
        const members = model.agents.filter(a => groupOf(a.id) === title);
        return members.length > 0 && h("optgroup", { label: title },
          ...members.map(a => h("option", { value: a.id }, a.label + (a.enabled ? "" : " · выключен"))));
      }).filter(Boolean));
    pick.value = model.agents.some(a => a.id === view.agent) ? view.agent : "";
    return pick;
  }

  function connectorPicker() {
    const pick = h("select", { "aria-label": "Коннектор", onchange: () => { view.connector = pick.value; render(); } },
      h("option", { value: "", disabled: true }, "Выберите коннектор"),
      ...model.servers.map(s => h("option", { value: s.id }, `${s.title} · ${stateOf(s)}`)));
    pick.value = model.servers.some(s => s.id === view.connector) ? view.connector : "";
    return pick;
  }

  function byAgent() {
    const agent = model.agents.find(a => a.id === view.agent);
    if (!agent) return sub("Выберите агента, чтобы увидеть и изменить его коннекторы.");
    const known = new Set(model.servers.map(s => s.id));
    const rows = [...model.servers].sort((a, b) =>
      Number(accessCell(agent, b).allowed) - Number(accessCell(agent, a).allowed));
    const extra = agent.kind === "hub"
      ? agent.allow.filter(entry => !known.has(entry) && !model.servers.some(s => project(s.id) === entry)) : [];
    const wide = agent.kind === "hub" ? agent.allow.filter(entry => !entry.includes("/") && !extra.includes(entry)) : [];
    return box("stack",
      box("row between wrap", h("h2", {}, agent.label),
        agent.kind === "hub" && box("toolbar",
          button("Настройки агента", () => agentForm(agent.record, load), "plain"),
          button("Новый токен", () => rotateHubToken(agent.record, load), "plain"))),
      sub(agent.kind === "hub"
        ? `Внешний клиент хаба MCP · ${agent.enabled ? "включён" : "выключен"} · токен ${agent.record.token_prefix || ""}…`
        : agent.id.startsWith("role:") ? "Доступ для всех инструментов должности, кроме явных исключений."
          : "Внутренний агент Веры."),
      wide.length > 0 && sub("Доступ ко всему проекту: " + wide.join(", ") +
        ". Такие права меняются в настройках агента."),
      extra.length > 0 && sub("Права вне личного хаба: " + extra.join(", ") + ". Они сохраняются без изменений."),
      h("ul", { class: "rows" }, ...rows.map(s => line(agent, s, s.title, stateOf(s)))),
      !rows.length && sub("Коннекторов нет"));
  }

  function byConnector() {
    const server = model.servers.find(s => s.id === view.connector);
    if (!server) return sub("Выберите коннектор, чтобы увидеть, у кого он есть.");
    const holders = model.agents.filter(a => accessCell(a, server).allowed);
    const rows = [...model.agents].sort((a, b) =>
      Number(accessCell(b, server).allowed) - Number(accessCell(a, server).allowed));
    return box("stack",
      box("row between wrap", h("h2", {}, server.title), sub(`${server.id} · ${stateOf(server)}`)),
      sub(holders.length ? "Доступ есть у " + holders.length + ": " + holders.map(a => a.label).join(", ")
        : "Ни у одного агента нет доступа."),
      !(server.enabled && GRANTABLE.has(server.state)) &&
        box("row wrap", sub("Чтобы выдать доступ, сначала включите и настройте коннектор."),
          button("Подключения", () => ctx.open("connectors", { key: "hub" }), "plain")),
      h("ul", { class: "rows" }, ...rows.map(a => line(a, server, a.label, groupOf(a.id)))));
  }

  function render() {
    const modes = box("connector-line connector-filters", ...[["agent", "По агенту"], ["connector", "По коннектору"]]
      .map(([id, label]) => {
        const b = button(label, () => { view.mode = id; render(); });
        b.setAttribute("aria-pressed", String(view.mode === id));
        return b;
      }));
    modes.setAttribute("role", "group");
    modes.setAttribute("aria-label", "Как выбрать");
    const heading = box("connector-line", h("h1", {}, "Доступ агентов"),
      box("connector-line", button("Добавить внешнего агента", () => agentForm(null, load), "plain"),
        button("Обновить", () => load(), "plain")));
    const notice = view.notice && h("p", { role: view.notice.tone, class: view.notice.tone === "alert" ? "error" : "connector-notice" },
      view.notice.text);
    if (!model) {
      root.replaceChildren(h("div", { class: "connector-page" }, heading, notice,
        failure ? h("p", { class: "error", role: "alert" }, failure) : sub("Проверяем доступ…")));
      return;
    }
    root.replaceChildren(h("div", { class: "connector-page connector-access" }, heading,
      sub("Выдача доступа не открывает переписку и не передаёт ключи. Отзыв действует сразу."),
      notice, failure && h("p", { class: "error", role: "alert" }, failure),
      box("connector-tools", modes, view.mode === "agent" ? agentPicker() : connectorPicker()),
      view.mode === "agent" ? byAgent() : byConnector()));
  }

  root.replaceChildren(sub("Проверяем доступ…"));
  load().catch(error => toast(error.message));
  return {
    refresh: ({ keepInput = false } = {}) => keepInput ? undefined : load(),
    aim(params) {
      if (params?.agent) { view.mode = "agent"; view.agent = params.agent; }
      if (params?.connector) { view.mode = "connector"; view.connector = params.connector; }
      return load();
    },
  };
}

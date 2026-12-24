/** Маршрутизация Офиса и паспорта исполнителей. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, parseUtc, when } from "../format.js";
import { icon } from "../kit.js";
import { patchChildren } from "../patch.js";
import { avatar, ownFace } from "../portraits.js";
import { confirmedExecutors, connectedSession, linkedExecutors } from "../shell/accounts.js";
import { invalidate, overviewData } from "../store.js";
import { actorName } from "../ui.js";
import { liveView } from "../view.js";
import { agentDirectory } from "./agent-directory.js";
import { assignedTasks, facts, recordHeading, recordPanel, registrationDetails, searchButton } from "./agent-record.js";
import { identity, profileId, registeredId } from "./agents-participants.js";
import { promptRegistry } from "./agent-prompts.js";
import { staffRegistry } from "./agent-roles.js";
import { connectorAccess } from "./agent-connectors.js";
import { accountView, missingLine } from "./agent-accounts.js";
import { groupPassport, mapData, revealSettings, settingsPanel, systemPassport, staffHeading } from "./agents-settings.js";
import { agentMap } from "./agents-map.js";
import { presenceClock, presenceDeadline } from "./agent-presence.js";
import { chainTitle } from "./broker-labels.js";
import { connectedAgents, dispatcherRules, queueEditor } from "./agent-management.js";

const POLL_MS = 15000;
const CHAIN_TTL_MS = 60000;
const MODE = { legacy:"Прежний разбор", live:"Рабочий режим", shadow:"Теневой расчёт", off:"Выключен",
  paused:"На паузе", fallback:"Резервный разбор" };
const STATUS = {
  ready: "Готов", busy: "Занят", sleeping: "Приостановлен", quota: "Пауза по квоте", offline: "Вне сети",
  enrolling: "Ожидает пробы", expired: "Проба устарела", reconnect: "Нужна повторная регистрация",
  instance_only: "Только в комнате", disabled: "Отключён", stale: "Отчёт устарел",
};
const SOURCE = { get_usage: "Использовано по данным подписки", mixed: "Разные источники лимитов", broker_spend: "Использовано по замеру Брокера", unknown: "источник неизвестен",
  broker_unread: "Лимиты неизвестны: Брокер ещё не получил свежий замер", broker_no_data: "Лимиты неизвестны: провайдер не сообщил ни одного окна",
  broker_login: "Лимиты неизвестны: вход в подписку на сервере не подтверждён" };
const ROUTE_PROBLEM = {
  queues_off: "Очереди Брокера выключены",
  queue_inactive: "У очереди нет активной версии",
  subscription_required: "В очереди нет подписочного маршрута",
  subscription_project_not_allowed: "Проекту пока недоступна подписка",
  subscription_not_configured: "Подписочный маршрут не настроен",
  project_denied: "Брокер отказал проекту в доступе к маршруту",
  preflight_unavailable: "Проверка маршрута Брокера недоступна",
  queue_unready: "Готовность маршрута не подтверждена",
  queue_disabled: "Автоматический разбор Входящих выключен",
  dispatcher_pulse_lost: "Серверный диспетчер не отвечает, работает запасной разбор",
};

const age = (iso, now) => (iso ? Math.max(0, (now - parseUtc(iso)) / 1000) : null);
const ago = (iso, now) => (iso ? duration(age(iso, now)) + " назад" : "нет отчёта");

export function counters(c) {
  const cell = (n, label) => h("span", { class: "ag-count" }, h("strong", {}, String(n)), " ", label);
  return h("p", { class: "ag-counters", "data-key": "counters" },
    cell(c.alive, "на связи"), cell(c.busy, "за работой"), cell(c.unassigned_cards, "без исполнителя"));
}

function brokerChain(queues, name) {
  if (!Array.isArray(queues)) return null;
  const route = queues.find(q => q.name === name);
  if (!route || route.active_version == null || !Array.isArray(route.versions)) return null;
  const active = route.versions.find(v => v.version === route.active_version);
  if (!Array.isArray(active?.steps)) return null;
  return active.steps.filter(s => typeof s?.provider === "string").map(s =>
    [s.provider, s.model, s.tier === "free" ? "free" : s.tier === "paid" ? "paid" : ""].filter(Boolean).join(" · "));
}

// Модель ступени — это запрос. Ответившей считается только подтверждённая провайдером.
// Имя с поставщиком и без него — одна модель; у двух полных имён сверяется и поставщик.
function sameModel(asked, served) {
  const a = asked.toLowerCase(), b = served.toLowerCase();
  return a === b || a.endsWith("/" + b) || b.endsWith("/" + a);
}
function modelEvidence(d, time = "") {
  if (!d.model_served) {
    return d.model ? ["Запрошенная модель", `${d.model}${time} · провайдер не подтвердил модель ответа`] : null;
  }
  const asked = d.model && !sameModel(d.model, d.model_served) ? ` · запрошена ${d.model}` : "";
  return ["Модель ответа", d.model_served + time + asked];
}

export function dispatcherCard(d, now, chain = null) {
  const state = d.alive === true ? "Связь подтверждена" : d.alive === false ? "Пульс не подтверждён" : "Пульса нет";
  const title = d.name || "Диспетчер";
  const summary = h(d.available ? "summary" : "div", { class: "ag-node-head" }, avatar("dispatcher"),
    h("span", { class: "ag-node-copy" }, h("strong", {}, title),
      h("small", {}, MODE[d.mode] || "Режим неизвестен"),
      h("small", { class: "ag-state", "data-alive": String(d.alive) },
        d.available ? state : "Источник данных недоступен")), d.available && icon("next", 14));
  if (!d.available) return h("div", { class: "ag-dispatcher ag-node", "data-key": "dispatcher" }, summary);
  const activity = d.pulse_source === "inbox_attempts" ? "последняя попытка" : "последняя проверка";
  const miss = Object.entries(d.misses).map(([k, n]) => `${k}: ${n}`).join(", ");
  const modelAt = d.model_served ? d.last_result_at : d.model_at;
  const time = modelAt ? ` · ${when(modelAt)}` : "";
  const evidence = facts([
    ["Настроенный режим", MODE[d.requested_mode] || "Не подтверждён"],
    ["Рабочий режим", MODE[d.mode] || "Не определён"],
    ["Где запущен", d.host || "Не подтверждено"],
    ["Пульс", d.pulse_at ? `${activity} ${ago(d.pulse_at, now)}` : "Нет отметки"],
    ["Связь с Room", d.room_status === "ready" ? "Запись карточки подтверждена" : "Нет подтверждённой записи"],
    modelEvidence(d, time) || ["Модель ответа", "Для последнего решения модель не подтверждена"],
    ["Последнее решение", d.last_result_at ? when(d.last_result_at) : "Нет отметки"],
    ["Очередь", d.queue_name ? `${chainTitle(d.queue_name)} · ждут обработки ${d.queue}` : `Ждут обработки ${d.queue}`],
    ["Цепочка Брокера", chain?.length ? h("ol", {class:"ag-chain"}, ...chain.map(step => h("li", {}, step)))
      : "Активная версия не подтверждена"],
    [`SLA за ${d.window_h} ч`, d.share_pct == null ? "Нет решений для расчёта"
      : `${d.share_pct}% за ${d.target_s} с (${d.within} из ${d.total})`],
    ["Время решения", d.p50_s == null ? "Нет данных" : `медиана ${duration(d.p50_s)} · 90% до ${duration(d.p90_s)}`],
    ["Срывы по причинам", miss || "Нет"],
    ...(d.shadow_at ? [["Последний теневой расчёт", when(d.shadow_at)]] : []),
    ...(d.runtime_error ? [["Сбой проверки", ROUTE_PROBLEM[d.runtime_error] || d.runtime_error]] : []),
  ]);
  const errors = d.errors.length ? h("ul", { class: "bare" }, ...d.errors.map(e => h("li", {},
      `${when(e.at)} · ${e.queue ? chainTitle(e.queue) : "—"} · ${e.provider || "—"}/${e.model || "—"} · ${e.error_kind || "ошибка"}`)))
      : null;
  return h("details", { class: "ag-dispatcher ag-node", "data-key": "dispatcher", "data-mode": d.mode },
    summary, h("div", { class: "ag-node-body" }, evidence, errors));
}

const BACKLOG_WHY = {new:"ещё не разбирались", error:"повтор после сбоя", retry_later:"пауза после сбоев", changed:"изменились данные",
  explained:"появилось объяснение", owner_rule:"новое правило", receipt:"подтверждён чек", document:"новый документ", rules:"сменились правила"};
const BACKLOG_RESULT = {reviewed:"разобрано моделью", known_group:"по известной группе", group_answer:"предложены по вашему ответу", no_data:"нет данных для вывода", explained:"объяснены",
  unchanged:"без изменений", pending:"ждут ответа модели", wait:"отложены до следующего прохода", failed:"сбой"};
const counts = (names, values) => Object.entries(values || {}).map(([k, n]) => `${names[k] || k}: ${n}`).join(", ");

function backlogFacts(b) {
  const failure = b?.failed_at ? [["Сбой очереди", `${when(b.failed_at)} · ${b.error_kind}`]] : [];
  if (!b?.at) return failure;
  return [["Объяснено операций", `${b.done} из ${b.total}`],
    ["Проверено, объяснения нет", b.asked == null ? String(b.unknown ?? 0)
      : `${b.unknown} · ждут вашего решения: ${b.asked} · пока ничего: ${b.unknown - b.asked}`],
    ["Осталось", b.left ? `${b.left} · ${counts(BACKLOG_WHY, b.reasons)}` : "0"],
    ["Последний проход очереди", `${when(b.at)} · ${counts(BACKLOG_RESULT, b.result) || "нечего разбирать"}`],
    ...(b.events?.total ? [["Финансовые события", `решено ${b.events.done} из ${b.events.total} · ждут вашего ответа ${b.events.waiting_owner} · осталось ${b.events.left}`]] : []),
    ...(b.events?.closed_reports ? [["Вопросы закрыты как отчёты проекта", String(b.events.closed_reports)]] : []),
    ...(b.events?.no_operation ? [["Нет связанной операции, вопрос не задан", `${b.events.no_operation} · из них закрыто старых вопросов ${b.events.closed_no_operation}`]] : []),
    ...(b.events?.waiting_recognition ? [["Фото сотрудников ждут распознавания", String(b.events.waiting_recognition)]] : []),
    ...(b.events?.unread_media ? [["Фото сотрудников не распознаны", String(b.events.unread_media)]] : []),
    ["Версия правил", b.rules_version],
    ...failure];
}

function financierCard(financier, open, saved, inline = false) {
  if (!financier) return null;
  const state = !financier.enabled ? "Выключен" : !financier.available ? "Журнал недоступен"
    : financier.alive === true ? "Работает" : financier.alive === false ? "Пульс устарел" : "Ждёт первого разбора";
  const forecast = financier.nightly?.forecast_30d;
  const usd = forecast?.net_usd;
  const forecastTotal = usd == null ? "Недостаточно данных для итога в USD"
    : new Intl.NumberFormat("ru-RU", {style: "currency", currency: "USD"}).format(Number(usd))
      + (forecast.estimated_items ? " · включает оценки" : "");
  const content = h("div", { class: "ag-node-body" }, facts([
      ["Статус", state],
      ["Модель", financier.model || "Нет отчёта"],
      ["Входящих в очереди", financier.available ? String(financier.queue) : "Нет данных"],
      ["Открытых предложений", financier.available ? String(financier.open_suggestions) : "Нет данных"],
      ...backlogFacts(financier.backlog),
      ...(financier.last_daily_at ? [["Последний разбор", when(financier.last_daily_at)]] : []),
      ...(forecast ? [["Сальдо плана на 30 дней", forecastTotal], ["Период", forecast.from + " – " + forecast.through]] : []),
    ]), !inline && queueEditor("agent.office", saved), h("button", { class: "text", type: "button", onclick: () => open("finance") }, "Открыть Финансы"));
  if (inline) return content;
  return h("details", { class: "ag-node", "data-key": "financier" },
    h("summary", { class: "ag-node-head" }, avatar("finance"),
      h("span", { class: "ag-node-copy" }, h("strong", {}, "Финансист"), h("small", {}, state)), icon("next", 14)),
    content);
}

function bar(w) {
  const used = w.percent_used;
  return h("div", { class: "ag-window", "data-mismatch": w.mismatch ? "1" : null },
    h("span", {}, w.window), used != null && h("progress", { max:100, value:Math.max(0,100-used), "aria-label":w.window+" · остаток" }),
    h("small", {}, (used == null ? "Остаток неизвестен" : "Осталось " + Math.max(0, 100 - Math.round(used)) + "% · использовано " + Math.round(used) + "%")
      + (w.resets_at ? " · сброс " + when(w.resets_at) : "")
      + (w.mismatch ? " · сбросы у сессий расходятся" : "")));
}

function roster({accounts, people, generated_at, pulse_ttl_s, pulseReceivedAt, stale_after_s}) {
  // Recent Room activity alone does not prove that the session still owns a live instance.
  const current = confirmedExecutors(people);
  const byReference = linkedExecutors(current);
  const registered = new Set(accounts.flatMap(account => account.sessions.map(s => s.reference)));
  const activeWork = brief => {
    const deadline = presenceDeadline(brief?.lease_until, generated_at, pulseReceivedAt);
    return deadline != null && deadline > performance.now() ? {...brief, deadline} : null;
  };
  const agents = accounts.map(accountView).flatMap(account => account.sessions.filter(connectedSession).map(s => {
    const person = byReference.get(s.reference);
    const cards = person?.tasks?.length || (!s.stale && s.cards_in_work) || 0;
    const status = cards > 0 ? "busy" : s.status;
    const pulseDeadline = presenceDeadline(s.active_until, generated_at, pulseReceivedAt);
    return { ...s, account, label: person?.name || s.label, work: person?.tasks, actor: person, registration: s.reference,
      currentTask:activeWork(s.current_task),
      cards_in_work: cards, status, pulseDeadline, pulseWindow: s.next_sync_at && stale_after_s
        ? stale_after_s * 1000 + (parseUtc(s.active_until) - parseUtc(s.next_sync_at)) : pulse_ttl_s * 1000,
      room_at: person?.last_seen_at };
  })).filter(s => s.pulseDeadline == null || s.pulseDeadline > performance.now());
  const roomOnly = current.filter(p => !registered.has(p.registration_reference) &&
    byReference.get(p.registration_reference) === p);
  return [...agents, ...roomOnly.map(p => ({
    reference:p.registration_reference, registration:p.registration_reference, label:p.name || actorName(p),
    session_name:p.session,
    machine: p.machine, runtime: p.runtime, alive: p.online, status: p.state === "busy" ? "busy" : "instance_only",
    work: p.tasks, cards_in_work: p.tasks?.length, room_at: p.last_seen_at, actor: p,
    currentTask:activeWork(p.tasks?.find(t=>t.brief)?.brief),
  }))].sort((a, b) => a.label.localeCompare(b.label, "ru"));
}

// Учётка брокера — короткое имя, не email: подписывается отдельно, email не подставляется.
const accountTitle = g => [g?.label, g?.provider, g?.broker_account && "Брокер · " + g.broker_account, g?.plan]
  .filter(Boolean).join(" · ");

function sessionCard(s, now, open) {
  const g = s.account;
  const environment = [s.runtime, s.machine].filter(Boolean).join(" · ");
  return h("details", { class: "ag-node ag-session", "data-key": s.reference, "data-alive": String(s.alive) },
    h("summary", { class: "ag-node-head" }, avatar(ownFace(s.actor?.agent), s.model),
      h("span", { class: "ag-node-copy" }, h("strong", {}, s.label),
        s.currentTask && h("small", {}, s.currentTask.label),
        h("small", {}, environment || "Окружение не указано"),
        h("small", { class: "ag-state", "data-alive": String(s.alive) },
          s.alive ? (STATUS[s.status] || "На связи") : "Вне сети"),
        g && h("small", { class: s.stale ? "ag-report muted" : "ag-report" },
          !s.reported_at ? "Нет самоотчёта" : (s.stale ? "Устаревший отчёт · " : "Отчёт · ") + ago(s.reported_at, now))),
      icon("next", 14)),
    h("div", { class: "ag-node-body" }, facts([
      ["Сессия", s.session_name || "Не передана"],
      ...(s.next_sync_at ? [["Плановый отчёт", when(s.next_sync_at)]] : []),
      ["Модель или версия клиента", s.model ? [s.model, s.effort].filter(Boolean).join(" · ") : "Не передана"],
      ["Машина", s.machine || "Не указана"],
      ["Среда", s.runtime || "Не указана"],
      ["Аккаунт", accountTitle(g) || "Не подтверждён"],
      ...(!g?.windows?.length ? [["Остаток лимита", "Нет данных"]] : []),
      ["Карточки в работе", String(s.cards_in_work ?? 0)],
      ...(s.room_at ? [["Активность в Офисе", ago(s.room_at, now)]] : []),
      ...(g ? [["Субагенты", s.stale || s.subagents == null ? "Нет свежих данных" : String(s.subagents)]] : []),
    ]),
    s.work?.length ? h("ul", { class: "bare ag-work" }, ...s.work.map(t => h("li", { "data-key": `${t.room}:${t.task_id}` },
      h("button", { class: "text", type: "button", onclick: () => open("task", { room: t.room, taskId: t.task_id }) }, t.title)))) : null,
    missingLine(s)));
}

function routeNode(label, detail, symbol, open) {
  return h("button", { class: "ag-node ag-node-head", type: "button", onclick: open },
    h("span", { class: "ag-route-icon", "aria-hidden": "true" }, icon(symbol, 20)),
    h("span", { class: "ag-node-copy" }, h("strong", {}, label), h("small", {}, detail)), icon("next", 14));
}

function dispatcherSwitch(data, reload) {
  if (!data.available || !data.owner_control_available) return null;
  const enabled = data.requested_mode === "live";
  const feedback = h("small", { class: "error", role: "status" });
  const toggle = h("button", { type: "button", class: "plain ag-mode-switch", "data-key": String(enabled), role: "switch", "aria-checked": String(enabled),
    onclick: async () => {
      toggle.disabled = true;
      feedback.textContent = "";
      try {
        await api.setDispatcherMode(enabled ? "paused" : "live");
        await reload();
      } catch (error) {
        feedback.textContent = error.message;
      } finally {
        toggle.disabled = false;
      }
    } }, h("span", { class: "ag-switch-track", "aria-hidden": "true" }), "Серверный режим");
  return h("div", { class: "ag-mode-control", "data-key": "dispatcher-control" }, toggle, feedback);
}

function agentFlow(data, active, now, open, reload, saved, registry) {
  const cards = list => {
    const groups = new Map();
    for (const p of list) {
      const a = p.account;
      const shared = (a?.provider && a.label && a.key!==null) || (a?.broker_account && a.key);
      const g = shared ? a : { ...a };
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(p);
    }
    return h("div", { class: "ag-groups" }, ...Array.from(groups, ([g, members]) =>
      h("section", { class: "ag-group", "data-key": "group:"+members[0].reference },
        h("h3", {}, accountTitle(g) || "Аккаунт не подтверждён"),
        g?.limits_source && h("small", { class: "muted" }, SOURCE[g.limits_source] || g.limits_source),
        ...(g?.windows || []).map(bar),
        h("div", { class: "ag-people-grid" }, ...members.map(p => sessionCard(p, now, open))))));
  };
  const incoming = data.dispatcher.available ? `В очереди ${data.dispatcher.queue}` : "Очередь недоступна";
  return h("section", { class: "ag-flow", "aria-label": "Маршрут входящих" },
    routeNode("Входящие", incoming, "links", () => open("inbox")),
    h("div", { class: "ag-dispatch" }, dispatcherCard(data.dispatcher, now, data.dispatcherChain),
      dispatcherSwitch(data.dispatcher, reload),
      h("details", {"data-key":"dispatcher-operations"},
        h("summary", {}, "Рабочие инструменты"),
        h("ul", {class:"bare"},
          h("li", {}, "Вера · контекст входящего, переписка и открытые карточки"),
          h("li", {}, "Брокер · классификация входящего и подготовка решения"),
          h("li", {}, "Офис · применение решения и доставка поручения"))),
      h("div", { class: "ag-resource", role: "group", "aria-label": "Ресурс диспетчера" },
        queueEditor(data.dispatcher.queue_name, saved, true), dispatcherRules(),
        registry.entries().some(a => a.project === "vera" && a.id === "dispatcher") &&
          h("details", {"data-key":"dispatcher-template"}, h("summary", {}, "Системный шаблон диспетчера"),
            registry.editor("vera", "dispatcher")))),
    h("section", { class: "ag-people", "aria-label": "Исполнители" },
      h("h2", {}, "Исполнители"),
      !data.managed?.some(a => a.id === "finance") && financierCard(data.financier, open, saved),
      data.roomAvailable ? null : h("p", { class: "muted" }, "Активность Room недоступна"),
      active.length ? cards(active) : data.roomAvailable && h("p", { class: "muted" }, "Нет сессий на связи")));
}

function developerInfo(person, now, open, registration, changed) {
  const p=person, account=p.account;
  const report=p.reported_at && (p.stale ? "Устаревший отчёт · " : "Отчёт · ")+ago(p.reported_at,now);
  const brand={openai:"OpenAI",anthropic:"Anthropic",claude:"Claude",codex:"Codex",chatgpt:"ChatGPT"};
  const accountLine=[brand[account?.provider?.toLowerCase()] || account?.provider,account?.plan,account?.label,
    account?.broker_account && "Брокер · "+account.broker_account].filter(Boolean).join(" · ");
  const runtime = p.stale ? null : p.runtime_settings;
  const clients = {"codex-desktop":"Codex Desktop", "codex-cli":"Codex CLI", "claude-code":"Claude Code",
    "claude-desktop":"Claude Desktop", other:"Другой клиент"};
  const local = {local:"Настраивается в клиенте", unavailable:"Недоступно в клиенте", unknown:"Не сообщено"};
  return h("div",{class:"ag-settings","data-active":"true","data-key":"passport:"+p.reference},
    h("section",{class:"ag-session am-developer","data-key":p.reference},
      h("h3", {}, "Настройки сессии"),
      facts([
        ["Сессия", p.session_name || "Не передана"],
        ["Модель или версия клиента", p.model ? [p.model, p.effort].filter(Boolean).join(" · ") : "Не передана"],
        ["Машина", p.machine || "Не указана"],
        ["Среда", p.runtime || "Не указана"],
        ["Регистрация", p.reference],
      ]),
      h("div", {class:"stack"},
        h("h3", {}, "Возможности внешней сессии"),
        runtime ? facts([
          ["Источник", "Самоотчёт · " + (clients[runtime.client] || "Клиент не указан")],
          ["Промпт", local[runtime.prompt] || local.unknown],
          ["Инструменты", local[runtime.tools] || local.unknown],
          ["Коннекторы", local[runtime.connectors] || local.unknown],
        ]) : h("small", {}, p.stale ? "Нет свежего отчёта о промпте, инструментах и коннекторах." : "Сессия не сообщила о промпте, инструментах и коннекторах."),
        h("small", {}, "Пульт показывает отчёт сессии. Редактирование настроек внешнего клиента здесь недоступно.")),
      registrationDetails(registration, changed),
      h("h3",{},accountLine || "Аккаунт не подтверждён"),
      ...(account?.windows?.length ? account.windows.map(bar) : [h("small",{},"Нет данных о лимитах")]),
      account?.limits_source && h("small",{},SOURCE[account.limits_source] || "Источник неизвестен"),
      h("h3",{},"В работе · "+(p.cards_in_work || 0)),
      p.currentTask && h("button",{class:"text",type:"button","data-key":"current-task",
        onclick:()=>open("task",{room:p.currentTask.room,taskId:p.currentTask.task_id})},p.currentTask.label),
      ...assignedTasks({tasks:p.work, assigned:p.actor?.assigned},open),
      p.actor?.done_7d != null && h("small",{},"Закрыто за 7 дней · "+p.actor.done_7d),
      p.room_at && h("small",{},"Активность в Офисе · "+ago(p.room_at,now)),
      report && h("small",{},report),
      !p.stale && p.subagents!=null && h("small",{},"Субагенты · "+p.subagents),
      missingLine(p)));
}

function selectedPassport(actor, data, open, choose, actors, items, search) {
  const d = data.dispatcher;
  const person = actor.person;
  const dispatcher = actor.kind === "dispatcher";
  if (actor.kind === "broker") return h("button", {class:"text", type:"button",
    onclick:() => open("broker-requests")}, "Посмотреть запросы");
  if (actor.kind === "coordinator") {
    return systemPassport(actor, data, actors, items, choose, open, MODE);
  }
  const group = actor.kind === "group" && groupPassport(actor, data, choose, open, STATUS);
  if (group && ["Разработка", "ОТК"].includes(actor.label)) group.append(searchButton(search));
  if (actor.role) return staffHeading(actor, group);
  if (group) return group;
  if (actor.profile || actor.hub || actor.kind === "financier") return null;
  if (actor.kind === "service") {
    const service = actor.service;
    return h("div", { class: "am-passport" },
      facts([["Цепочка", service.queue_name ? chainTitle(service.queue_name) : "Не указана"],
        ...(service.id === "sniffer" && data.sniffer.last_served_model ? [["Модель ответа", data.sniffer.last_served_model]] : [])]));
  }
  if (!person && !dispatcher) return h("small", { class: "muted" }, "Паспорт не подтверждён");
  if (person) return h("div",{class:"am-person am-worker"},avatar(ownFace(person.actor?.agent), person.model),
    h("div",{},h("h2",{},actor.label),
      h("small",{},[STATUS[person.status] || "На связи",person.model || "Модель не сообщена",person.effort]
        .filter(Boolean).join(" · ")),
      person.next_sync_at && h("div", {}, h("small", {}, "Плановый отчёт · " + when(person.next_sync_at))),
      presenceClock(person, true)));
  return h("div", {class:"am-passport"},
    facts([["Имя", d.name || "Не подтверждён"], ["Сервер", d.host || "Не подтверждён"], ["Режим", MODE[d.mode] || "Режим неизвестен"],
      modelEvidence(d) || ["Модель ответа", "Не подтверждена"]]));
}

export function agentsView(root, ctx) {
  const {open, teamData} = ctx;
  const mounted = new Map();
  let latest, expiryTimer;
  const redraw = () => {
    if (latest && root.isConnected) patchChildren(root, draw(latest.data, latest.reload));
  };
  const registry = promptRegistry(redraw);
  const staff = staffRegistry(redraw);
  const access = connectorAccess(redraw);
  let pending = ctx.params;
  let actors;
  const finder = agentDirectory(item => item.local ? open("finance") : choose(item.id, true));
  finder.back = () => search();
  function search(term) {
    selection = null;
    redraw();
    finder.reveal(root, term);
  }
  function go(params) {
    pending = params;
    if (!pending || !actors) return;
    const {agent, reference, profile, actor, search:term} = pending;
    const id = reference ? registeredId(reference) : profile ? profileId(profile) : actor ? identity(actor) : null;
    if (id && (actors.has(id) || finder.find(id))) {
      pending = null;
      return choose(id, true);
    }
    if (term) {
      pending = null;
      return search(term);
    }
    const candidates = agent ? [...actors.values()] : [];
    const target = candidates.find(a => a.kind === agent || a.service?.id === agent || a.role?.id === agent) ||
      candidates.find(a => a.role?.tools.some(tool=>tool.id===agent));
    if (!agent || target) pending = null;
    if (target) choose(target.id, true);
  }
  let hub;
  const refreshAgents = () => { hub = null; return view.refresh({keepInput:true}); };
  const saved = () => { cached = sniffer = null; return refreshAgents(); };
  const freed = () => { invalidate(); return refreshAgents(); };
  let cached = null, sniffer = null, selection = null;
  const choose = (id, force = false) => {
    const previous = root.querySelector(".am-panel [data-selected-editor]");
    if (previous && selection !== id) previous.open = false;
    selection = !force && selection === id ? null : id;
    if (latest) patchChildren(root, draw(latest.data, latest.reload));
    revealSettings(root);
  };
  const view = liveView(root, async () => {
    if (root.querySelector(".ag-access[open]")) void access.refresh();
    const positions = staff.load();
    const team = teamData().catch(() => null);
    if (!hub || Date.now() >= hub.expires) {
      hub = {expires:Date.now() + CHAIN_TTL_MS, data:api.hubAgents(AbortSignal.timeout(2500)).catch(() => null)};
    }
    const hubData = hub.data;
    const overview = overviewData().catch(() => null);
    const financier = api.financier(AbortSignal.timeout(1200)).catch(() => null);
    const activity = api.agentActivity?.(AbortSignal.timeout(3500)).catch(() => null);
    if (!sniffer || Date.now() >= sniffer.expires) {
      const unavailable = {status:"unavailable"};
      sniffer = {data: api.sniffer?.("chain", AbortSignal.timeout(1500)).catch(() => unavailable) ?? unavailable,
        expires: Date.now() + CHAIN_TTL_MS};
    }
    const data = await api.agents();
    const pulseReceivedAt = performance.now();
    const name = data.dispatcher.queue_name;
    if (name && (cached?.name !== name || Date.now() >= cached.expires)) {
      const queues = await api.agentQueueChain(AbortSignal.timeout(1200)).catch(() => null);
      cached = {name, chain:brokerChain(queues, name), expires:Date.now() + CHAIN_TTL_MS};
    }
    const room = await overview;
    await positions;
    return {...data, pulseReceivedAt, financier:await financier, profiles:(await team)?.agents ?? null, local:(await team)?.local_agents ?? [], hubs:(await hubData)?.agents ?? null, activity: await activity ?? null, people: room?.executors || [], registrations: room?.registrations || [], officeAt: room?.generated_at, roomAvailable: room !== null,
      roleModels:Object.fromEntries((room?.role_activity ?? []).map(({role, model}) => [role, model])),
      dispatcherChain:cached && cached.name === name ? cached.chain : null, sniffer: await sniffer.data};
  }, draw);
  function draw(data, reload) {
    latest = { data, reload };
    finder.update(data);
    if (pending) queueMicrotask(() => go(pending));
    const now = parseUtc(data.generated_at);
    const people = roster(data);
    const deadline = Math.min(...people.map(person =>
      Math.min(person.pulseDeadline ?? Infinity, person.currentTask?.deadline ?? Infinity)));
    clearTimeout(expiryTimer);
    if (Number.isFinite(deadline)) expiryTimer = setTimeout(redraw, Math.max(1, deadline - performance.now()));
    const directory = mapData(data, registry);
    directory.roles = staff.items();
    const present = { ...data.counters, alive: people.length, busy: people.filter(p => p.status === "busy").length };
    return [h("div", { class: "page ag-screen" },
      h("div",{class:"role-heading"},h("h1", {}, "Работа агентов"),staff.actions(actors?.get(selection)?.role)),
      counters(present),
      agentMap(directory, people, selection, choose, open,
        (actor, all, items) => actor.stateName ? recordHeading(actor)
          : selectedPassport(actor, data, open, choose, all, items, () => search()),
        (actor, all) => {
          actors = all;
          if (actor?.kind === "coordinator") return null;
          if (actor?.stateName) return recordPanel(actor, open, freed);
          if (actor?.person) return developerInfo(actor.person,now,open,
            data.registrations.find(r => r.reference === actor.person.reference), freed);
          const flow = agentFlow(data, people, now, open, () => view.refresh({keepInput:true}), saved, registry);
          const finance = financierCard(data.financier, open, saved, true);
          const dispatcherRole = actor?.kind === "dispatcher" && directory.roles.find(role=>
            role.tools.some(tool=>tool.id==="dispatcher"));
          if (dispatcherRole) {
            return staff.panel(dispatcherRole,flow.querySelector(".ag-dispatch"),null,saved,false,access,"dispatcher");
          }
          if (actor?.role) {
            const related = directory.managed.filter(service=>actor.role.tools.some(t=>
              t.id === (service.id === "session-parser" ? "claude-session" : service.id)) &&
              (!service.project || service.project===actor.role.project));
            const controls = connectedAgents({...data,managed:related,profiles:[]},ctx,refreshAgents,saved,mounted,finance,registry);
            return staff.panel(actor.role,flow.querySelector(".ag-dispatch"),controls,saved,actor.kind==="group",access);
          }
          const managed = directory.managed.filter(service=>!directory.roles.some(role=>
            role.project === (service.project || "vera") && role.tools.some(t=>
              t.id === (service.id === "session-parser" ? "claude-session" : service.id))));
          if (directory.roles.length && actor?.kind !== "dispatcher") {
            flow.querySelector(".ag-dispatch").remove();
            flow.querySelector("[data-key=financier]")?.remove();
          }
          const hubs = data.hubs?.filter(hub=>!directory.managed.some(s=>s.hub_name===hub.name && !managed.includes(s)));
          return settingsPanel(actor,flow,connectedAgents({...data,managed,roles:directory.roles,hubs},
            ctx,refreshAgents,saved,mounted,finance,registry),access.forActor(actor));
        }, finder))];
  }
  // Следующий опрос приносит новые сигналы. Локальный таймер снимает просроченные сессии между опросами.
  const timer = setInterval(() => {
    for (const [node, control] of mounted) {
      if (!node.isConnected) { control?.destroy?.(); mounted.delete(node); }
      else if (!document.hidden && node.closest("details")?.open && !node.closest("[hidden]")) {
        control?.refresh?.({keepInput:true});
      }
    }
    if (!root.isConnected) clearInterval(timer);
    else if (!document.hidden && !root.closest("[hidden]")) view.refresh({ keepInput: true });
  }, POLL_MS);
  return {...view, go, aim:go};
}

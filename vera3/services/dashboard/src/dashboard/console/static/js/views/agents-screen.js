/** Экран «Агенты»: карточка Сервер-диспетчера, группы по аккаунту, счётчики. Только чтение. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, parseUtc, when } from "../format.js";
import { liveView } from "../view.js";

const POLL_MS = 15000;
const CHAIN_TTL_MS = 60000;
const MODE = { legacy:"Прежний разбор", live:"Рабочий режим", shadow:"Теневой расчёт", off:"Выключен" };
const STATUS = {
  ready: "Готов", busy: "Занят", sleeping: "Приостановлен", quota: "Пауза по квоте", offline: "Вне сети",
  enrolling: "Ожидает пробы", expired: "Проба устарела", reconnect: "Нужна повторная регистрация",
  instance_only: "Только в комнате", disabled: "Отключён",
};
const MISSING = {
  account: "аккаунт", plan: "тариф", model: "модель", hardware: "железо", limits: "лимиты", report: "самоотчёт",
};
const SOURCE = { get_usage: "остаток по get_usage", broker_spend: "расход через Брокер", unknown: "источник неизвестен" };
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
};

const age = (iso, now) => (iso ? Math.max(0, (now - parseUtc(iso)) / 1000) : null);
const ago = (iso, now) => (iso ? duration(age(iso, now)) + " назад" : "нет отчёта");

export function counters(c) {
  const cell = (n, label) => h("span", { class: "ag-count" }, h("strong", {}, String(n)), " ", label);
  return h("p", { class: "ag-counters", "data-key": "counters" },
    cell(c.alive, "живы"), cell(c.busy, "заняты"), cell(c.unassigned_cards, "карточек без исполнителя"));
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

export function dispatcherCard(d, now, chain = null) {
  if (!d.available) return h("section", { class: "ag-dispatcher", "data-key": "dispatcher" },
    h("h2", {}, "Диспетчер"), h("p", { class: "muted" }, "Источник данных недоступен"));
  const state = d.alive === true ? "Связь подтверждена" : d.alive === false ? "Пульс не подтверждён" : "Пульса нет";
  const activity = d.pulse_source === "inbox_attempts" ? "последняя попытка" : "последняя проверка";
  const miss = Object.entries(d.misses).map(([k, n]) => `${k}: ${n}`).join(", ");
  const time = d.model_at ? ` · ${when(d.model_at)}` : "";
  return h("section", { class: "ag-dispatcher", "data-key": "dispatcher", "data-mode": d.mode },
    h("h2", {}, d.name || "Диспетчер"),
    h("p", { class: "ag-state", "data-alive": String(d.alive) }, state,
      d.pulse_at ? ` · ${activity} ${ago(d.pulse_at, now)}` : ""),
    h("dl", { class: "ag-facts" },
      ...[["Режим", (MODE[d.mode] || "Не определён") +
          (d.requested_mode === "live" && d.mode !== "live" ? " · переход на сервер ждёт пульса" : "")],
        ["Где запущен", d.host || "Не подтверждено"],
        ["Связь с Room", d.room_status === "ready" ? "Запись карточки подтверждена" : "Нет подтверждённой записи"],
        ["Последняя модель", d.model ? d.model + time : "Нет успешного вызова"],
        ["Последнее решение", d.last_result_at ? when(d.last_result_at) : "Нет отметки"],
        ["Очередь", d.queue_name ? `${d.queue_name} · ждут обработки ${d.queue}` : `Ждут обработки ${d.queue}`],
        ["Цепочка Брокера", chain?.length ? h("ol", {class:"ag-chain"}, ...chain.map(step => h("li", {}, step)))
          : "Активная версия не подтверждена"],
        [`SLA за ${d.window_h} ч`, d.share_pct == null ? "Нет решений для расчёта"
          : `${d.share_pct}% за ${d.target_s} с (${d.within} из ${d.total})`],
        ["Время решения", d.p50_s == null ? "Нет данных" : `медиана ${duration(d.p50_s)} · 90% до ${duration(d.p90_s)}`],
        ["Срывы по причинам", miss || "Нет"],
        ...(d.shadow_at ? [["Последний теневой расчёт", when(d.shadow_at)]] : []),
        ...(d.runtime_error ? [["Сбой проверки", ROUTE_PROBLEM[d.runtime_error] || d.runtime_error]] : [])]
        .flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
    h("h3", {}, "Последние ошибки"),
    d.errors.length ? h("ul", { class: "bare" }, ...d.errors.map(e => h("li", {},
      `${when(e.at)} · ${e.queue || "—"} · ${e.provider || "—"}/${e.model || "—"} · ${e.error_kind || "ошибка"}`)))
      : h("p", { class: "muted" }, "Ошибок нет"));
}

function bar(w) {
  const used = w.percent_used;
  return h("div", { class: "ag-window", "data-mismatch": w.mismatch ? "1" : null },
    h("span", {}, w.window), h("progress", { max: 100, value: used ?? 0, "aria-label": w.window }),
    h("small", {}, (used == null ? "нет данных" : Math.round(used) + "%")
      + (w.resets_at ? " · сброс " + when(w.resets_at) : "")
      + (w.mismatch ? " · сбросы у сессий расходятся" : "")));
}

function sessionRow(s, now) {
  const incomplete = s.passport_missing.map(k => MISSING[k] || k).join(", ");
  return h("li", { class: "ag-session", "data-alive": String(s.alive), "data-stale": s.stale ? "1" : null,
    "data-key": s.reference },
  h("b", {}, s.label), " ",
  h("span", { class: "tag" }, s.alive ? (STATUS[s.status] || s.status) : "не жив"),
  h("small", {}, [s.machine || "устройство не указано", s.model ? s.model + (s.effort ? " · " + s.effort : "") : "модель не сообщена",
    `карточек: ${s.cards_in_work}`, `субагентов: ${s.subagents}`, "отчёт: " + ago(s.reported_at, now)].join(" · ")),
  s.passport_complete ? null
    : h("small", { class: "ag-incomplete" }, "Паспорт неполный: нет — " + incomplete));
}

function group(g, now) {
  const title = g.key ? [g.label, g.provider].filter(Boolean).join(" · ") : "Аккаунт не подтверждён";
  return h("section", { class: "ag-account", "data-key": g.key || "unconfirmed" },
    h("h3", {}, title + (g.plan ? " · " + g.plan : "")),
    g.limits_source ? h("small", { class: "muted" }, SOURCE[g.limits_source] || g.limits_source) : null,
    ...g.windows.map(bar),
    h("ul", { class: "bare" }, ...g.sessions.map(s => sessionRow(s, now))));
}

export function agentsView(root) {
  let cached = null;
  const view = liveView(root, async () => {
    const data = await api.agents();
    const name = data.dispatcher.queue_name;
    if (name && (cached?.name !== name || Date.now() >= cached.expires)) {
      const queues = await api.agentQueueChain(AbortSignal.timeout(1200)).catch(() => null);
      cached = {name, chain:brokerChain(queues, name), expires:Date.now() + CHAIN_TTL_MS};
    }
    return {...data, dispatcherChain:cached && cached.name === name ? cached.chain : null};
  }, (data) => {
    const now = parseUtc(data.generated_at);
    return [h("div", { class: "page ag-screen" }, h("h1", {}, "Агенты"), counters(data.counters),
      dispatcherCard(data.dispatcher, now, data.dispatcherChain),
      data.accounts.length ? h("div", {}, ...data.accounts.map(g => group(g, now)))
        : h("p", { class: "muted" }, "Сессий пока нет"))];
  });
  // Пульс гаснет за минуту: экран перечитывается чаще, пока он на странице.
  const timer = setInterval(() => (root.isConnected ? view.refresh({ keepInput: true }) : clearInterval(timer)), POLL_MS);
  return view;
}

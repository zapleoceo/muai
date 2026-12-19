/** Экран «Агенты»: карточка Сервер-диспетчера, группы по аккаунту, счётчики. Только чтение. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, parseUtc, when } from "../format.js";
import { liveView } from "../view.js";

const POLL_MS = 15000;
const STATUS = {
  ready: "Готов", busy: "Занят", sleeping: "Приостановлен", quota: "Пауза по квоте", offline: "Вне сети",
  enrolling: "Ожидает пробы", expired: "Проба устарела", reconnect: "Нужна повторная регистрация",
  instance_only: "Только в комнате", disabled: "Отключён",
};
const MISSING = {
  account: "аккаунт", plan: "тариф", model: "модель", hardware: "железо", limits: "лимиты", report: "самоотчёт",
};
const SOURCE = { get_usage: "остаток по get_usage", broker_spend: "расход через Брокер", unknown: "источник неизвестен" };

const age = (iso, now) => (iso ? Math.max(0, (now - parseUtc(iso)) / 1000) : null);
const ago = (iso, now) => (iso ? duration(age(iso, now)) + " назад" : "нет отчёта");

export function counters(c) {
  const cell = (n, label) => h("span", { class: "ag-count" }, h("strong", {}, String(n)), " ", label);
  return h("p", { class: "ag-counters", "data-key": "counters" },
    cell(c.alive, "живы"), cell(c.busy, "заняты"), cell(c.unassigned_cards, "карточек без исполнителя"));
}

export function dispatcherCard(d, now) {
  if (!d.available) return h("section", { class: "ag-dispatcher", "data-key": "dispatcher" },
    h("h2", {}, "Сервер-диспетчер"), h("p", { class: "muted" }, "Нет данных: источник сейчас недоступен."));
  const state = d.alive === true ? "жив" : d.alive === false ? "не жив" : "пульса нет";
  const miss = Object.entries(d.misses).map(([k, n]) => `${k}: ${n}`).join(", ");
  return h("section", { class: "ag-dispatcher", "data-key": "dispatcher" },
    h("h2", {}, "Сервер-диспетчер"),
    h("p", { class: "ag-state", "data-alive": String(d.alive) }, state,
      d.pulse_at ? ` · последняя активность ${ago(d.pulse_at, now)}` : ""),
    h("dl", { class: "ag-facts" },
      ...[["Модель сейчас", d.model || "нет данных"], ["Очередь", String(d.queue)],
        [`За ${d.window_h} ч`, d.share_pct == null ? "нет данных"
          : `${d.share_pct}% за ${d.target_s} с (${d.within} из ${d.total})`],
        ["Время решения", d.p50_s == null ? "нет данных" : `p50 ${duration(d.p50_s)}, p90 ${duration(d.p90_s)}`],
        ["Срывы по причинам", miss || "нет"]]
        .flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
    h("h3", {}, "Последние ошибки"),
    d.errors.length
      ? h("ul", { class: "bare" }, ...d.errors.map(e => h("li", {},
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
  const view = liveView(root, () => api.agents(), (data) => {
    const now = parseUtc(data.generated_at);
    return [h("div", { class: "page ag-screen" }, h("h1", {}, "Агенты"), counters(data.counters),
      dispatcherCard(data.dispatcher, now),
      data.accounts.length ? h("div", {}, ...data.accounts.map(g => group(g, now)))
        : h("p", { class: "muted" }, "Сессий пока нет"))];
  });
  // Пульс гаснет за минуту: экран перечитывается чаще, пока он на странице.
  const timer = setInterval(() => (root.isConnected ? view.refresh({ keepInput: true }) : clearInterval(timer)), POLL_MS);
  return view;
}

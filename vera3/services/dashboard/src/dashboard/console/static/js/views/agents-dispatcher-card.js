/** Карточка Сервер-диспетчера и переключатель его серверного режима. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { icon } from "../kit.js";
import { avatar } from "../portraits.js";
import { facts } from "./agent-record.js";
import { chainTitle } from "./broker-labels.js";
import { MODE, ROUTE_PROBLEM, ago, modelEvidence } from "./agents-screen-data.js";

export function dispatcherCard(d, now, chain = null) {
  const state = d.alive === true ? "Связь подтверждена" : d.alive === false ? "Пульс не подтверждён" : "Пульса нет";
  const title = d.name || "Диспетчер";
  const summary = h(d.available ? "summary" : "div", { class: "ag-node-head" }, avatar("dispatcher"),
    h("span", { class: "ag-node-copy" }, h("strong", {}, title),
      h("small", {}, MODE[d.mode] || "Режим неизвестен"),
      h("small", { class: "ag-state", "data-alive": String(d.alive) },
        d.available ? state : "Источник данных недоступен")), d.available && icon("next", 14));
  if (!d.available) return h("div", { class: "ag-dispatcher ag-node", "data-key": "dispatcher" }, summary);
  const miss = Object.entries(d.misses).map(([k, n]) => `${k}: ${n}`).join(", ");
  const modelAt = d.model_served ? d.last_result_at : d.model_at;
  const time = modelAt ? ` · ${when(modelAt)}` : "";
  const evidence = facts([
    ["Настроенный режим", MODE[d.requested_mode] || "Не подтверждён"],
    ["Рабочий режим", MODE[d.mode] || "Не определён"],
    ["Где запущен", d.host || "Не подтверждено"],
    ["Пульс", d.pulse_at ? `последняя проверка ${ago(d.pulse_at, now)}` : "Нет отметки"],
    ["Связь с Room", d.room_status === "ready" ? "Запись карточки подтверждена" : "Нет подтверждённой записи"],
    modelEvidence(d, time) || ["Модель ответа", "Для последнего решения модель не подтверждена"],
    ["Последнее решение", d.last_result_at ? when(d.last_result_at) : "Нет отметки"],
    ["Очередь", d.queue_name ? `${chainTitle(d.queue_name)} · ждут обработки ${d.queue}` : `Ждут обработки ${d.queue}`],
    ["Цепочка Брокера", chain?.length ? h("ol", {class:"ag-chain"}, ...chain.map(step => h("li", {}, step)))
      : chain === false ? "Загружаем…" : "Активная версия не подтверждена"],
    [`SLA за ${d.window_h} ч`, d.share_pct == null ? "Нет решений для расчёта"
      : `${d.share_pct}% за ${d.target_s} с (${d.within} из ${d.total})`],
    ["Время решения", d.p50_s == null ? "Нет данных" : `медиана ${duration(d.p50_s)} · 90% до ${duration(d.p90_s)}`],
    ["Срывы по причинам", miss || "Нет"],
    ...(d.runtime_error ? [["Сбой проверки", ROUTE_PROBLEM[d.runtime_error] || d.runtime_error]] : []),
  ]);
  const errors = d.errors.length ? h("ul", { class: "bare" }, ...d.errors.map(e => h("li", {},
      `${when(e.at)} · ${e.queue ? chainTitle(e.queue) : "—"} · ${e.provider || "—"}/${e.model || "—"} · ${e.error_kind || "ошибка"}`)))
      : null;
  return h("details", { class: "ag-dispatcher ag-node", "data-key": "dispatcher", "data-mode": d.mode },
    summary, h("div", { class: "ag-node-body" }, evidence, errors));
}

export function dispatcherSwitch(data, reload) {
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

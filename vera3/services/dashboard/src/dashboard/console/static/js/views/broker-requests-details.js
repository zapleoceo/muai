// Экран «Запросы» Брокера: карточка запроса — её содержимое, открытие и закрытие.
import { box, empty, h, number, stamp, sub } from "../kit.js";
import { capabilityName } from "./broker-labels.js";
import { cost, duration, requestMode, shown, states } from "./broker-requests-words.js";

export function detailsView(data) {
  const summary = data.summary;
  const job = data.job;
  const rows = [
    ["Статус", states(summary.state)], ["Создан", stamp(summary.created_at)], ["Проект", summary.project],
    ["Режим запуска", ...requestMode(summary.kind)], ["Сценарий", summary.workflow],
    ["Назначение", capabilityName(summary.capability)],
    ["Провайдер", summary.provider], ["Модель", summary.model_served || summary.model], ["Стоимость", cost(summary.cost_usd)],
    ["Время ответа", duration(summary.latency_ms)], ["Время в очереди", duration(summary.wait_ms)],
    ["Токены вход / выход", number(summary.tokens_in) + " / " + number(summary.tokens_out)],
  ];
  if (job) rows.push(["Задание", job.id], ["Повторов", number(job.retry_count)]);
  return [
    h("dl", { class: "breq-facts" }, ...rows.flatMap(([key, value, hint]) =>
      [h("dt", {}, key), h("dd", {}, h("span", {}, String(shown(value))),
        hint && h("small", { class: "breq-mode-hint" }, hint))])),
    h("h3", {}, "Попытки"),
    ...(data.attempts.length ? data.attempts.map(attempt => box("breq-attempt",
      h("strong", {}, attempt.model_served || attempt.model || attempt.provider || "—"),
      sub([states(attempt.status), stamp(attempt.created_at), attempt.error_kind, attempt.http_status].filter(Boolean).join(" · ")),
      attempt.key_label && sub("Ключ · " + attempt.key_label),
      sub(cost(attempt.cost_usd) + " · " + duration(attempt.latency_ms)))) : [empty("Попыток ещё нет.")]),
  ];
}

/**
 * Открытие и закрытие карточки. `s` — состояние экрана из `broker-requests.js`, `ui` — узлы экрана;
 * `rows` перерисовывает таблицу, `refreshDetails` читает запись (`broker-requests-reads.js`).
 */
export function requestDrawer(s, { drawer, title, details, body }, { rows, refreshDetails }) {
  function openDetails(row) {
    s.selected = row.ref;
    s.selectedData = "";
    s.selectedRow = JSON.stringify(row);
    s.settled = false;
    drawer.hidden = false;
    title.textContent = row.request_id || row.ref;
    details.replaceChildren(sub("Загрузка…"));
    rows();
    title.focus({ preventScroll: true });
    if (s.stacked) title.scrollIntoView({ block: "nearest", inline: "nearest" });
    void refreshDetails(true);
  }

  function closeDetails(restoreFocus) {
    ++s.detailSeq;
    s.detailLoading = false;
    const previous = s.selected;
    s.selected = undefined;
    s.selectedRow = "";
    s.settled = false;
    drawer.hidden = true;
    rows();
    if (restoreFocus && previous) {
      const button = body.querySelector(`tr[data-key="${CSS.escape(previous)}"] .breq-id`);
      button?.focus({ preventScroll: true });
      if (s.stacked) button?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  return { openDetails, closeDetails };
}

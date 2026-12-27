// Экран «Запросы» Брокера: карточка запроса — её содержимое, открытие и закрытие.
import { box, empty, h, number, stamp, sub } from "../kit.js";
import { capabilityName } from "./broker-labels.js";
import { cost, duration, requestMode, shown, states } from "./broker-requests-words.js";

const skippedReasons = {
  dispatcher_quick: "Пропущен при быстрой проверке",
  media_capability: "Модель не поддерживает тип вложения",
};
const routeTiers = { free: "Бесплатный уровень", paid: "Платный уровень" };

export function detailsView(data) {
  const summary = data.summary;
  const job = data.job;
  const route = job?.route;
  const plan = route?.plan;
  const rows = [
    ["Статус", states(summary.state)], ["Создан", stamp(summary.created_at)], ["Проект", summary.project],
    ["Режим запуска", ...requestMode(summary.kind)], ["Сценарий", summary.workflow],
    ["Назначение", capabilityName(summary.capability)],
    ["Провайдер", summary.provider], ["Модель в журнале", summary.model],
    ["Фактическая модель", summary.model_served], ["Стоимость", cost(summary.cost_usd)],
    ["Время ответа", duration(summary.latency_ms)], ["Время в очереди", duration(summary.wait_ms)],
    ["Токены вход / выход", number(summary.tokens_in) + " / " + number(summary.tokens_out)],
  ];
  if (job) rows.push(["Задание", job.id], ["Повторов", number(job.retry_count)]);
  if (route) rows.push(["Цепочка", route.queue || "Без сохранённой цепочки"],
    ["Версия цепочки", route.version], ["Выбранный шаг", route.chosen?.model || route.chosen?.provider]);
  const steps = route?.steps ?? [];
  const skippedSteps = route?.skipped_steps ?? [];
  const attempts = data.attempts;
  return [
    h("dl", { class: "breq-facts" }, ...rows.flatMap(([key, value, hint]) =>
      [h("dt", {}, key), h("dd", {}, h("span", {}, String(shown(value))),
        hint && h("small", { class: "breq-mode-hint" }, hint))])),
    ...(plan ? [h("section", { "aria-label": "Кандидаты маршрута" },
      h("h3", {}, "Кандидаты маршрута"),
      plan.deadline_ms == null ? null : sub("Бюджет маршрута " + duration(plan.deadline_ms)),
      ...(plan.steps.length ? plan.steps.map(step => box("breq-attempt",
        h("strong", {}, step.follow_latest && step.model
          ? "Запасная модель " + step.model : step.model || step.provider || "—"),
        sub([step.provider, routeTiers[step.tier], step.follow_latest && "Автообновление модели",
          step.timeout_ms == null ? null : "Тайм-аут " + duration(step.timeout_ms)]
          .filter(Boolean).join(" · ")))) : [empty("В плане нет шагов.")]))] : []),
    ...(route ? [h("h3", {}, "Исполненные шаги"),
      ...(steps.length ? steps.map(step => box("breq-attempt",
        h("strong", {}, step.model || step.provider || "—"),
        sub([step.provider, states(step.outcome), step.ms == null ? null : "Время " + duration(step.ms)]
          .filter(Boolean).join(" · "))))
        : [empty("Шаги не записаны.")])] : []),
    ...(skippedSteps.length ? [h("h3", {}, "Пропущенные шаги"), ...skippedSteps.map(step => box("breq-attempt",
      h("strong", {}, step.model || step.provider || "—"),
      sub([step.provider, skippedReasons[step.reason] ?? step.reason,
        step.timeout_ms == null ? null : "Тайм-аут по настройке " + duration(step.timeout_ms)]
        .filter(Boolean).join(" · "))))] : []),
    ...(attempts.length || !steps.length ? [
      h("h3", {}, "Попытки"),
      ...(attempts.length ? attempts.map(attempt => box("breq-attempt",
        h("strong", {}, attempt.model_served || attempt.model || attempt.provider || "—"),
        sub([states(attempt.status), stamp(attempt.created_at), attempt.error_kind, attempt.http_status].filter(Boolean).join(" · ")),
        attempt.key_label && sub("Ключ · " + attempt.key_label),
        sub(cost(attempt.cost_usd) + " · " + duration(attempt.latency_ms)))) : [empty("Попыток ещё нет.")]),
    ] : []),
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

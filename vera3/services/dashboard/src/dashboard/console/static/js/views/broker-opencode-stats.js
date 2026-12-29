import { api, box, empty, errorPanel, h, label, number, select, stamp, sub, usd } from "../kit.js";
import { poolRow, poolTable } from "./broker-pool-table.js";

const windows = { "5h": "5 часов", week: "Неделя", month: "Месяц" };
const states = {
  unavailable: "Нет актуального статуса", stale: "Устарело", available: "Доступно", limited: "Лимит исчерпан",
};
const recorded = (value, format) => value == null ? "Нет данных" : format(value);

function quotaWindow(window) {
  const title = windows[window.window] ?? window.window;
  return box("bs-quota-window bp-lines", h("strong", {}, title), sub(states[window.state] ?? states.unavailable),
    window.percent_used != null && h("progress", { value: window.percent_used, max: 100,
      "aria-label": "Использовано за период «" + title + "»" }),
    window.percent_used != null && sub("Использовано " + number(window.percent_used) + " % · осталось " +
      recorded(window.percent_remaining, number) + (window.percent_remaining == null ? "" : " %")),
    window.resets_at && sub("Сброс · " + stamp(window.resets_at)));
}

function openCodePanel(data, selectedPeriod, choosePeriod) {
  const periods = data.periods ?? [];
  const usage = box("stack");
  const period = select(periods.map(item => [String(item.hours), item.hours === 24 ? "24 часа" : "7 дней"]));
  if (periods.some(item => String(item.hours) === selectedPeriod)) period.value = selectedPeriod;
  function showUsage() {
    const chosen = periods.find(item => String(item.hours) === period.value);
    const rows = (chosen?.models ?? []).map(item => poolRow(
      item.model ? h("code", {}, item.model) : "Модель не подтверждена",
      number(item.runs), recorded(item.calls, number), recorded(item.input_tokens, number),
      recorded(item.output_tokens, number), recorded(item.cache_read_tokens, number),
      recorded(item.cache_write_tokens, number), number(item.runs_with_usage) + " из " + number(item.runs)));
    usage.replaceChildren(rows.length ? poolTable("OpenCode Go · журнал Брокера",
      ["Фактическая модель", "Запуски", "Вызовы модели", "Входные", "Выходные",
        "Из кэша", "В кэш", "Запуски с журналом"], rows) : empty("За этот период в журнале нет завершённых запусков."));
  }
  period.onchange = () => { choosePeriod(period.value); showUsage(); };
  showUsage();
  return [sub("Источник квоты · OpenCode Go"),
    data.refresh_failed && h("p", { role: "status", class: "muted" },
      "Не удалось обновить квоту. Показаны последние данные."),
    sub(data.last_success_at ? "Последнее успешное чтение · " + stamp(data.last_success_at) : "Данные квоты недоступны"),
    box("bs-quota-windows", ...(data.windows ?? []).map(quotaWindow)),
    box("row wrap", h("span", {}, "Подписка · " + recorded(data.subscription_cost_usd, usd)),
      h("span", {}, "Доплата · " + recorded(data.overage_cost_usd, usd)),
      h("span", {}, "Расчётная стоимость токенов · " + recorded(data.estimated_token_cost_usd, usd))),
    label("Период журнала", period), usage,
    sub("Журнал Брокера показывает только сохранённые запуски. Если часть показаний отсутствует, общий итог не выводится.")];
}

export function openCodeStats(slot) {
  let current, snapshot, period, reading = false, stopped = false;
  const body = box("stack", sub("Загрузка…"));
  slot.append(h("h3", {}, "Квота и использование"), body);

  function show(data) {
    const next = JSON.stringify(data);
    if (next === snapshot) return;
    snapshot = next;
    current = data;
    const focused = body.querySelector("select") === document.activeElement;
    body.replaceChildren(...(data ? openCodePanel(data, period, value => { period = value; }).filter(Boolean) :
      [sub("Данные квоты недоступны")]));
    if (focused) body.querySelector("select")?.focus({ preventScroll: true });
  }

  async function refresh() {
    if (reading || stopped) return;
    reading = true;
    try {
      const { opencode_go } = await api("studio/broker/providers");
      if (!stopped && slot.isConnected) show(opencode_go ?? null);
    } catch (err) {
      if (stopped || !slot.isConnected) return;
      if (current) show({ ...current, refresh_failed: true, windows: (current.windows ?? []).map(window =>
        window.percent_used == null ? window : { ...window, state: "stale" }) });
      else {
        snapshot = undefined;
        body.replaceChildren(errorPanel(err, refresh));
      }
    } finally {
      reading = false;
    }
  }

  function stop() {
    stopped = true;
    clearInterval(timer);
  }

  const timer = setInterval(() => {
    if (!slot.isConnected) stop();
    else if (!document.hidden && slot.closest(".win.front:not([hidden])") && slot.getClientRects().length) {
      void refresh();
    }
  }, 300_000);
  void refresh();
  return { refresh, stop };
}

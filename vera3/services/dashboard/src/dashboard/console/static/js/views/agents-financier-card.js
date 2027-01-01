/** Карточка Финансиста на экране «Агенты». */
import { h } from "../dom.js";
import { when } from "../format.js";
import { icon } from "../kit.js";
import { avatar } from "../portraits.js";
import { facts } from "./agent-record.js";
import { queueEditor } from "./agent-management.js";
import { backlogFacts } from "./agents-screen-data.js";

/** Выводы за последнюю полную неделю. null — данных нет, пустой список — отклонений не найдено. */
function insights(found) {
  if (found === undefined || found === null) return null;
  return h("div", { "data-key": "financier-insights" }, h("strong", {}, "Выводы за неделю"),
    found.length ? h("ul", {}, ...found.map(item => h("li", {}, item.text,
      item.facts?.length ? h("small", { class: "muted" }, " · " + item.facts.join("; ")) : null)))
      : h("p", { class: "muted" }, "Отклонений не найдено. Категории с короткой историей не сравниваются"));
}

export function financierCard(financier, open, saved, inline = false) {
  if (!financier) return h("p", { class: "muted", "data-key": "financier" },
    financier === null ? "Данные Финансиста не загрузились" : "Загружаем данные Финансиста…");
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
      ["На разбор", String(financier.queue)],
      ["Из них возможных повторов", String(financier.pair_groups ?? "—")],
      ["Входящих в очереди", String(financier.inbox_count ?? "—")],
      ["Открытых предложений", String(financier.open_suggestions)],
      ...backlogFacts(financier.backlog),
      ...(financier.last_daily_at ? [["Последний разбор", when(financier.last_daily_at)]] : []),
      ...(forecast ? [["Сальдо плана на 30 дней", forecastTotal], ["Период", forecast.from + " – " + forecast.through]] : []),
    ]), insights(financier.nightly?.insights), !inline && queueEditor("agent.office", saved),
    financier.backlog?.events?.waiting_owner > 0
      && h("button", { class: "text", type: "button", onclick: () => open("inbox") }, "Уточнения во Входящих"),
    h("button", { class: "text", type: "button", onclick: () => open("finance") }, "Открыть Финансы"));
  if (inline) return content;
  return h("details", { class: "ag-node", "data-key": "financier" },
    h("summary", { class: "ag-node-head" }, avatar("finance"),
      h("span", { class: "ag-node-copy" }, h("strong", {}, "Финансист"), h("small", {}, state)), icon("next", 14)),
    content);
}

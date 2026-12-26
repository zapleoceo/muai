// Экран «Запросы» Брокера: поля формы фильтров. Значения читает экран через FormData.
import { box, h, input, label, select } from "../kit.js";
import { modes, periods, states } from "./broker-requests-words.js";

const field = (caption, name, type = "text", extra = {}) =>
  label(caption, input("", { name, type, maxLength: 120, ...extra }));
const pick = (caption, name, options) => {
  const control = select(options);
  control.name = name;
  control.setAttribute("aria-label", caption);
  return label(caption, control);
};
const range = (caption, name, step = "1") => box("breq-range",
  field(caption + " от", name + "_min", "number", { min: 0, step }),
  field(caption + " до", name + "_max", "number", { min: 0, step }));

export function filterFields() {
  const more = h("details", { class: "breq-more" }, h("summary", {}, "Все фильтры"),
    box("breq-fields", field("С даты", "from", "date"), field("По дату", "to", "date"),
      field("Проект", "project_name"), field("Провайдер", "provider_name"), field("Модель", "model_name"),
      field("Сценарий", "workflow"), field("Назначение", "capability"), field("Метка", "label"),
      range("Время ответа, мс", "latency"), range("Токены", "tokens"), range("Стоимость, USD", "cost", "any")));
  return [
    pick("Период", "range", periods),
    field("ID запроса", "request_id"),
    pick("Статус", "status", [["", "Все"], ...["ok", "failed", "pending", "running", "cancelled"].map(k => [k, states(k)])]),
    pick("Режим запуска", "request_kind", [["", "Все"], ...Object.entries(modes).map(([kind, [name]]) => [kind, name])]),
    more,
  ];
}

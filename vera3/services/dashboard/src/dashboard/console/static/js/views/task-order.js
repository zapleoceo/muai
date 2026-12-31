/** ТЗ карточки: само поручение и условия готовности. Отчёты и выпуск его не меняют. */
import { h } from "../dom.js";
import { fold, label } from "./task-summary.js";

const FIELD = /^(Цель|Сейчас|Нужно|Контекст|Зависимости и доступы|Критерии|Тесты|Проверка в проде):[ \t]*/gm;
const READY_ON_SIGHT = 4;

/** Поля ТЗ от PM. У простого поручения полей нет. */
function fields(text) {
  const marks = [...text.matchAll(FIELD)], found = {};
  marks.forEach((mark, i) => { found[mark[1]] = text.slice(mark.index + mark[0].length, marks[i + 1]?.index).trim(); });
  return found;
}

const points = (text) => text.split(/(?<=[.;!?])\s+(?=\p{Lu})|\n+/u)
  .map((part) => part.replace(/^\s*(?:[-*•]|\d+[.)])\s+/, "").replace(/[;.]$/, "").trim()).filter(Boolean);

export function assignment(card) {
  const text = card.brief?.trim();
  if (!text) return null;
  const { "Цель": goal, "Нужно": work, "Критерии": criteria } = fields(text);
  const main = [goal, work].filter(Boolean).join("\n\n") || text;
  const ready = criteria ? points(criteria) : [], rest = ready.splice(READY_ON_SIGHT);
  const items = (list) => h("ul", { class: "task-ready" }, ...list.map((item) => h("li", {}, item)));
  return h("section", { class: "task-order", "data-key": "order", "aria-label": "ТЗ" },
    fold("brief", "task-step task-brief", label("ТЗ"), main, text),
    ready.length ? h("div", { "data-key": "ready" }, label("Готово, когда"), items(ready),
      rest.length ? h("details", { "data-key": "ready-rest" }, h("summary", {}, "ещё " + rest.length), items(rest)) : null) : null);
}

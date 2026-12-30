/** Шаги большой работы внутри карточки: счёт для доски и список в открытой карточке.
 * Шаги пишет и отмечает исполнитель, закрытию карточки они не мешают (docs/console-board-cards.md). */
import { h } from "../dom.js";

/** «2/5»: сделано из всех. У карточки без шагов счёта нет. */
export function stepsCount(item) {
  const steps = item.steps;
  return steps?.length ? `${steps.filter((step) => step.done).length}/${steps.length}` : null;
}

/** Адрес открывается ссылкой с понятным названием, остальное остаётся текстом. */
function refOf(ref) {
  if (!ref) return null;
  if (!/^https:\/\/\S+$/.test(ref)) return h("small", {}, ref);
  const pull = ref.match(/\/pull\/(\d+)/);
  return h("a", { href: ref, target: "_blank", rel: "noopener noreferrer" }, pull ? "PR #" + pull[1] : new URL(ref).hostname);
}

export function stepList(item) {
  const count = stepsCount(item);
  if (!count) return null;
  return h("section", { class: "task-plan", "data-key": "steps" }, h("h2", { class: "task-label" }, "Шаги · " + count),
    h("ol", { class: "bare" }, ...item.steps.map((step, index) => h("li", { "data-key": String(index), "data-done": step.done ? "" : null },
      h("span", { class: "task-plan-mark", "aria-hidden": "true" }, step.done ? "✓" : "○"),
      h("span", {}, step.text, step.done ? h("span", { class: "task-sr" }, ", сделано") : null, " ", refOf(step.ref))))));
}

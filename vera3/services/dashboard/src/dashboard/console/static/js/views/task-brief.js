/** Следующий шаг карточки словами исполнителя. Текст берётся из записей, не сочиняется. */
import { finished } from "./task-state.js";
import { gist, lead, repeats, service } from "./task-words.js";

const NEXT = /^[\s*_-]*(?:дальше|следующий шаг|осталось|остаётся)[*_\s]*:[*_\s]*(.+)$/im;
const REWORK = /^возврат на доработку/i;

const say = (text) => text && (gist(text) ?? lead(text));
const marked = (text) => say(text?.match(NEXT)?.[1]);

/** Само ТЗ стоит выше, поэтому шагом считается только то, что с ним не совпадает. */
export function nextStep(card, item) {
  if (finished(item)) return null;
  const order = card.full_brief || item.next_step, own = order && order.trim() !== card.brief?.trim() ? order : null;
  const report = card.events.findLast((event) => event.kind === "progress" && !service(event))?.text;
  const step = own && (REWORK.test(own) ? say(own) : gist(own));
  const action = ["check", "release"].includes(item.board_stage) ? item.board_action?.condition : null;
  const next = marked(report) ?? marked(order) ?? step ?? action ?? null;
  return next && !repeats(next, card.brief) ? next : null;
}

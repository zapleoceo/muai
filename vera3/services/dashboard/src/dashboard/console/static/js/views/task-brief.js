/** Цель и следующий шаг карточки словами исполнителя. Текст берётся из записей, не сочиняется. */
import { finished } from "./task-state.js";
import { gist, lead, repeats, service } from "./task-words.js";

const GOAL = /^[\s*_-]*(?:цель|зачем)[*_\s]*:[*_\s]*(.+)$/im;
const NEXT = /^[\s*_-]*(?:дальше|следующий шаг|осталось|остаётся)[*_\s]*:[*_\s]*(.+)$/im;
/** «Решение владельца 29.12, дословно: «…»: важны сами слова, чьи они, видно в поручении. */
const QUOTED = /^(?:слова|решение|поручение)\s+(?:владельца|дмитрия)[^:«]*:\s*«?/i;

const say = (text) => text && (gist(text) ?? lead(text));
const marked = (text, mark) => say(text?.match(mark)?.[1]);
function clean(text) {
  if (!text || !QUOTED.test(text)) return text;
  const words = text.replace(QUOTED, "").trim();
  const open = words.split("«").length, close = words.split("»").length;
  return (close > open ? words.replace(/»(?=[^»]*$)/, "") : words).replace(/^\p{Ll}/u, (letter) => letter.toUpperCase());
}

/** Короткое поручение это сам шаг; у длинного первая понятная фраза говорит, зачем карточка. */
export function brief(card, item) {
  const order = card.full_brief || item.next_step, step = order && gist(order);
  const report = card.events.findLast((event) => event.kind === "progress" && !service(event))?.text;
  const goal = marked(order, GOAL) ?? (step ? null : clean(lead(order ?? "")));
  const action = ["check", "release"].includes(item.board_stage) ? item.board_action?.condition : null;
  const next = finished(item) ? null : marked(report, NEXT) ?? marked(order, NEXT) ?? step ?? action ?? null;
  return { goal: goal && !repeats(goal, item.title) ? goal : null, next: next && next !== goal ? next : null };
}

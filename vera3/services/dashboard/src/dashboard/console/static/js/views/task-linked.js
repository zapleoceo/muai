/** Связанные карточки в открытой карточке: зависимости с сервера, пачка и общий PR с доски (docs/console-board-cards.md). */
import { h } from "../dom.js";
import { store, taskKey } from "../store.js";
import { statusOf } from "../ui.js";
import { NEEDS, NEEDED, relations } from "./kanban-links.js";
import { unlink } from "./task-link-form.js";

const SHOWN = 6;
const WHY = { needs: NEEDS, blocks: NEEDED, related: "связана", duplicate: "эта карточка её дубль", duplicated_by: "дубль этой карточки" };
const STATUS = { open: ["в очереди", "neutral"], in_progress: ["в работе", "good"], blocked: ["заблокирована", "critical"],
  done: ["готово", "good"], cancelled: ["отменена", "neutral"] };

/** Простые данные, а не узлы: по ним экран понимает, что список изменился. */
export function linkedCards(card) {
  const items = store.get("tasks").items, own = taskKey(card.item), found = new Map();
  for (const other of card.linked ?? []) {
    const [word, tone] = STATUS[other.status] ?? [other.status, "neutral"];
    found.set(taskKey(other), { room: other.room, id: other.task_id, title: other.title, word, tone,
      number: other.number, relation: other.relation, why: [WHY[other.relation]] });
  }
  for (const [key, why] of relations([...items.values()]).get(own) ?? []) {
    const item = items.get(key), { word, tone } = statusOf(item);
    found.set(key, { ...found.get(key), room: item.room, id: item.task_id, title: item.title, word, tone,
      why: [...new Set([...(found.get(key)?.why ?? []), ...why])] });
  }
  return [...found.values()];
}

const row = (own, reload) => ({ room, id, title, word, tone, why, number, relation }) => h("li", { "data-key": room + ":" + id },
  h("a", { href: `#task:${encodeURIComponent(room)}:${encodeURIComponent(id)}` }, title),
  h("small", {}, h("span", { class: "status tone-" + tone }, word), " · " + why.join(", ")),
  relation && number ? unlink(own, { number, relation }, reload) : null);

export function linkedList(near, own, reload) {
  if (!near?.length) return null;
  const rows = near.map(row(own, reload)), rest = rows.splice(SHOWN);
  return h("section", { class: "task-linked", "data-key": "linked" }, h("h2", { class: "task-label" }, "Связанные карточки"),
    h("ul", { class: "bare" }, ...rows),
    rest.length ? h("details", { "data-key": "linked-rest" }, h("summary", {}, "ещё " + rest.length), h("ul", { class: "bare" }, ...rest)) : null);
}

/** Связки карточек доски: зависимость, одна пачка, общий PR. Правило и подсветка (docs/console-board-cards.md). */
import { taskKey } from "../store.js";

const NAMES = "АБВГДЕЖИКЛМНПРСТУФХЦШЭЮЯ";
/** Закрытый без слияния PR уже ничего не объединяет. */
const pulls = (item) => (item.revisions ?? []).filter((r) => r.state !== "closed").map((r) => `${r.repo} #${r.pr}`);

/** Что сосед значит для карточки. */
export const NEEDS = "блокирует эту карточку", NEEDED = "ждёт эту карточку";

/** Соседи каждой карточки: `Map(ключ → Map(ключ соседа → [причины]))`. Карточек без связей в ответе нет. */
export function relations(items) {
  const found = new Map(), known = new Map(items.map((item) => [taskKey(item), item]));
  const note = (from, to, why) => {
    if (!found.has(from)) found.set(from, new Map());
    const near = found.get(from);
    if (!near.has(to)) near.set(to, []);
    if (!near.get(to).includes(why)) near.get(to).push(why);
  };
  const shared = new Map();
  const share = (id, why, key) => {
    if (!shared.has(id)) shared.set(id, { why, keys: [] });
    shared.get(id).keys.push(key);
  };
  for (const [key, item] of known) {
    for (const id of item.depends_on ?? []) {
      const other = taskKey({ room: item.room, task_id: id });
      if (other === key || !known.has(other)) continue;
      note(key, other, NEEDS);
      note(other, key, NEEDED);
    }
    if (item.batch_id) share("batch:" + item.batch_id, "одна пачка", key);
    for (const pull of new Set(pulls(item))) share("pull:" + pull, "общий PR " + pull, key);
  }
  for (const { why, keys } of shared.values()) {
    for (const one of keys) for (const two of keys) if (one !== two) note(one, two, why);
  }
  return found;
}

/** Метка связки: карточки, которые связаны хотя бы через другую, получают одну букву. Старшая связка идёт первой. */
export function bundles(items, near = relations(items)) {
  const marks = new Map(), order = [...items].sort((a, b) => (a.created_at ?? "").localeCompare(b.created_at ?? "")
    || taskKey(a).localeCompare(taskKey(b)));
  let count = 0;
  for (const item of order) {
    const start = taskKey(item);
    if (marks.has(start) || !near.has(start)) continue;
    const group = [start];
    const mark = { name: NAMES[count] ?? String(count + 1), tone: count % 6 + 1, size: 0 };
    count += 1;
    marks.set(start, mark);
    for (const key of group) {
      for (const other of near.get(key).keys()) {
        if (marks.has(other)) continue;
        marks.set(other, mark);
        group.push(other);
      }
    }
    mark.size = group.length;
  }
  return marks;
}

/** Подсветка: под курсором, в фокусе или по нажатой метке видны карточка и её соседи, остальные приглушены. */
export function linkLight(board) {
  let near = new Map(), pinned = null, shown = null;
  const keyOf = (target) => target.closest?.("li[data-key]")?.dataset.key ?? null;
  function paint(key) {
    shown = near.has(key) ? key : near.has(pinned) ? pinned : null;
    board.toggleAttribute("data-linking", shown !== null);
    for (const row of board.querySelectorAll("li[data-key]")) {
      const { key: own } = row.dataset, side = own === shown ? "self" : near.get(shown)?.has(own) ? "near" : null;
      if (side) row.dataset.link = side;
      else delete row.dataset.link;
      row.querySelector(".klink")?.setAttribute("aria-pressed", String(own === pinned));
    }
  }
  const over = (event) => { const key = keyOf(event.target); if (key !== shown) paint(key); };
  // Касание подсвечивает только меткой: за нажатием на карточку сразу открывается она сама.
  board.addEventListener("pointerover", (event) => { if (event.pointerType !== "touch") over(event); });
  board.addEventListener("pointerleave", () => paint(null));
  board.addEventListener("focusin", (event) => { if (event.target.matches(":focus-visible")) over(event); });
  board.addEventListener("focusout", () => paint(null));
  return {
    pick(key) { pinned = pinned === key ? null : key; paint(key); },
    show(fresh) { near = fresh; paint(shown); },
  };
}

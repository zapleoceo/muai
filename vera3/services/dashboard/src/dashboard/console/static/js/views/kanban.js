/** Доска без переключателей: старая задача сверху, новая добавляется внизу колонки. */
import { h } from "../dom.js";
import { patchChildren } from "../patch.js";
import { duration, parseUtc } from "../format.js";
import { actorName, firstSentence, GROUPS, statusPill, statusText } from "../ui.js";

const TITLES = { me:"Ждут ответа", new:"Новые", work:"В работе", stuck:"Проблемы", done:"Готово" };
const COLUMNS = GROUPS.map(([id]) => [id, TITLES[id]]);
const created = item => item.created_at ? parseUtc(item.created_at).getTime() : NaN;
function oldestFirst(a, b) {
  const x = created(a), y = created(b);
  // Старый ответ API содержит возраст, но не точную отметку создания.
  if (Number.isFinite(x) && Number.isFinite(y) && x !== y) return x - y;
  return (b.age_s ?? -1) - (a.age_s ?? -1)
    || (a.room + ":" + a.task_id).localeCompare(b.room + ":" + b.task_id);
}

/** Вердикт сторожа карточек: «сделал бы» в observe, «сделал» в enforce. */
function janitorLine(item) {
  const j = item.janitor;
  if (!j) return null;
  const word = j.applied ? "Сторож сделал" : "Сторож сделал бы";
  return h("p", { class: "kmeta janitor" }, `${word}: ${j.verdict_label} — ${firstSentence(j.reason, 120)}`);
}

function card(item, open) {
  const go = () => open("task", { room: item.room, taskId: item.task_id });
  const facts = [
    h("span", { class: "badge" }, item.project || "без проекта"),
    statusPill(item),
    item.holder ? h("span", {}, `Держит ${actorName(item.holder)}`) : null,
    item.responsible ? h("span", {}, `Отвечает ${item.responsible}`) : null,
    item.age_s != null ? h("span", { class: "age" }, duration(item.age_s)) : null,
  ];
  return h("li", { "data-key": JSON.stringify([item.room, item.task_id]) }, h("div", {
    class: "kcard", role: "button", tabIndex: 0, title: item.state_label,
    "data-task": item.task_id, "data-area": item.area, onclick: go,
    onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } },
  }, h("p", { class: "title" }, item.title), h("p", { class: "kmeta" }, ...facts), janitorLine(item)));
}

function column([id, title], items, open) {
  return h("section", { class: "kcol", "data-column": id, "aria-label": title },
    h("h2", { class: "kcol-head" }, title, h("span", { class: "count" }, String(items.length))),
    items.length
      ? h("ul", { class: "kcards" }, ...items.map((item) => card(item, open)))
      : h("p", { class: "kempty", "aria-label": "пусто" }, "—"));
}

// Не строим сотни копий карточек при смене только заголовков и времени.
// Смена порядка, исполнителя или любых других данных идёт через обычную сверку.
function refreshText(col, items) {
  const set = (node, value) => {
    if (node.firstChild?.data !== value) {
      if (node.firstChild) node.firstChild.data = value;
      else node.textContent = value;
    }
  };
  const cards = col.querySelectorAll(".kcard");
  items.forEach((item, i) => {
    set(cards[i].querySelector(".title"), item.title);
    set(cards[i].querySelector(".status"), statusText(item));
    if (item.age_s != null) set(cards[i].querySelector(".age"), duration(item.age_s));
  });
}

function slaChip(sla, open) {
  const value = sla?.share_pct;
  const tooltip = value == null ? "Нет измерения SLA за последние сутки"
    : `${value}% задач приняты за ${sla.target_s} с или быстрее. Цель: ${sla.target_pct}%.`;
  return h("button", {type:"button", class:"ksla", title:tooltip, "aria-label":`SLA. ${tooltip}`,
    "data-tone":value == null ? "neutral" : value >= sla.target_pct ? "good" : "warning",
    onclick:() => open("sla")},
    h("span", {}, "SLA"), h("strong", {}, value == null ? "—" : `${value}%`));
}

export function kanbanBoard({ firstColumn = null } = {}) {
  const signatures = new WeakMap();
  function reveal(board) {
    if (!firstColumn || !COLUMNS.some(([id]) => id === firstColumn)) return;
    const target = board.querySelector(`[data-column="${firstColumn}"]`);
    firstColumn = null;
    if (target) queueMicrotask(() => target.scrollIntoView({block:"nearest", inline:"nearest"}));
  }

  function draw(groups, sla, open, mounted = null) {
    const prior = mounted?.querySelector(".board");
    const columns = COLUMNS.map((col, i) => {
      const items = [...(groups[col[0]] || [])].sort(oldestFirst);
      const signature = JSON.stringify(items.map(({ title, age_s, ...rest }) => [age_s != null, rest]));
      const existing = prior?.children[i];
      if (existing && signatures.get(existing) === signature) {
        refreshText(existing, items);
        return existing;
      }
      const next = column(col, items, open);
      signatures.set(next, signature);
      if (!existing) return next;
      patchChildren(existing, [...next.childNodes]);
      signatures.set(existing, signature);
      return existing;
    });
    if (prior) {
      const toolbar = mounted.querySelector(".kbar");
      patchChildren(toolbar, [slaChip(sla, open), toolbar.querySelector("[data-new-task]")]);
      reveal(prior);
      return [mounted.firstElementChild];
    }
    const board = h("div", {class:"board"}, ...columns);
    reveal(board);
    return [h("div", {class:"kanban"},
      h("div", {class:"toolbar kbar"}, slaChip(sla, open),
        h("button", {type:"button", class:"primary", "data-new-task":"", onclick:() => open("new-task")}, "Новая задача")),
      board)];
  }
  return { draw, aim: column => { firstColumn = column; } };
}

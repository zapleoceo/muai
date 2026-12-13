/** Канбан задач: пять колонок по стадии, область «работа / личное» и проект; выбор помнит браузер. */
import { areaSwitch, inArea, loadArea, saveArea } from "../area.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { agentName, firstSentence, statusOf } from "../ui.js";

const COLUMNS = [
  ["me", "Ждёт тебя"],
  ["new", "Новые"],
  ["work", "В работе"],
  ["stuck", "Застряло"],
  ["done", "Готово за 24 ч"],
];
const ALL_PROJECTS = "";
const NO_PROJECT = "__none__";
const STORE = "console.kanban";

/** «Новые» — никто не взял; остальное — группа статуса, как в сводке. */
function columnOf(item) {
  return item.state === "unassigned" ? "new" : statusOf(item).group;
}

function loadProject() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE)) ?? {};
    return typeof saved.project === "string" ? saved.project : ALL_PROJECTS;
  } catch {
    return ALL_PROJECTS;
  }
}

const projectOf = (item) => item.project || NO_PROJECT;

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
    item.holder ? h("span", {}, agentName(item.holder.agent)) : null,
    item.age_s !== null ? h("span", { class: "age" }, duration(item.age_s)) : null,
  ];
  return h("li", {}, h("div", {
    class: "kcard", role: "button", tabIndex: 0, title: item.state_label,
    "data-task": item.task_id, "data-area": item.area, onclick: go,
    onkeydown: (e) => { if (e.key === "Enter") go(); },
  }, h("p", { class: "title" }, item.title), h("p", { class: "kmeta" }, ...facts), janitorLine(item)));
}

/** total — полный счёт сервера, если список колонки обрезан (готово: DONE_LIMIT). */
function column([id, title], items, open, total = items.length) {
  const cut = total > items.length
    ? h("p", { class: "kmeta", "data-shown": "" }, `показано ${items.length} из ${total}`) : null;
  return h("section", { class: "kcol", "data-column": id, "aria-label": title },
    h("h2", { class: "kcol-head" }, title, h("span", { class: "count" }, String(total))),
    cut,
    items.length
      ? h("ul", { class: "kcards" }, ...items.map((item) => card(item, open)))
      : h("p", { class: "kempty", "aria-label": "пусто" }, "—"));
}

function projectFilter(items, prefs, change) {
  const names = [...new Set(items.map(projectOf))].sort((a, b) => a.localeCompare(b, "ru"));
  if (prefs.project !== ALL_PROJECTS && !names.includes(prefs.project)) names.push(prefs.project);
  const select = h("select", { "aria-label": "Проект", onchange: () => change({ project: select.value }) },
    h("option", { value: ALL_PROJECTS }, "Все проекты"),
    ...names.map((name) => h("option", { value: name }, name === NO_PROJECT ? "без проекта" : name)));
  select.value = prefs.project;
  return select;
}

/** Состояние доски живёт между перерисовками liveView: выбор, прокрутка колонок. */
export function kanbanBoard({ firstColumn = null } = {}) {
  let prefs = { area: loadArea(), project: loadProject() };
  let scrollLeft = 0;
  let scrolled = false;

  function change(next, reload) {
    if (next.area) {
      saveArea(next.area);
      reload();
      return;
    }
    prefs = { ...prefs, ...next };
    localStorage.setItem(STORE, JSON.stringify(prefs));
    reload();
  }

  function draw(groups, open, reload, doneDay = null) {
    // область общая со сводкой: перечитывается на каждой перерисовке
    prefs = { area: loadArea(), project: loadProject() };
    const every = Object.values(groups).flat();
    const inChosen = every.filter((item) => inArea(item, prefs.area));
    const shown = inChosen.filter((item) => prefs.project === ALL_PROJECTS || projectOf(item) === prefs.project);
    const set = (next) => change(next, reload);
    const board = h("div", { class: "board", onscroll: () => { scrollLeft = board.scrollLeft; } },
      ...COLUMNS.map((col) => {
        const items = shown.filter((item) => columnOf(item) === col[0]);
        // полный счёт сервера знает только область; с фильтром проекта — то, что видно
        const total = col[0] === "done" && prefs.project === ALL_PROJECTS && doneDay
          ? Math.max(doneDay[prefs.area] ?? items.length, items.length) : items.length;
        return column(col, items, open, total);
      }));
    queueMicrotask(() => {
      if (firstColumn && !scrolled) {
        scrolled = true;
        board.querySelector(`[data-column="${firstColumn}"]`)?.scrollIntoView({ block: "nearest", inline: "start" });
      } else {
        board.scrollLeft = scrollLeft;
      }
    });
    return [h("div", { class: "kanban" },
      h("div", { class: "toolbar kbar" }, areaSwitch(prefs.area, (area) => set({ area })), projectFilter(inChosen, prefs, set),
        // своя кнопка у доски: «Создать» в верхней панели на телефоне и планшете скрыт
        h("button", { type: "button", class: "primary", "data-new-task": "", onclick: () => open("new-task") }, "Новая задача")),
      board)];
  }

  /** Открыть доску на колонке (ссылка «и ещё N» со сводки): прокрутка — при следующей перерисовке. */
  function aim(column) {
    firstColumn = column;
    scrolled = false;
  }

  return { draw, aim };
}

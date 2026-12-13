/** Канбан задач: пять колонок по стадии, область «работа / личное» и проект; выбор помнит браузер. */
import { h } from "../dom.js";
import { duration } from "../format.js";
import { agentName, firstSentence, statusOf } from "../ui.js";

const COLUMNS = [
  ["me", "Ждёт тебя"],
  ["new", "Новые"],
  ["work", "В работе"],
  ["stuck", "Застряло"],
  ["done", "Готово (сегодня)"],
];
const AREAS = [["all", "Все"], ["work", "Работа"], ["personal", "Личное"]];
const ALL_PROJECTS = "";
const NO_PROJECT = "__none__";
const STORE = "console.kanban";

/** «Новые» — никто не взял; остальное — группа статуса, как в сводке. */
function columnOf(item) {
  return item.state === "unassigned" ? "new" : statusOf(item).group;
}

function loadPrefs() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE)) ?? {};
    return {
      area: AREAS.some(([id]) => id === saved.area) ? saved.area : "all",
      project: typeof saved.project === "string" ? saved.project : ALL_PROJECTS,
    };
  } catch {
    return { area: "all", project: ALL_PROJECTS };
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

function column([id, title], items, open) {
  return h("section", { class: "kcol", "data-column": id, "aria-label": title },
    h("h2", { class: "kcol-head" }, title, h("span", { class: "count" }, String(items.length))),
    items.length
      ? h("ul", { class: "kcards" }, ...items.map((item) => card(item, open)))
      : h("p", { class: "kempty", "aria-label": "пусто" }, "—"));
}

function areaSwitch(prefs, change) {
  return h("div", { class: "segmented", role: "group", "aria-label": "Область" },
    ...AREAS.map(([id, label]) => h("button", {
      type: "button", "data-area": id, "aria-pressed": String(prefs.area === id),
      onclick: () => change({ area: id }),
    }, label)));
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
  let prefs = loadPrefs();
  let scrollLeft = 0;
  let scrolled = false;

  function change(next, reload) {
    prefs = { ...prefs, ...next };
    if (next.area) prefs.project = ALL_PROJECTS;
    localStorage.setItem(STORE, JSON.stringify(prefs));
    reload();
  }

  function draw(groups, open, reload) {
    const every = Object.values(groups).flat();
    const inArea = every.filter((item) => prefs.area === "all" || item.area === prefs.area);
    const shown = inArea.filter((item) => prefs.project === ALL_PROJECTS || projectOf(item) === prefs.project);
    const set = (next) => change(next, reload);
    const board = h("div", { class: "board", onscroll: () => { scrollLeft = board.scrollLeft; } },
      ...COLUMNS.map((col) => column(col, shown.filter((item) => columnOf(item) === col[0]), open)));
    queueMicrotask(() => {
      if (firstColumn && !scrolled) {
        scrolled = true;
        board.querySelector(`[data-column="${firstColumn}"]`)?.scrollIntoView({ block: "nearest", inline: "start" });
      } else {
        board.scrollLeft = scrollLeft;
      }
    });
    return [h("div", { class: "kanban" },
      h("div", { class: "toolbar kbar" }, areaSwitch(prefs, set), projectFilter(inArea, prefs, set)),
      board)];
  }

  return { draw };
}

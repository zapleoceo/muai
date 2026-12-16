/** Канбан задач: пять колонок по стадии, область «работа / личное» и проект; выбор помнит браузер. */
import { AREAS, areaSwitch, inArea, loadArea, saveArea } from "../area.js";
import { h } from "../dom.js";
import { patchChildren } from "../patch.js";
import { duration } from "../format.js";
import { connectorAlerts } from "./connectors.js";
import { actorName, firstSentence, GROUPS as COLUMNS, statusOf, statusPill, statusText } from "../ui.js";

const ALL_PROJECTS = "";
const NO_PROJECT = "__none__";
const STORE = "console.kanban";

function loadProject() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE)) ?? {};
    return typeof saved.project === "string" ? saved.project : ALL_PROJECTS;
  } catch {
    return ALL_PROJECTS;
  }
}

// У «без проекта» собственный ключ даже при существующем проекте "__none__".
const projectKey = (name) => !name ? NO_PROJECT : name.startsWith("__") ? `__p:${name}` : name;
const projectOf = (item) => projectKey(item.project);
function projectName(key) {
  if (key === ALL_PROJECTS) return null;
  if (key === NO_PROJECT) return "";
  return key.startsWith("__p:") ? key.slice(4) : key;
}
export const selectedProject = () => projectName(loadProject());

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
    item.age_s !== null ? h("span", { class: "age" }, duration(item.age_s)) : null,
  ];
  return h("li", { "data-key": JSON.stringify([item.room, item.task_id]) }, h("div", {
    class: "kcard", role: "button", tabIndex: 0, title: item.state_label,
    "data-task": item.task_id, "data-area": item.area, onclick: go,
    onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } },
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
    if (item.age_s !== null) set(cards[i].querySelector(".age"), duration(item.age_s));
  });
}

function projectFilter(items, prefs, change, projects) {
  const keys = [...items.map(projectOf), ...Object.keys(projects).map(projectKey)];
  const names = [...new Set(keys)].sort((a, b) => a.localeCompare(b, "ru"));
  if (prefs.project !== ALL_PROJECTS && !names.includes(prefs.project)) names.push(prefs.project);
  const select = h("select", { "aria-label": "Проект", "data-value": prefs.project,
    onchange: () => change({ project: select.value }) },
    h("option", { value: ALL_PROJECTS }, "Все проекты"),
    ...names.map((name) => h("option", { value: name }, projectName(name) || "без проекта")));
  select.value = prefs.project;
  return select;
}

function filterHint(prefs, every, shown, reset) {
  const filtered = prefs.area !== "all" || prefs.project !== ALL_PROJECTS;
  const active = (item) => statusOf(item).group !== "done";
  if (shown.some(active)) return null;
  const total = every.filter(active).length;
  if (!filtered && shown.length) return null;
  const labels = [];
  if (prefs.area !== "all") labels.push(AREAS.find(([id]) => id === prefs.area)[1]);
  if (prefs.project) labels.push(projectName(prefs.project) || "Без проекта");
  return h("div", { class: "kfilter-hint", role: "status" },
    h("div", {}, h("strong", {}, total ? "Фильтры скрыли все открытые задачи" :
      filtered && !shown.length ? "По этим фильтрам задач нет" : "Открытых задач нет"),
      filtered && h("div", {}, labels.join(" · "), total ? " · Всего открыто " + total : "")),
    filtered && h("button", { type: "button", class: "primary", onclick: reset }, "Сбросить фильтры"));
}

function columnOffset(board, index) {
  return index * (board.scrollWidth - board.clientWidth) / (board.children.length - 1);
}

/** Свайп и кнопки листают одни и те же колонки, статус карточек не меняется. */
function navigation(board) {
  const cols = [...board.children];
  const jump = (index) => {
    if (cols[index]) board.scrollLeft = columnOffset(board, index);
    sync();
  };
  const select = h("select", { "aria-label": "Колонка доски", onchange: () => jump(select.selectedIndex) },
    ...COLUMNS.map(([id, name], i) => h("option", { value: id },
      name + " · " + cols[i].querySelector(".count").textContent)));
  const prev = h("button", { type: "button", "aria-label": "Предыдущая колонка",
    onclick: () => jump(select.selectedIndex - 1) }, "‹");
  const next = h("button", { type: "button", "aria-label": "Следующая колонка",
    onclick: () => jump(select.selectedIndex + 1) }, "›");
  const nav = h("div", { class: "kjump" }, prev, select, next);
  function sync() {
    // При открытой карточке контейнер доски скрыт. Нулевая ширина не означает
    // переход к первой колонке или исчезновение панели навигации.
    if (!board.clientWidth) return;
    const range = board.scrollWidth - board.clientWidth;
    nav.hidden = range < 2;
    const index = nav.hidden ? 0 : Math.round((cols.length - 1) * board.scrollLeft / range);
    select.selectedIndex = index;
    cols.forEach((col, i) => col.classList.toggle("current", !nav.hidden && i === index));
    prev.disabled = index === 0;
    next.disabled = index === cols.length - 1;
  }
  board.addEventListener("scroll", sync, { passive: true });
  const observer = new ResizeObserver(() => {
    if (!board.isConnected) observer.disconnect();
    else sync();
  });
  queueMicrotask(() => { if (board.isConnected) observer.observe(board); });
  return nav;
}

/** Состояние доски живёт между перерисовками liveView: выбор, прокрутка колонок. */
export function kanbanBoard({ firstColumn = null } = {}) {
  let prefs = { area: loadArea(), project: loadProject() };
  let scrollLeft = 0;
  let scrolled = false;
  const signatures = new WeakMap();

  function change(next, reload) {
    scrolled = false;
    firstColumn = null;
    if (next.area) {
      saveArea(next.area);
      return;
    }
    prefs = { ...prefs, ...next };
    localStorage.setItem(STORE, JSON.stringify(prefs));
    reload();
  }

  function draw(groups, open, reload, doneCount, projects = {}, mounted = null) {
    // область общая со сводкой: перечитывается на каждой перерисовке
    prefs = { area: loadArea(), project: loadProject() };
    const every = Object.values(groups).flat();
    const inChosen = every.filter((item) => inArea(item, prefs.area));
    const shown = inChosen.filter((item) => prefs.project === ALL_PROJECTS || projectOf(item) === prefs.project);
    const set = (next) => change(next, reload);
    const hint = filterHint(prefs, every, shown, () => set({ area: "all" }));
    const prior = mounted?.querySelector(".board");
    const columns = COLUMNS.map((col, i) => {
      const items = shown.filter((item) => statusOf(item).group === col[0]);
      const total = col[0] === "done" ? Math.max(doneCount ?? 0, items.length) : items.length;
      const signature = JSON.stringify([total, items.map(({ title, age_s, ...rest }) => [age_s !== null, rest])]);
      const existing = prior?.children[i];
      if (existing && signatures.get(existing) === signature) {
        refreshText(existing, items);
        return null;
      }
      const next = column(col, items, open, total);
      signatures.set(next, signature);
      return next;
    });
    if (mounted) {
      // Обновляем только данные очереди. Соседние виджеты со своими запросами
      // и наблюдатель прокрутки доски остаются на месте.
      const toolbar = mounted.querySelector(".kbar");
      const previousHint = mounted.querySelector(".kfilter-hint");
      if (!hint) previousHint?.remove();
      else if (!previousHint) toolbar.after(hint);
      else if (hint.textContent !== previousHint.textContent) previousHint.replaceWith(hint);
      patchChildren(toolbar, [areaSwitch(prefs.area, (area) => set({ area })),
        projectFilter(inChosen, prefs, set, projects), toolbar.querySelector("[data-new-task]")]);
      const board = mounted.querySelector(".board");
      const options = mounted.querySelector(".kjump select").options;
      columns.forEach((col, i) => {
        if (!col) return;
        const label = COLUMNS[i][1] + " · " + col.querySelector(".count").textContent;
        if (options[i].textContent !== label) options[i].textContent = label;
        patchChildren(board.children[i], [...col.childNodes]);
        signatures.set(board.children[i], signatures.get(col));
      });
      return [mounted.firstElementChild];
    }
    const board = h("div", { class: "board", onscroll: () => { if (board.clientWidth) scrollLeft = board.scrollLeft; } },
      ...columns);
    queueMicrotask(() => {
      if (!board.isConnected) return;
      if (!scrolled && firstColumn) {
        board.querySelector(`[data-column="${firstColumn}"]`)?.scrollIntoView({ block: "nearest", inline: "start" });
      } else if (!scrolled && getComputedStyle(board).scrollSnapType !== "none") {
        // При прямом открытии на телефоне первая колонка часто пуста.
        const first = [...board.children].findIndex((col) => col.querySelector(".kcard"));
        board.scrollLeft = columnOffset(board, Math.max(first, 0));
      } else {
        board.scrollLeft = scrollLeft;
      }
      scrolled = true;
      scrollLeft = board.scrollLeft;
    });
    return [h("div", { class: "kanban" },
      h("div", { class: "toolbar kbar" }, areaSwitch(prefs.area, (area) => set({ area })), projectFilter(inChosen, prefs, set, projects),
        // своя кнопка у доски: «Создать» в верхней панели на телефоне и планшете скрыт
        h("button", { type: "button", class: "primary", "data-new-task": "", onclick: () => open("new-task") }, "Новая задача")),
      hint,
      prefs.area !== "work" && [ALL_PROJECTS, "Vera"].includes(prefs.project) && connectorAlerts(open),
      navigation(board), board)];
  }

  /** Открыть доску на колонке (ссылка «и ещё N» со сводки): прокрутка — при следующей перерисовке. */
  function aim(column) {
    firstColumn = column;
    scrolled = false;
  }

  return { draw, aim };
}

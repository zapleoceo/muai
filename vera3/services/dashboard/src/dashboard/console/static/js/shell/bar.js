/** Верхняя панель Vera OS: меню «Vera OS» (приложения и выход), окна, «Создать», точка живых
 * обновлений `[data-live-status]`, поиск (Ctrl/⌘ + K), тема, справка и часы. */
import { editAgent } from "../views/agents.js";
import { newTask } from "../views/office.js";
import { back, box, button, empty, getStored, h, input, mark, modal, remember, span, sub, tool } from "../kit.js";
import { APPS, menuSections } from "../apps.js";
import { paintStatus } from "../live.js";
import { executorLabels } from "../ui.js";
import { signOut, signOutEverywhere } from "../signout.js";
import { repaintIcons } from "../library.js";
import { routeMap } from "./route-map.js";

const CLOCK_MS = 15000;

export function topBar(ctx) {
  const bar = document.getElementById("bar");
  const pop = document.getElementById("popover");
  let popupAnchor;

  function dismissPopup(restoreFocus = false) {
    pop.hidden = true;
    popupAnchor?.setAttribute("aria-expanded", "false");
    if (restoreFocus) popupAnchor?.focus();
    popupAnchor = null;
  }

  function popup(e, items) {
    const anchor = e.currentTarget;
    if (popupAnchor === anchor) return dismissPopup(true);
    dismissPopup();
    const rect = anchor.getBoundingClientRect();
    popupAnchor = anchor;
    anchor.setAttribute("aria-expanded", "true");
    pop.hidden = false;
    pop.replaceChildren(...items.map(([title, key, fn, art]) => button(title, () => { dismissPopup(true); fn(); }, "item", key, art)));
    pop.style.left = `${Math.max(6, Math.min(rect.left, innerWidth - pop.offsetWidth - 6))}px`;
    pop.style.top = `${bar.getBoundingClientRect().bottom + 5}px`;
    if (e.detail === 0) pop.querySelector("button")?.focus();
  }

  pop.addEventListener("keydown", (e) => {
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
    const items = [...pop.querySelectorAll("button")];
    const index = items.indexOf(document.activeElement);
    const next = e.key === "Home" ? 0 : e.key === "End" ? items.length - 1
      : (index + items.length + (e.key === "ArrowDown" ? 1 : -1)) % items.length;
    e.preventDefault();
    items[next]?.focus();
  });

  const appItems = () => Object.entries(APPS).map(([id, app]) => [app.title, app.symbol, () => ctx.open(id), `app:${id}`]);
  const newTaskItem = ["Новая задача", "tasks", () => { if (!ctx.focus()) ctx.open("office", "tasks"); newTask(ctx); }, "do:new-task"];
  const apps = (e) => popup(e, [...(createMenu.getClientRects().length ? [] : [newTaskItem]),
    ...appItems(), ["Выйти", "exit", signOut, "do:exit"],
    ["Выйти везде", "exit", signOutEverywhere, "do:exit"]]);

  function search() {
    if (!ctx.focus()) ctx.open("office");
    const q = input("Разделы, задачи, агенты", { type: "search", "aria-label": "Поиск" });
    const results = box("");
    modal("Быстрый поиск", box("stack", q, results));
    q.focus();
    let tasks = [];
    let agents = [], sessions = [];
    function filter() {
      const term = q.value.toLowerCase().trim();
      const sections = Object.entries(APPS).flatMap(([id, app]) =>
        menuSections(id, ctx.agents.some(a => a.active)).map(([key, name, sym]) => [`${app.title} · ${name}`, sym, () => ctx.open(id, key), key]));
      const matches = [["Рабочий стол", "overview", ctx.reveal, "do:desktop"], ...appItems(), ...sections,
        ...sessions.map((e) => [e.label, "exec", () => ctx.openExecutor(e)]),
        ...agents.map((a) => [`${a.name} · ${a.zone || a.model}`, "team", () => ctx.openAgent({ profile: a.agent_def_id, search: a.name })]),
        ...tasks.map((t) => [t.title || t.task_id, "tasks", () => ctx.task(t.room, t.task_id)])]
        .filter(([title]) => title.toLowerCase().includes(term));
      results.replaceChildren(...matches.slice(0, 30).map(([title, key, fn, art]) => button(title, () => { back(); fn(); }, "item", key, art)));
      if (!matches.length) results.append(empty("Совпадений нет"));
    }
    q.oninput = filter;
    q.onkeydown = (e) => { if (e.key === "Enter") results.querySelector("button")?.click(); };
    filter();
    Promise.allSettled([ctx.teamData(), ctx.load("overview"), ctx.load("queue?tab=active")]).then(([roster, office, active]) => {
      agents = roster.value?.agents || [];
      sessions = executorLabels(office.value?.executors || []);
      tasks = active.value?.items || [];
      if (q.isConnected) filter();
    });
  }

  function paintTheme(dark) {
    document.body.classList.toggle("dark", dark);
    theme.setAttribute("aria-pressed", String(dark));
    window.paintThemeColor?.();
    repaintIcons();
  }

  function toggleTheme() {
    const dark = !document.body.classList.contains("dark");
    paintTheme(dark);
    remember("dark", dark);
  }

  function windows(e) {
    popup(e, [["Сбросить размеры", "windows", ctx.reset, "do:reset"], ["Показать рабочий стол", "min", ctx.reveal, "do:desktop"],
      ...Array.from(ctx.windows, ([id]) => [APPS[id].title, APPS[id].symbol, () => ctx.open(id), `app:${id}`])]);
  }

  function help() {
    if (!ctx.focus()) ctx.open("office");
    modal("Справка", routeMap(ctx), h("details", { class: "desk-guide" },
      h("summary", {}, "Окна и клавиши Vera OS"), box("stack",
      h("p", {}, "Док находится снизу. Разделы приложения слева, в узком окне — над содержимым."),
      h("p", {}, "На компьютере перетаскивайте окно за заголовок и меняйте размер за правый нижний угол. На этих элементах работают и клавиши со стрелками. Двойной щелчок по заголовку разворачивает окно."),
      h("p", {}, "Ctrl + K или ⌘ + K открывает поиск. Esc возвращает на шаг назад. Адрес раздела или задачи — в строке браузера, им можно поделиться."),
      sub("Зелёная точка рядом с часами означает, что Пульт получает обновления."))));
  }

  const clock = h("time", { id: "clock" });
  const tick = () => {
    const now = new Date();
    clock.textContent = now.toLocaleString("ru", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }).replace(",", "");
    clock.dateTime = now.toISOString();
  };
  const logo = button("Vera OS", apps, "brand");
  logo.prepend(mark());
  const create = (e) => popup(e, [
    newTaskItem,
    ["Новый агент", "plus", () => { ctx.open("team", "agents-live"); editAgent(ctx); }, "do:new-agent"]]);
  const theme = tool("Тёмная тема", "moon", toggleTheme);
  const windowMenu = button("Окна", windows);
  const createMenu = button("Создать", create, "wide");
  for (const trigger of [logo, windowMenu, createMenu]) {
    trigger.setAttribute("aria-controls", pop.id);
    trigger.setAttribute("aria-expanded", "false");
  }
  bar.append(logo, tool("Рабочий стол", "overview", ctx.reveal), windowMenu, createMenu,
    span("", "space"), h("span", { "data-live-status": "" }),
    tool("Поиск · Ctrl + K", "search", search), theme, tool("Справка", "help", help), clock);
  paintStatus(bar);
  tick();
  setInterval(tick, CLOCK_MS);
  paintTheme(getStored("dark", true) !== false);
  document.addEventListener("pointerdown", (e) => {
    if (!pop.contains(e.target) && !popupAnchor?.contains(e.target)) dismissPopup();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const tip = document.querySelector("body > .tip[role=tooltip]:not([hidden])");
      if (tip && pop.hidden && !document.querySelector("dialog[open]")) {
        tip.hidden = true;
        return;
      }
      if (pop.hidden) back();
      else dismissPopup(true);
    }
    if ((e.ctrlKey || e.metaKey) && e.code === "KeyK") {
      e.preventDefault();
      search();
    }
  });
}

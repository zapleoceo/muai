/** Верхняя панель Vera OS: меню «Vera OS» (приложения и выход), окна, «Создать», точка живых
 * обновлений `[data-live-status]`, поиск (Ctrl/⌘ + K), тема, справка и часы. */
import { editAgent } from "../../studio/agents.js";
import { newTask } from "../../studio/office.js";
import { back, box, button, empty, getStored, h, hide, input, mark, modal, remember, span, sub, tool } from "../../studio/ui.js";
import { APPS, menuSections } from "../apps.js";
import { paintStatus } from "../live.js";
import { executorLabels } from "../ui.js";
import { signOut } from "../signout.js";

const CLOCK_MS = 15000;

export function topBar(ctx) {
  const bar = document.getElementById("bar");
  const pop = document.getElementById("popover");

  function popup(e, items) {
    const rect = e.currentTarget.getBoundingClientRect();
    pop.hidden = false;
    pop.replaceChildren(...items.map(([title, key, fn]) => button(title, () => { pop.hidden = true; fn(); }, "item", key)));
    pop.style.left = `${Math.max(6, Math.min(rect.left, innerWidth - pop.offsetWidth - 6))}px`;
    pop.style.top = "41px";
  }

  const appItems = () => Object.entries(APPS).map(([id, app]) => [app.title, app.symbol, () => ctx.open(id)]);
  const apps = (e) => popup(e, [...appItems(), ["Выйти", "exit", signOut]]);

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
        menuSections(id, ctx.agents.some(a => a.active)).map(([key, name, sym]) => [`${app.title} · ${name}`, sym, () => ctx.open(id, key)]));
      const matches = [["Рабочий стол", "overview", ctx.reveal], ...appItems(), ...sections,
        ...sessions.map(({ label }) => [label, "exec", () => {
          ctx.openExecutor(label);
        }]),
        ...agents.map((a) => [`${a.name} · ${a.zone || a.model}`, "team", () => { ctx.open("team", "people"); ctx.profile(a); }]),
        ...tasks.map((t) => [t.title || t.task_id, "tasks", () => ctx.task(t.room, t.task_id)])]
        .filter(([title]) => title.toLowerCase().includes(term));
      results.replaceChildren(...matches.slice(0, 30).map(([title, key, fn]) => button(title, () => { hide(); fn(); }, "item", key)));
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

  function toggleTheme() {
    document.body.classList.toggle("dark");
    remember("dark", document.body.classList.contains("dark"));
  }

  function windows(e) {
    popup(e, [["Сбросить размеры", "windows", ctx.reset], ["Свернуть окно", "min", ctx.reveal],
      ...Array.from(ctx.windows, ([id]) => [APPS[id].title, APPS[id].symbol, () => ctx.open(id)])]);
  }

  function help() {
    if (!ctx.focus()) ctx.open("office");
    modal("Vera OS", box("stack",
      h("p", {}, "Приложения — в доке внизу, разделы — слева в окне (на телефоне — строкой сверху). Окно перемещается за заголовок и растягивается за правый нижний угол; двойной щелчок по заголовку разворачивает его."),
      h("p", {}, "Ctrl + K или ⌘ + K открывает поиск. Esc возвращает на шаг назад. Адрес раздела или задачи — в строке браузера, им можно поделиться."),
      sub("Точка рядом с часами — живые обновления: зелёная — на связи.")));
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
    ["Новая задача", "tasks", () => { ctx.open("office", "tasks"); newTask(ctx); }],
    ["Новый агент", "plus", () => { ctx.open("team", "people"); editAgent(ctx); }]]);
  bar.append(logo, tool("Рабочий стол", "overview", ctx.reveal), button("Окна", windows), button("Создать", create, "wide"),
    span("", "space"), h("span", { "data-live-status": "" }),
    tool("Поиск · Ctrl + K", "search", search), tool("Сменить тему", "moon", toggleTheme), tool("Справка", "help", help), clock);
  paintStatus(bar);
  tick();
  setInterval(tick, CLOCK_MS);
  document.body.classList.toggle("dark", getStored("dark", false));
  document.addEventListener("pointerdown", (e) => { if (!pop.contains(e.target)) pop.hidden = true; });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (pop.hidden) back();
      else pop.hidden = true;
    }
    if ((e.ctrlKey || e.metaKey) && e.code === "KeyK") {
      e.preventDefault();
      search();
    }
  });
}

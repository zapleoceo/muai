/** Вкладка «Подключения»: серверы хаба MCP по категориям и источники Офиса на одном экране.
 * Права агентов здесь не меняются, только состояние и настройка серверов. */
import { api, box, button, h, sub, toast } from "../kit.js";
import { invalidate } from "../store.js";
import { connectorsView } from "./connectors.js";
import {
  addCategory, addConnector, hubConnectionStatus, hubLoginButton, hubNeedsSetup, hubSwitch, openHubConnector,
} from "./vera-hub-edit.js";

/** Серверы личного хаба, сгруппированные по категориям каталога. Без категории — отдельной группой в конце. */
export function hubGroups(data) {
  const personal = (data?.upstreams || []).filter(u => u.personal_hub !== false);
  const titles = new Map((data?.categories || []).map(c => [c.id, c.title]));
  const groups = new Map([...titles.keys()].map(id => [id, []]));
  for (const u of personal) {
    const id = titles.has(u.category_id) ? u.category_id : "";
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(u);
  }
  return [...groups].filter(([, rows]) => rows.length)
    .map(([id, rows]) => [titles.get(id) || "Без категории", rows]);
}

function checkButton(u, done) {
  if (!u.enabled || hubNeedsSetup(u)) return null;
  const check = button("Проверить сейчас", async () => {
    check.disabled = true;
    try {
      await api("hub/check", { project: u.project, slug: u.slug });
      await done();
    } catch (error) { toast(error.message); }
    finally { check.disabled = false; }
  }, "plain");
  return check;
}

function hubSection(ctx) {
  const node = h("section", { class: "connector-page", "data-section": "hub", "aria-label": "Серверы хаба MCP" });
  let latest = 0;
  async function load(fresh = false) {
    const request = ++latest;
    if (fresh) invalidate();
    try {
      const data = await api("vera/hub/admin");
      if (request !== latest) return;
      const groups = hubGroups(data);
      const row = u => h("li", { "data-key": u.id },
        box("row between wrap",
          box("copy", h("b", {}, u.title || u.slug), sub(`${u.project}/${u.slug} · ${u.transport}`)),
          hubConnectionStatus(u),
          box("toolbar", u.login && hubLoginButton(u), checkButton(u, () => load(true)),
            button("Подключить", () => openHubConnector(u, () => load(true)), "plain"),
            hubSwitch(u, () => load(true)))));
      const waiting = groups.flatMap(([, rows]) => rows).filter(hubNeedsSetup).length;
      node.replaceChildren(
        box("row between wrap", h("h2", { tabIndex: -1 }, "Серверы хаба MCP"),
          box("toolbar", button("Добавить сервер", () => addConnector(() => load(true)), "primary"),
            button("Добавить категорию", () => addCategory(() => load(true)), "plain"),
            button("Доступ агентов", () => ctx.open("connector-access"), "plain"))),
        sub(waiting ? `Требуют настройки: ${waiting}. Доступ агентам выдаётся во вкладке «Доступ агентов».`
          : "Доступ агентам выдаётся во вкладке «Доступ агентов»."),
        ...groups.map(([title, rows]) => box("stack", h("h3", {}, title), h("ul", { class: "rows" }, ...rows.map(row)))),
        !groups.length && sub("Серверов нет"));
    } catch (error) {
      if (request === latest) node.replaceChildren(h("h2", {}, "Серверы хаба MCP"),
        h("p", { class: "error", role: "alert" }, error.message),
        button("Повторить", () => load(), "plain"));
    }
  }
  node.dataset.hubLive = "";
  node.addEventListener("hubchange", () => load());
  return { node, load, ready: load() };
}

export function connectorsHubView(root, ctx) {
  const hub = hubSection(ctx);
  const sources = h("div", { "data-section": "sources" });
  root.replaceChildren(sources);
  const view = connectorsView(sources, ctx);
  // Под общим заголовком и списком источников, до блоков сайтов и пробуждения Дуэта,
  // которые экран источников добавляет в конец.
  sources.firstElementChild.after(hub.node);
  function reveal(key) {
    if (key !== "hub") return;
    const title = hub.node.querySelector("h2");
    title?.focus({ preventScroll: true });
    hub.node.scrollIntoView({ block: "start" });
  }
  if (ctx.params?.key === "hub") hub.ready.then(() => reveal("hub"));
  return {
    refresh(options) {
      if (!options?.keepInput) hub.load();
      return view.refresh(options);
    },
    aim(params) {
      if (params?.key === "hub") return hub.load().then(() => reveal("hub"));
      return view.aim(params);
    },
  };
}

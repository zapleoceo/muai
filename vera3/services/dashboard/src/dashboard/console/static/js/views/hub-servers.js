/** Серверы MCP на экране «Подключения»: по категориям, с состоянием, проверкой и включением. */
import { api } from "../api.js";
import { box, button, errorPanel, h, icon, input, sub, stamp, toast } from "../kit.js";
import { patchChildren } from "../patch.js";
import { hubData, invalidate } from "../store.js";
import { addCategory, addConnector, agentForm, hubConnectionStatus, hubNeedsSetup, hubSwitch, loginButton,
  openHubConnector, rotateHubToken } from "./vera-hub-edit.js";

const named = (control, title) => { control.setAttribute("aria-label", control.textContent + " " + title); return control; };

function checkButton(item, reload) {
  if (!item.enabled || hubNeedsSetup(item)) return null;
  const check = button("Проверить сейчас", async () => {
    check.disabled = true;
    try {
      await api.hubCheck(item.project, item.slug);
      await reload();
    } catch (error) { toast(error.message, "error"); }
    finally { check.disabled = false; }
  }, "plain");
  return named(check, item.title);
}

function server(item, reload, open) {
  const facts = [item.checked_at && "Проверка " + stamp(item.checked_at),
    item.last_ok_at && "Последний успех " + stamp(item.last_ok_at),
    item.tools != null && "Инструментов " + item.tools, item.error];
  return h("li", {class:"record vera-endpoint", "data-key":item.id}, icon("links"),
    box("copy", h("b", {}, item.title), sub(facts.filter(Boolean).join(" · "))), hubConnectionStatus(item),
    box("toolbar", item.enabled && item.login && item.state === "no_secret" && item.row_id && loginButton({id:item.row_id}),
      checkButton(item, reload), named(button("Подключить", () => openHubConnector(item, reload), "plain"), item.title),
      hubSwitch(item, reload),
      named(button("Кому доступен", () => open("agent-access", {key:"connector:" + item.id}), "text"), item.title)));
}

function client(row, reload, open) {
  return h("li", {class:"record vera-endpoint", "data-key":"client:" + row.id},
    box("copy", h("b", {}, row.name), sub(`${row.enabled ? "Включён" : "Выключен"} · токен ${row.token_prefix}…`)),
    box("toolbar", named(button("Доступ", () => open("agent-access", {key:"client:" + row.id}), "plain"), row.name),
      named(button("Изменить", () => agentForm(row, reload), "plain"), row.name),
      named(button("Новый токен", () => rotateHubToken(row, reload), "plain"), row.name)));
}

export function hubServers(ctx) {
  const list = h("div", {class:"stack"}, sub("Проверяем серверы…"));
  const clients = h("ul", {class:"rows"});
  const people = h("details", {class:"tile", hidden:true}, h("summary", {}, "Внешние агенты и токены"),
    box("toolbar", button("Добавить агента", () => agentForm(null, name => { void refresh(); ctx.open("agent-access", {name}); }), "plain")),
    clients);
  const title = h("h2", {tabIndex:-1}, "Серверы MCP");
  const search = input("Найти сервер", {type:"search", "aria-label":"Поиск серверов"});
  let version = 0, groups = [];

  function paint() {
    const text = search.value.trim().toLowerCase();
    const found = groups.map(group => ({...group, rows:group.rows.filter(row => (row.title + " " + row.id).toLowerCase().includes(text))}))
      .filter(group => group.rows.length);
    patchChildren(list, found.length ? found.map(({title, rows}) => h("section", {class:"stack", "data-key":title},
      h("h3", {}, title), h("ul", {class:"rows"}, ...rows.map(row => server(row, refresh, ctx.open)))))
      : [sub(text ? "Совпадений нет." : "Серверов пока нет.")], true);
  }
  search.oninput = paint;

  async function refresh({live = false} = {}) {
    const current = ++version;
    if (!live) invalidate();
    try {
      // Номера строк нужны только входу через браузер: без них остальной список работает.
      const [status, admin] = await Promise.all([hubData(), api.hubAgents().catch(() => null)]);
      if (current !== version) return;
      const ids = new Map((admin?.upstreams || []).map(row => [row.project + "/" + row.slug, row.id]));
      groups = (status?.categories || []).map(group => ({title:group.title || "Без категории", rows:group.connectors.map(row => {
        const [project, slug] = row.id.split("/");
        return {...row, title:row.title || slug, project, slug, row_id:ids.get(row.id)};
      })}));
      paint();
      patchChildren(clients, admin ? (admin.agents || []).map(row => client(row, refresh, ctx.open))
        : [h("li", {}, "Клиенты Хаба не загрузились. Обновите раздел.")], true);
      people.hidden = false;
    } catch (error) {
      if (current === version) list.replaceChildren(errorPanel(error, () => refresh()));
    }
  }

  const node = h("section", {class:"vera-page stack", "data-section":"hub", "data-hub-live":""},
    box("row between wrap", title, box("toolbar",
      button("Добавить сервер", () => addConnector(refresh), "primary"),
      button("Добавить категорию", () => addCategory(refresh), "plain"))), search, list, people);
  node.addEventListener("hubchange", () => refresh({live:true}));
  const ready = refresh({live:true});
  return {node, refresh, ready, reveal() {
    title.focus({preventScroll:true});
    title.scrollIntoView({block:"start"});
  }};
}

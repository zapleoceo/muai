/** Серверы MCP и внешние агенты «Коннекторов»: строки по категориям и карточки с проверкой и включением. */
import { api } from "../api.js";
import { byStatus, STATUS } from "../connector-states.js";
import { box, button, h, stamp, sub, toast } from "../kit.js";
import { patchChildren } from "../patch.js";
import { hubData, invalidate } from "../store.js";
import { plural } from "../ui.js";
import { facts, statusMark } from "./connectorRow.js";
import { agentForm, hubNeedsSetup, hubStatus, hubSwitch, loginButton, openHubConnector, rotateHubToken } from "./vera-hub-edit.js";

/** Один сервис — одна строка: он стоит в «Моих аккаунтах», его сервер — внутри той же карточки. */
export const SERVER_OF = {threads:"vera/threads", instagram:"vera/instagram", telegram:"personal/telegram",
  gmail:"personal/google", sites:"vera/cloudflare"};
const ACCOUNTS = Object.values(SERVER_OF);

function checkButton(item, reload) {
  const check = button("Проверить сервер", async () => {
    check.disabled = true;
    try {
      await api.hubCheck(item.project, item.slug);
      await reload();
    } catch (error) { toast(error.message, "error"); }
    finally { check.disabled = false; }
  }, "plain");
  return check;
}

function client(row, reload, open) {
  return h("li", {class:"cn-entry", "data-key":"client:" + row.id},
    box("copy", h("b", {}, row.name), sub(`${row.enabled ? "Включён" : "Выключен"} · токен ${row.token_prefix}…`)),
    box("toolbar", button("Доступ", () => open("agent-access", {key:"client:" + row.id}), "plain"),
      button("Изменить", () => agentForm(row, reload), "plain"),
      button("Новый токен", () => rotateHubToken(row, reload), "plain")));
}

export function hubServers(ctx, page) {
  let version = 0, groups = [], agents, message = "Проверяем серверы…";
  const hub = {refresh, message:() => message, items:() => groups.flatMap(group => group.rows)
    .filter(row => !ACCOUNTS.includes(row.id)).map(server).sort(byStatus),
  server(id) {
    const row = groups.flatMap(group => group.rows).find(item => item.id === id);
    return row && server(row);
  },
  clients:() => ({key:"clients", title:"Внешние агенты и токены", symbol:"lock", owner:hub,
    sub:agents ? agents.length + " " + plural(agents.length, "агент", "агента", "агентов") : "Кто подключён к Хабу",
    draw:body => patchChildren(body, [agents
      ? h("ul", {class:"cn-list", "aria-label":"Внешние агенты"}, ...agents.map(row => client(row, refresh, ctx.open)))
      : h("p", {}, "Клиенты Хаба не загрузились. Обновите раздел."),
    box("toolbar", button("Добавить агента", () => agentForm(null, name => { void refresh(); ctx.open("agent-access", {name}); }), "primary"))], true)})};
  function server(item) {
    const [status, text] = hubStatus(item), login = status === "login" && item.login && item.row_id;
    const tools = item.tools == null ? "Сервер MCP" : item.tools + " " + plural(item.tools, "инструмент", "инструмента", "инструментов");
    const sub = status === "down" ? (item.last_ok_at ? "Работал " + stamp(item.last_ok_at) : "Нет ответа")
      : status === "checking" || (status === "login" && !item.login) ? text : tools;
    const details = () => [facts([["Проверка", item.checked_at ? stamp(item.checked_at) : "Ещё не было"],
        ...(item.last_ok_at ? [["Последний успех", stamp(item.last_ok_at)]] : []),
        ...(item.tools == null ? [] : [["Инструментов", item.tools]]),
        ["Категория", item.category]]),
      box("toolbar", login && loginButton({id:item.row_id}), !item.enabled && hubSwitch(item, refresh),
        item.enabled && !hubNeedsSetup(item) && checkButton(item, refresh),
        button(status === "login" && !login ? "Подключить" : "Настроить", () => openHubConnector(item, refresh),
          status === "login" && !login ? "primary" : "plain"),
        button("Кому доступен", () => ctx.open("agent-access", {key:"connector:" + item.id}), "plain"),
        item.enabled && hubSwitch(item, refresh))].filter(Boolean);
    const action = login && loginButton({id:item.row_id}, "Войти", "plain");
    if (action) action.setAttribute("aria-label", "Войти: " + item.title);
    return {key:item.id, art:/календар|calendar/i.test(item.title) ? "calendar" : item.slug, title:item.title, status, action, owner:hub, details, reason:item.error || text,
      sub, group:sub === tools && item.category !== "Без категории" && item.category,
      draw:body => patchChildren(body, [statusMark(status),
        status === "down" ? h("p", {class:"error"}, item.error || text) : text !== STATUS[status] && h("p", {}, text),
        ...details()].filter(Boolean), true)};
  }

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
        return {...row, title:row.title || slug, project, slug, row_id:ids.get(row.id), category:group.title || "Без категории"};
      })}));
      agents = admin && (admin.agents || []);
      message = "Серверов пока нет.";
    } catch (error) {
      if (current !== version) return;
      message = error.message;
    }
    page.paint(hub);
  }
  return hub;
}

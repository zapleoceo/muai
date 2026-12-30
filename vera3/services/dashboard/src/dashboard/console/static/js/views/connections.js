/** «Коннекторы»: три группы одинаковых строк. Подробности и формы открываются в боковой карточке окна. */
import { byStatus } from "../connector-states.js";
import { button, h, hide, input, modal, sub } from "../kit.js";
import { patchChildren } from "../patch.js";
import { instagramAccount } from "./connectorInstagram.js";
import { connectorRow, statusMark } from "./connectorRow.js";
import { connectorSources } from "./connectors.js";
import { dotSubscription, duetWake } from "./duetWake.js";
import { hubLog } from "./hub-log.js";
import { hubServers } from "./hub-servers.js";
import { sites } from "./sites.js";
import { threadsAccount } from "./threads.js";
import { addCategory, addConnector } from "./vera-hub-edit.js";

const list = name => h("ul", {class:"cn-list", "aria-label":name});

export function connectionsView(host, ctx) {
  let shown = null, wanted = null;
  const accounts = list("Мои аккаунты"), service = list("Служебное"), tools = h("div", {class:"cn-tools"});
  const failure = h("div", {role:"alert"}), alarm = h("span", {});
  const search = input("Найти", {type:"search", "aria-label":"Поиск серверов", oninput:() => paint()});
  const toolsTitle = h("h2", {tabIndex:-1}, "Инструменты агентов");

  const page = {
    paint, open,
    /** Открытая карточка источника; закрытая или чужая — null. */
    body: owner => shown?.body.isConnected && find(shown.key)?.owner === owner ? shown.body : null,
    /** После сохранения у подключения может смениться ключ. */
    retarget(key) { if (shown) shown.key = shown.body.dataset.connector = key; },
  };
  const hub = hubServers(ctx, page), log = hubLog();
  const sources = connectorSources(page, accounts);
  const own = [threadsAccount, instagramAccount].map(create => create(() => paint(hub)));
  const extra = [sites, duetWake, dotSubscription, changed => duetWake(changed, true)].map(create => create(() => paint()));

  function mount(body, node, ...rest) {
    if (node.parentNode !== body) body.replaceChildren(node, ...rest);
  }
  /** Сервер аккаунта стоит внутри его карточки, поэтому сбой сервера виден на строке аккаунта. */
  function account(item) {
    const server = hub.server("vera/" + item.key);
    const fault = ["login", "down"].includes(server?.status);
    const broken = fault && item.status === "ok";
    const enter = item.status === "login" && button("Войти", () => open(item.key), "plain");
    if (enter) enter.setAttribute("aria-label", "Войти: " + item.title);
    return {...item, owner:hub, action:enter, ...(broken ? {status:server.status, sub:"Сервер для агентов: " + server.sub} : {}),
      draw(body) {
        const [top, more] = [h("div", {class:"stack"}), h("details", {}, h("summary", {}, "Подробнее"), h("div", {class:"stack"}))];
        if (item.node().parentNode !== body) body.replaceChildren(top, item.node(), more);
        patchChildren(body.firstChild, [statusMark(broken ? server.status : item.status),
          fault && h("p", {class:"error"}, "Сервер для агентов: " + server.reason)].filter(Boolean), true);
        body.lastChild.hidden = !server;
        patchChildren(body.lastChild.lastChild, server ? [h("h3", {}, "Сервер для агентов"), ...server.details()] : [], true);
      }};
  }
  const mounted = item => ({...item, draw:body => mount(body, item.node())});
  const groups = () => ({
    accounts:[...own.map(item => account(item.row())), ...sources.items()].sort(byStatus),
    service:[...extra.map(item => mounted(item.row())).sort(byStatus), hub.clients(), mounted(log.row())],
  });
  function find(key) {
    const {accounts:mine, service:rest} = groups();
    const all = [...mine, ...hub.groups().flatMap(group => group.items), ...rest];
    return all.find(item => item.key === key) || all.find(item => item.key.startsWith(key + "-"));
  }

  function mark() {
    for (const row of root.querySelectorAll(".cn-row")) {
      const current = shown?.body.isConnected && row.dataset.key === shown.key;
      row.firstChild.toggleAttribute("aria-current", current);
    }
  }
  /** `owner` — чьи данные изменились: чужую открытую карточку перерисовка не трогает. */
  function paint(owner = null) {
    const now = groups();
    patchChildren(accounts, now.accounts.map(item => connectorRow(item, open)), true);
    patchChildren(service, now.service.map(item => connectorRow(item, open)), true);
    const worst = now.service[0];
    alarm.replaceChildren(...(["login", "down"].includes(worst.status) ? [statusMark(worst.status)] : []));
    const text = search.value.trim().toLowerCase();
    const found = hub.groups().map(group => ({...group, items:group.items.filter(item =>
      (item.title + " " + item.key).toLowerCase().includes(text))})).filter(group => group.items.length);
    patchChildren(tools, found.length ? found.map(({title, items}) => h("section", {"data-key":title}, h("h3", {}, title),
      h("ul", {class:"cn-list", "aria-label":title}, ...items.map(item => connectorRow(item, open)))))
      : [sub(text ? "Совпадений нет." : hub.message())], true);
    failure.replaceChildren(...sources.failure());
    if (wanted && find(wanted)) return open(wanted);
    const item = owner && shown && find(shown.key);
    if (item?.owner === owner && item) {
      shown.title.textContent = item.title;
      item.draw(shown.body);
    }
    mark();
  }
  function open(key) {
    const item = find(key);
    wanted = null;
    hide();
    item.owner?.reset?.(item.key);
    const body = modal(item.title);
    body.classList.add("ov", "cn-panel");
    body.dataset.connector = item.key;
    shown = {key:item.key, body, title:body.previousElementSibling?.querySelector("h2") ?? h("h2", {})};
    item.draw(body);
    body.closest("dialog")?.addEventListener("close", mark, {once:true});
    mark();
  }
  function aim(key) {
    if (key === "hub") {
      hide();
      toolsTitle.focus({preventScroll:true});
      toolsTitle.scrollIntoView({block:"start"});
    } else if (key) {
      wanted = key;
      paint();
    }
  }

  const reload = () => hub.refresh();
  const root = h("div", {class:"cn-page", "data-hub-live":""}, h("h1", {}, "Коннекторы"),
    h("section", {}, h("h2", {}, "Мои аккаунты"), failure, accounts),
    h("section", {"data-section":"hub"}, h("header", {}, toolsTitle, search), tools,
      h("div", {class:"toolbar"}, button("Добавить сервер", () => addConnector(reload), "plain"),
        button("Добавить категорию", () => addCategory(reload), "plain"))),
    h("details", {"data-section":"service"}, h("summary", {}, h("h2", {}, "Служебное"), alarm), service));
  root.addEventListener("hubchange", () => hub.refresh({live:true}));
  host.replaceChildren(root);
  paint();
  const first = ctx.params?.key;
  aim(first);
  // Аккаунты и серверы приходят позже и сдвигают экран: переход к серверам повторяем на готовом.
  for (const ready of [sources.refresh(), hub.refresh({live:true})]) {
    ready.then(() => { if (first === "hub" && !shown?.body.isConnected) aim(first); });
  }
  return {
    refresh(options) {
      void hub.refresh({live:Boolean(options?.keepInput)});
      for (const item of extra) void item.refresh?.(options);
      if (!options?.keepInput) for (const item of [...own, log]) void item.refresh();
      return sources.refresh(options);
    },
    aim(params) {
      aim(params.key);
      return sources.refresh();
    },
  };
}

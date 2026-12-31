/** «Коннекторы»: три группы одинаковых строк. Подробности и формы открываются в боковой карточке окна. */
import { byStatus } from "../connector-states.js";
import { button, h, hide, input, modal, sub } from "../kit.js";
import { patchChildren } from "../patch.js";
import { instagramAccount } from "./connectorInstagram.js";
import { connectorRow, more, statusMark } from "./connectorRow.js";
import { connectorSources } from "./connectors.js";
import { cloudLaunchers } from "./cloudLaunchers.js";
import { dotSubscription, duetWake } from "./duetWake.js";
import { hubLog } from "./hub-log.js";
import { hubServers, SERVER_OF } from "./hub-servers.js";
import { sites } from "./sites.js";
import { threadsAccount } from "./threads.js";
import { addCategory, addConnector } from "./vera-hub-edit.js";
import { readShown } from "../visible.js";

// Состояние серверов приходит сигналом, возраст только страхует.
const HUB_MS = 300_000;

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
  const own = [threadsAccount, instagramAccount, sites].map(create => create(() => paint(hub)));
  const extra = [duetWake, dotSubscription, cloudLaunchers].map(create => create(() => paint()));

  function mount(body, node, ...rest) {
    if (node.parentNode !== body) body.replaceChildren(node, ...rest);
  }
  /** Сервер сервиса стоит внутри карточки аккаунта, поэтому сбой сервера виден на строке аккаунта. */
  function joined(item) {
    const server = hub.server(SERVER_OF[item.key]);
    if (!server) return item;
    const fault = ["login", "down"].includes(server.status);
    const broken = fault && item.status === "ok";
    const status = broken ? server.status : item.status;
    const nodes = {status, fault:fault && h("p", {class:"error"}, "Сервер для агентов: " + server.reason),
      details:[h("h3", {}, "Сервер для агентов"), ...server.details()]};
    return {...item, status, server:server.key,
      ...(broken ? {sub:"Сервер для агентов: " + server.reason, action:server.action || item.action} : {}),
      draw:body => item.draw(body, nodes)};
  }
  /** Threads, Instagram и Cloudflare держат свою форму сами: вокруг неё те же состояние и «Подробнее». */
  function account(item) {
    const enter = item.status === "login" && button("Войти", () => open(item.key), "plain");
    if (enter) enter.setAttribute("aria-label", "Войти: " + item.title);
    return {...item, owner:hub, action:enter, draw(body, server) {
      if (item.node().parentNode !== body) body.replaceChildren(h("div", {class:"stack"}), item.node(), h("div", {}));
      patchChildren(body.firstChild, [statusMark(server?.status ?? item.status), server?.fault].filter(Boolean), true);
      patchChildren(body.lastChild, [more(server?.details ?? [], Boolean(server?.fault))].filter(Boolean), true);
    }};
  }
  const mounted = item => ({...item, draw:body => mount(body, item.node())});
  const groups = () => ({
    accounts:[...own.map(item => account(item.row())), ...sources.items()].map(joined).sort(byStatus),
    service:[...extra.map(item => mounted(item.row())).sort(byStatus), hub.clients(), mounted(log.row())],
  });
  function find(key) {
    const {accounts:mine, service:rest} = groups();
    const all = [...mine, ...hub.items(), ...rest];
    return all.find(item => item.key === key || item.server === key) || all.find(item => item.key.startsWith(key + "-"));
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
    const found = hub.items().filter(item => (item.title + " " + item.key + " " + item.sub + " " + (item.group || "")).toLowerCase().includes(text));
    patchChildren(tools, found.length
      ? [h("ul", {class:"cn-list", "aria-label":"Инструменты агентов"}, ...found.map(item => connectorRow(item, open)))]
      : [sub(text ? "Совпадений нет." : hub.message())], true);
    failure.replaceChildren(...sources.failure());
    if (wanted && find(wanted)) return open(wanted);
    const item = owner && shown && find(shown.key);
    if (item && (item.owner === owner || (owner === hub && item.server))) {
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
  const root = h("div", {class:"cn-page"}, h("h1", {}, "Коннекторы"),
    h("section", {}, h("h2", {}, "Мои аккаунты"), failure, accounts),
    h("section", {"data-section":"hub"}, h("header", {}, toolsTitle, search), tools,
      h("div", {class:"toolbar"}, button("Добавить сервер", () => addConnector(reload), "plain"),
        button("Добавить категорию", () => addCategory(reload), "plain"))),
    h("details", {"data-section":"service"}, h("summary", {}, h("h2", {}, "Служебное"), alarm), service));
  host.replaceChildren(root);
  readShown(root, () => hub.refresh({live:true}), {topics:["hub"], every:HUB_MS, fresh:true});
  paint();
  const first = ctx.params?.key;
  aim(first);
  // Аккаунты и серверы приходят позже и сдвигают экран: переход к серверам повторяем на готовом.
  const settle = (key, ready) => ready.then(() => { if (key === "hub" && !shown?.body.isConnected) aim(key); });
  for (const ready of [sources.refresh(), hub.refresh({live:true})]) void settle(first, ready);
  return {
    refresh(options) {
      void hub.refresh({live:Boolean(options?.keepInput)});
      for (const item of extra) void item.refresh?.(options);
      if (!options?.keepInput) for (const item of [...own, log]) void item.refresh();
      return sources.refresh(options);
    },
    aim(params) {
      aim(params.key);
      return settle(params.key, sources.refresh());
    },
  };
}

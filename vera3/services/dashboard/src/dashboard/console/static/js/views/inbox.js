/** Входящие Офиса. Поиск, фильтры и раскрытые строки живут между обновлениями потока. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { patchChildren } from "../patch.js";
import { preserve } from "../preserve.js";
import { when } from "../format.js";
import { icon } from "../../studio/ui.js";
import { decisions, inboxItem } from "./inbox-item.js";

const div = (name, ...items) => h("div", {class:"inbox-" + name}, ...items);
const button = (title, onclick, attrs = {}) => h("button", {type:"button", onclick, ...attrs}, title);

function sourceTile(source, select, active) {
  const state = source.connected === null ? "unknown" : source.connected ? "online" : "offline";
  const status = source.id === "voice" && source.connected ? "На связи" : {online:"Подключён", offline:"Отключён", unknown:"Статус неизвестен"}[state];
  const b = button(h("span", {class:"inbox-source-name"}, source.title), () => select(active ? "" : source.id),
    {"aria-pressed":String(active), class:"inbox-source", "data-state":state});
  b.append(h("strong", {title:"Входящих за 24 часа"}, String(source.count_24h)),
    h("span", {class:"inbox-state"}, status),
    h("span", {}, source.last_at ? when(source.last_at) : "За сутки нет"));
  return b;
}

function sourceInfo(source, open) {
  const path = source.link;
  // Внешние адреса и ссылки из текста сообщения здесь не используются.
  const link = path && /^(?:\/(?!\/)|#|\.\/)/.test(path) && !path.includes("\\")
    && new URL(path, location.href).origin === location.origin;
  return div("info", h("span", {}, source.detail),
    ["gmail","telegram","instagram","trello","slack","whatsapp","zalo","voice"].includes(source.id)
      && button("Управлять подключением", () => open("connectors", {key:source.id === "voice" ? "listener" : source.id})),
    link && h("a", {href:path}, "Открыть источник", icon("external", 14)));
}

export function inboxView(root, ctx) {
  let source = "", decision = "", sequence = 0, timer, data, quiet;
  const cursors = [""];
  const groups = ["open","unclaimed","working","waiting","stuck"];
  const isTasks = () => groups.includes(decision);
  const modes = div("modes");
  const owners = h("select", {"aria-label":"Исполнитель", onchange:() => reset()});
  const whatsapp = h("select", {"aria-label":"Аккаунт WhatsApp", hidden:true, onchange:() => reset()});
  const channels = div("channels");
  const search = h("input", {type:"search", maxLength:300, placeholder:"Поиск по входящим", "aria-label":"Поиск по входящим",
    oninput:() => reset(280)});
  const sources = div("sources");
  const sourceDetail = div("source-detail");
  const toggle = button("Показать все", () => {
    const expanded = sources.classList.toggle("expanded");
    toggle.textContent = expanded ? "Свернуть" : "Показать все";
    toggle.setAttribute("aria-expanded", String(expanded));
  }, {class:"ghost", "aria-expanded":"false"});
  function checkWidth() {
    toggle.hidden = !sources.classList.contains("expanded") && sources.scrollWidth <= sources.clientWidth;
  }
  new ResizeObserver(checkWidth).observe(sources);
  const automation = h("details", {class:"inbox-automation"});
  const totals = div("totals"), filters = div("filters"), list = div("list"), pager = div("pager");
  const notice = h("div", {class:"error", role:"alert"});
  const resetAll = button("Сбросить", () => {
    source = decision = search.value = owners.value = "";
    sources.scrollLeft = filters.scrollLeft = 0;
    reset();
  }, {class:"ghost", hidden:true});
  const header = div("header", h("h1", {}, "Входящие"),
    h("button", {type:"button", class:"primary", onclick:() => ctx.open("new-task")}, icon("plus", 16), "Новая задача"));
  channels.append(div("heading", h("h2", {}, "Источники за сутки"),
    button("Коннекторы", () => ctx.open("connectors"), {class:"ghost"}), toggle), sources, sourceDetail, automation);
  root.replaceChildren(div("screen", header, notice, totals, modes, channels,
    div("search", icon("search", 17), search, owners, whatsapp, resetAll), filters, list, pager));
  list.append(h("p", {class:"muted"}, "Загрузка…"));

  const creating = new Set();
  const open = task => ctx.open("task", {room:task.room, taskId:task.task_id});
  async function enqueue(id) {
    if (creating.has(id)) return;
    creating.add(id);
    try {
      const task = await api.inboxTask(id);
      // Открытие карточки само обновляет окно Офиса. Не перекрываем другой открытый диалог.
      if (root.getClientRects().length) open(task);
      else await refresh();
    } finally { creating.delete(id); }
  }

  function reset(delay = 0) {
    if (source !== "whatsapp") whatsapp.value = "";
    cursors.length = 1;
    clearTimeout(timer);
    clearTimeout(quiet);
    sequence++;
    resetAll.hidden = !(source || owners.value || search.value || (decision && !["history","open"].includes(decision)));
    if (delay) timer = setTimeout(() => refresh(), delay);
    else refresh();
  }

  function selectSource(id) {
    source = id;
    if (id === "office" && decision === "history") decision = "";
    reset();
  }

  function selectDecision(id) {
    decision = decision === id ? "" : id;
    // Проблемные задачи ищутся среди всех активных карточек Офиса, вне источника сообщения.
    if (isTasks() || decision === "history" && source === "office") source = "";
    owners.value = "";
    reset();
  }

  function step(next) {
    if (next) cursors.push(next);
    else cursors.pop();
    pager.querySelectorAll("button").forEach(b => b.disabled = true);
    refresh().then(() => search.scrollIntoView({block:"nearest"}));
  }

  function draw(updateSources) {
    const {counts} = data;
    const titles = new Map(data.sources.map(s => [s.id, s.title]));
    const total = (title, key) => button(h("span", {}, h("strong", {}, String(counts[key] ?? 0)), title),
      () => selectDecision(key), {"aria-pressed":String(decision === key), "data-filter":key});
    patchChildren(totals, [total("Новые", "unclaimed"), total("В работе", "working"),
      total("Ждут", "waiting"), total("Проблемы", "stuck")]);
    const mode = isTasks() ? "open" : decision === "history" ? "history" : "";
    patchChildren(modes, [["","Лента"], ["open","Открытые · "+counts.open], ["history","История"]].map(([id,label]) =>
      button(label, () => {
        decision=id; source=owners.value=""; reset();
      }, {"data-key":id||"stream", "aria-pressed":String(mode===id)})));
    const selected = owners.value;
    const entries = Object.entries(data.owners || {}).sort((a,b)=>b[1]-a[1]);
    owners.replaceChildren(h("option",{value:""},"Все исполнители"), ...entries.map(([name,n]) =>
      h("option",{value:name||"-"},(name||"Не назначен")+" · "+n)));
    if(selected && !entries.some(([name])=>(name||"-")===selected))
      owners.append(h("option",{value:selected},(selected==="-"?"Не назначен":selected)+" · 0"));
    owners.value=selected;
    channels.hidden = isTasks();
    owners.hidden = !isTasks();
    const accounts = data.sources.find(s => s.id === "whatsapp")?.accounts || [];
    const active = whatsapp.value;
    const options = active && !accounts.some(a => a.id === active)
      ? [...accounts, {id:active, name:whatsapp.selectedOptions[0].textContent}] : accounts;
    const key = JSON.stringify(options);
    if (whatsapp.dataset.options !== key) {
      whatsapp.replaceChildren(h("option", {value:""}, "Все аккаунты WhatsApp"),
        ...options.map(a => h("option", {value:a.id}, a.name)));
      whatsapp.value = active;
      whatsapp.dataset.options = key;
    }
    whatsapp.hidden = source !== "whatsapp" || !options.length;
    filters.hidden = mode !== "";
    search.placeholder = isTasks() ? "Найти задачу" : "Поиск по входящим";
    if (updateSources) drawSources();
    patchChildren(filters, Object.entries(decisions).map(([id, label]) =>
      button(label + " · " + counts[id], () => selectDecision(id),
        {"aria-pressed":String(decision === id), title:"Входящих за 24 часа", "data-filter":id})));
    drawRows(titles);
  }

  function drawSources() {
    const active = data.sources.find(s => s.id === source);
    const mode = data.automation;
    preserve(channels, () => sources.replaceChildren(...data.sources.map(s => sourceTile(s, selectSource, source === s.id))));
    checkWidth();
    sourceDetail.replaceChildren(...(active ? [sourceInfo(active, ctx.open)] : []));
    automation.replaceChildren(h("summary", {}, icon("settings", 15),
      mode.enabled ? "Диспетчер разбирает входящие" : "Авторазбор выключен"), h("p", {}, mode.detail));
  }

  function drawRows(titles) {
    const previous = new Map([...list.querySelectorAll(".inbox-item")].map(el => [el.dataset.id, el]));
    const rows = data.items.map(row => {
      const old = previous.get(row.id);
      const name = (titles.get(row.source) || row.source) + (row.account_label ? " · " + row.account_label : "");
      const key = JSON.stringify([row, name]);
      if (old?.renderKey === key || (old && creating.has(row.id) && !row.task)) return old;
      const item = inboxItem(row, name, {open, enqueue});
      item.open = !!old?.open;
      item.dataset.key = row.id;
      item.renderKey = key;
      return item;
    });
    if (!rows.length) rows.push(h("p", {class:"muted"}, resetAll.hidden ? "Входящих пока нет." : data.next ? "В этом периоде совпадений нет. Посмотрите более ранние входящие." : "Нет входящих по выбранным условиям."));
    patchChildren(list, rows);
    const pages = [];
    if (decision === "unclaimed") {
      const group = "new";
      pages.push(button("Открыть на доске", () => ctx.open("tasks", {group}), {"data-key":group}));
    }
    if (cursors.length > 1) pages.push(button("Новее", () => step(null), {"data-key":"newer"}));
    if (data.next) pages.push(button("Старее", () => step(data.next), {"data-key":"older"}));
    patchChildren(pager, pages);
  }

  let renderedQuery;
  async function refresh({keepInput = false} = {}) {
    clearTimeout(timer);
    clearTimeout(quiet);
    const current = ++sequence;
    const params = {source, decision, owner:isTasks() ? owners.value : "", q:search.value.trim(), before:cursors.at(-1)};
    if (source === "whatsapp" && whatsapp.value) params.wa = whatsapp.value;
    const query = JSON.stringify(params);
    const background = keepInput && query === renderedQuery;
    if (!background) list.setAttribute("aria-busy", "true");
    try {
      const result = await api.inbox(params);
      if (current !== sequence) return;
      if (notice.firstChild) notice.replaceChildren();
      if (background && JSON.stringify(data) === JSON.stringify(result)) return;
      const updateSources = !background || JSON.stringify([data.sources, data.automation])
        !== JSON.stringify([result.sources, result.automation]);
      data = result;
      renderedQuery = query;
      draw(updateSources);
    } catch (err) {
      if (current !== sequence) return;
      if (background) return false;
      if (!data) list.replaceChildren();
      notice.replaceChildren(err.message, button("Повторить", refresh));
    } finally {
      if (current === sequence) {
        list.removeAttribute("aria-busy");
        quiet = setTimeout(checkConnectors, 60000);
      }
    }
  }
  // Поток Офиса сообщает об изменениях задач. Новые письма могут поступать и без задач.
  function checkConnectors() {
    if (!root.isConnected) return;
    if (document.hidden || !root.getClientRects().length) quiet = setTimeout(checkConnectors, 60000);
    else refresh({keepInput:true});
  }
  refresh();
  return {refresh};
}

/** Входящие Офиса. Поиск, фильтры и раскрытые строки живут между обновлениями потока. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { patchChildren } from "../patch.js";
import { icon } from "../../studio/ui.js";
import { decisions, inboxItem } from "./inbox-item.js";

const div = (name, ...items) => h("div", {class:"inbox-" + name}, ...items);
const button = (title, onclick, attrs = {}) => h("button", {type:"button", onclick, ...attrs}, title);

export function inboxView(root, ctx) {
  let source = "", decision = "open", sequence = 0, timer, data, quiet;
  const cursors = [""];
  const groups = ["open","unclaimed","working","waiting","stuck"];
  const isTasks = () => groups.includes(decision);
  const modes = div("modes");
  const owners = h("select", {"aria-label":"Исполнитель", onchange:() => reset()});
  const sourceSelect = h("select", {"aria-label":"Источник входящих", onchange:() => selectSource(sourceSelect.value)});
  const search = h("input", {type:"search", maxLength:300, placeholder:"Поиск по входящим", "aria-label":"Поиск по входящим",
    oninput:() => reset(280)});
  const totals = div("totals"), filters = div("filters"), list = div("list"), pager = div("pager");
  const notice = h("div", {class:"error", role:"alert"});
  const resetAll = button("Сбросить", () => {
    decision = "open";
    source = sourceSelect.value = search.value = owners.value = "";
    filters.scrollLeft = 0;
    reset();
  }, {class:"ghost", hidden:true});
  const header = div("header", h("h1", {}, "Входящие"),
    h("button", {type:"button", class:"primary", onclick:() => ctx.open("new-task")}, icon("plus", 16), "Новая задача"));
  const columns = div("columns", ...["Задача или сообщение", "Статус и исполнитель", "Что дальше", "Обновление"]
    .map(label => h("span", {}, label)));
  columns.setAttribute("aria-hidden", "true");
  root.replaceChildren(div("screen", header, notice, totals, modes,
    div("search", icon("search", 17), search, owners, sourceSelect, resetAll), filters, columns, list, pager));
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
    reset();
  }

  function selectDecision(id) {
    decision = decision === id ? (groups.includes(id) ? "open" : "") : id;
    // Проблемные задачи ищутся среди всех активных карточек Офиса, вне источника сообщения.
    if (isTasks()) source = sourceSelect.value = "";
    owners.value = "";
    reset();
  }

  function step(next) {
    if (next) cursors.push(next);
    else cursors.pop();
    pager.querySelectorAll("button").forEach(b => b.disabled = true);
    refresh().then(() => search.scrollIntoView({block:"nearest"}));
  }

  function draw() {
    const {counts} = data;
    const titles = new Map((data.sources || []).map(s => [s.id, s.title]));
    titles.set("office", "Офис");
    const total = (title, key) => button(h("span", {}, h("strong", {}, String(counts[key] ?? 0)), title),
      () => selectDecision(key), {"aria-pressed":String(decision === key), "data-filter":key});
    patchChildren(totals, [total("Новые", "unclaimed"), total("В работе", "working"),
      total("Ждут", "waiting"), total("Проблемы", "stuck")]);
    const mode = isTasks() ? "open" : decision === "history" ? "history" : "";
    patchChildren(modes, [["open","Очередь · "+counts.open], ["","Лента"], ["history","История"]].map(([id,label]) =>
      button(label, () => {
        decision=id; source=sourceSelect.value=owners.value=""; reset();
      }, {"data-key":id||"stream", "aria-pressed":String(mode===id)})));
    const selected = owners.value;
    const entries = Object.entries(data.owners || {}).sort((a,b)=>b[1]-a[1]);
    const options = [h("option",{value:""},"Все исполнители"), ...entries.map(([name,n]) =>
      h("option",{value:name||"-"},(name||"Не назначен")+" · "+n))];
    if (selected && !entries.some(([name]) => (name||"-") === selected))
      options.push(h("option",{value:selected},(selected==="-"?"Не назначен":selected)+" · 0"));
    patchChildren(owners, options);
    if (owners.value !== selected) owners.value = selected;
    sourceSelect.hidden = isTasks();
    if (!isTasks()) {
      const choices = [...titles].filter(([id]) => id !== "office" || decision !== "history");
      patchChildren(sourceSelect, [h("option",{value:""},"Все источники"), ...choices.map(([id,title]) =>
        h("option",{value:id},title))]);
      if (sourceSelect.value !== source) sourceSelect.value = source;
    }
    owners.hidden = !isTasks();
    filters.hidden = mode !== "";
    search.placeholder = isTasks() ? "Найти задачу" : "Поиск по входящим";
    patchChildren(filters, Object.entries(decisions).map(([id, label]) =>
      button(label + " · " + (counts[id] ?? 0), () => selectDecision(id),
        {"aria-pressed":String(decision === id), title:"Входящих за 24 часа", "data-filter":id})));
    drawRows(titles);
  }

  function drawRows(titles) {
    const previous = new Map([...list.querySelectorAll(".inbox-item")].map(el => [el.dataset.id, el]));
    const rows = data.items.map(row => {
      const old = previous.get(row.id);
      const name = titles.get(row.source) || row.source;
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
    const query = JSON.stringify(params);
    const background = keepInput && query === renderedQuery;
    if (!background) list.setAttribute("aria-busy", "true");
    try {
      const result = await api.inbox(params);
      if (current !== sequence) return;
      if (notice.firstChild) notice.replaceChildren();
      if (background && JSON.stringify(data) === JSON.stringify(result)) return;
      data = result;
      renderedQuery = query;
      const scroller = background ? root.closest(".content") : null;
      const top = scroller?.scrollTop;
      draw();
      // Frame updates must not scroll the window when a row changes its height.
      if (scroller && scroller.scrollTop !== top) scroller.scrollTop = top;
    } catch (err) {
      if (current !== sequence) return;
      if (background) return false;
      if (!data) list.replaceChildren();
      notice.replaceChildren(err.message, button("Повторить", refresh));
    } finally {
      if (current === sequence) {
        list.removeAttribute("aria-busy");
        quiet = setTimeout(checkInbox, 60000);
      }
    }
  }
  // Поток Офиса сообщает об изменениях задач. Новые письма могут поступать и без задач.
  function checkInbox() {
    if (!root.isConnected) return;
    if (document.hidden || !root.getClientRects().length) quiet = setTimeout(checkInbox, 60000);
    else refresh({keepInput:true});
  }
  refresh();
  return {refresh};
}

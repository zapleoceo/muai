/** Входящие Офиса на ресурсе `inbox` хранилища (docs/console-live-store.md). Поиск, фильтры
 * и раскрытые строки живут между обновлениями; сигнал потока правит только изменившиеся строки.
 * Фильтр сразу прячет уже загруженные строки, ответ сервера потом уточняет список. Пока список
 * прокручен вниз, новые строки сверху не вставляются, а копятся под кнопкой «Новых: N». */
import { api } from "../api.js";
import { projectFilter } from "./project-filter.js";
import { h } from "../dom.js";
import { busy, reconcile, whenFree } from "../keyed.js";
import { patchChildren } from "../patch.js";
import { store } from "../store.js";
import { icon, toast } from "../kit.js";
import { decisions, inboxItem, reactions } from "./inbox-item.js";
import { preparations, proposalLink, rereadQuestions, showQuestions } from "./inbox-questions.js";
import { recovery } from "./inbox-recovery.js";
import { inboxRulesEditor } from "./inbox-rules.js";

const ROW = Symbol("row");
const TASK_GROUPS = ["open","unclaimed","working","waiting","stuck"];

store.define("inbox", {
  topics: ["inbox", "tasks"],
  keyOf: (row) => row.id,
  params: null,
  async load(params, etag) {
    const data = await api.inbox({ ...params, since: etag || "" });
    if (data.unchanged) return { unchanged: true, cursor: data.etag };
    const { items, etag: next, ...meta } = data;
    return { items, cursor: next, meta };
  },
});

/** Строка видна под мгновенным фильтром: тот же смысл, что у запроса к серверу. */
function matches(row, decision, q, reaction = "", waiting = false) {
  if (reaction && row.mark?.reaction !== reaction) return false;
  if (waiting && !row.waits) return false;
  if (q && !`${row.event_number ? "№" + row.event_number + " vera-inbox-" + row.event_number : ""} ${row.title ?? ""} ${row.text ?? ""} ${row.task?.title ?? ""}`.toLocaleLowerCase().includes(q)) return false;
  if (!decision || decision === "history") return true;
  if (decision === "stuck" && row.task?.owner_signal) return false;
  if (TASK_GROUPS.includes(decision)) return Boolean(row.task) && (decision === "open" || row.task.group === decision);
  return row.decision === decision;
}

/** Шапка: решения за сутки уложились в цель; `decision_ms` один источник для экрана и карточки агента. */
function slaText(sla) {
  if (!sla || !(sla.total ?? sla.decided)) return "SLA решения: за сутки решений нет";
  if (!sla.decided) return "Решения просрочены · " + sla.pending_late;
  const share = Math.round(sla.in_time_share * 100);
  return `SLA решения: ${share}% за ${sla.target_ms / 1000} с · медиана ${(sla.median_ms / 1000).toFixed(1)} с` +
    (sla.late ? ` · опозданий ${sla.late}` : "") + (sla.waiting ? ` · ждут вас ${sla.waiting}` : "");
}

const div = (name, ...items) => h("div", {class:"inbox-" + name}, ...items);
const button = (title, onclick, attrs = {}) => h("button", {type:"button", class:"plain", onclick, ...attrs}, title);

export function inboxView(root, ctx) {
  let source = "", reaction = "", mineOnly = false, decision = "open", timer, data, waiting = false, rendered = null;
  let target = ctx.params?.question;
  const fresh = new Set();
  const cursors = [""];
  const groups = TASK_GROUPS;
  const isTasks = () => groups.includes(decision);
  const modes = div("modes");
  const owners = h("select", {"aria-label":"Исполнитель", onchange:() => reset()});
  const sourceSelect = h("select", {"aria-label":"Источник входящих", onchange:() => selectSource(sourceSelect.value)});
  const accountFilter = h("select", {"aria-label":"Аккаунт WhatsApp", hidden:true, onchange:() => reset()});
  const scope = projectFilter(() => reset());
  const restricted = h("p", {class:"muted", hidden:true, role:"status"},
    "Часть рабочих задач скрыта во Входящих по правилам доступа. Их можно посмотреть на доске «Задачи».");
  const oldest = h("select", {"aria-label":"Сортировка по дате", onchange:() => reset()},
    h("option", {value:""}, "Сначала новые"), h("option", {value:"1"}, "Сначала старые"));
  const search = h("input", {type:"search", maxLength:300, placeholder:"Текст или номер", "aria-label":"Поиск по входящим",
    oninput:() => reset(280)});
  const reactionSelect = h("select", {"aria-label":"Реакция диспетчера", onchange:() => { reaction = reactionSelect.value; reset(); },
    },h("option", {value:""}, "Все реакции"), ...Object.entries(reactions).map(([id, label]) => h("option", {value:id}, label)));
  const mine = button("Ждёт меня", () => { mineOnly = !mineOnly; reset(); }, {class:"plain inbox-mine", "aria-pressed":"false"});
  const slaValue = h("strong", {}, "—");
  const slaNote = h("p", {class:"inbox-sla-note", role:"status"}, "SLA решения: считаем…");
  const sla = h("details", {class:"inbox-sla"},
    h("summary", {title:"Срок разбора за сутки"}, "SLA ", slaValue), slaNote);
  const rules = inboxRulesEditor();
  const totals = div("totals"), filters = div("filters"), list = div("list"), pager = div("pager");
  const newer = button("", () => release(), {class:"primary inbox-newer", hidden:true});
  const notice = h("div", {class:"error", role:"alert"});
  const resetAll = button(icon("close", 15), () => {
    decision = "open";
    source = reaction = sourceSelect.value = reactionSelect.value = search.value = owners.value = "";
    mineOnly = false;
    oldest.value = "";
    scope.reset();
    filters.scrollLeft = 0;
    reset();
  }, {class:"plain inbox-reset", "aria-label":"Сбросить", title:"Сбросить фильтры", hidden:true});
  const options = div("options", div("view-options", owners, sourceSelect, accountFilter, reactionSelect, scope.area, scope.project, oldest), rules);
  options.id = "inbox-options";
  options.hidden = true;
  const optionsToggle = button("Фильтры", () => {
    options.hidden = !options.hidden;
    optionsToggle.setAttribute("aria-expanded", String(!options.hidden));
  }, {"aria-expanded":"false", "aria-controls":options.id, title:"Источник, исполнитель, проект, сортировка и правила"});
  const proposals = proposalLink();
  const header = div("header", h("h1", {}, "Входящие"), sla, proposals.link,
    h("button", {type:"button", class:"primary", title:"Новая задача", onclick:() => ctx.open("new-task")}, icon("plus", 16), h("span", {}, "Новая задача")));
  const columns = div("columns", ...["Номер", "Задача или сообщение", "Статус и исполнитель", "Что дальше", "Дата"]
    .map(label => h("span", {}, label)));
  columns.setAttribute("aria-hidden", "true");
  const questions = div("questions"), preparing = div("preparing"), backlog = div("backlog");
  const questionTotal = h("strong", {class:"iq-count"});
  const questionInfo = h("span", {class:"iq-context"});
  const review = h("span", {class:"iq-review"}, "Разобрать");
  const questionCount = h("summary", {}, questionTotal,
    h("span", {class:"iq-overview"}, "Вопросы к вам", questionInfo), review);
  const pending = h("details", {class:"inbox-pending", hidden:true}, questionCount, rereadQuestions(), questions);
  pending.ontoggle = () => { review.textContent = pending.open ? "Свернуть" : "Разобрать"; };
  questions.hidden = preparing.hidden = true;
  root.replaceChildren(div("screen", header, notice, pending, preparing, backlog,
    div("toolbar", div("mode-row", modes, mine), totals),
    div("search", div("find", icon("search", 17), search), optionsToggle, resetAll),
    options, restricted, filters, columns, div("newer-slot", newer), list, pager));
  list.append(h("p", {class:"muted"}, "Загрузка…"));

  const recoveryView = recovery(backlog, ctx);
  const showPreparations = preparations(preparing);
  showPreparations();
  const creating = new Set();
  const open = task => ctx.open("task", {room:task.room, taskId:task.task_id});
  async function markExpected(id) {
    await api.inboxExpected(id);
    await store.refresh("inbox");
  }
  async function enqueue(id) {
    if (creating.has(id)) return;
    creating.add(id);
    try {
      const task = await api.inboxTask(id);
      // Строка получила задачу: перечитать страницу. Не перекрываем другой открытый диалог.
      const reread = store.refresh("inbox");
      if (root.getClientRects().length) open(task);
      await reread;
    } finally { creating.delete(id); }
  }

  const params = () => ({source, reaction:isTasks() ? "" : reaction, waiting:!isTasks() && mineOnly ? "1" : "", decision, owner:isTasks() ? owners.value : "", q:search.value.trim(),
    before:cursors.at(-1), oldest:oldest.value, ...scope.params(), ...(accountFilter.value && source === accountFilter.dataset.source ?
      {[source === "telegram" ? "tg" : "wa"]:accountFilter.value} : {})});

  function load() {
    clearTimeout(timer);
    list.setAttribute("aria-busy", "true");
    return store.setParams("inbox", params()).finally(() => list.removeAttribute("aria-busy"));
  }

  function reset(delay = 0) {
    if (source !== accountFilter.dataset.source) accountFilter.value = "";
    cursors.length = 1;
    clearTimeout(timer);
    resetAll.hidden = !(source || reaction || mineOnly || owners.value || search.value || scope.active() || oldest.value || (decision && !["history","open"].includes(decision)));
    optionsToggle.dataset.active = String(Boolean(source || (isTasks() ? owners.value : reaction) || scope.active() || oldest.value));
    quick();
    if (delay) timer = setTimeout(load, delay);
    else load();
  }

  /** Мгновенно: кнопки фильтра и видимость уже загруженных строк, без ожидания сервера. */
  function quick() {
    sourceSelect.hidden = reactionSelect.hidden = mine.hidden = isTasks();
    mine.setAttribute("aria-pressed", String(mineOnly));
    owners.hidden = !isTasks();
    filters.hidden = isTasks() || decision === "history";
    if (source !== accountFilter.dataset.source) accountFilter.hidden = true;
    for (const node of [...totals.children, ...filters.children])
      node.setAttribute("aria-pressed", String(node.dataset.filter === decision));
    // Ответ сервера на текущий фильтр уже на экране — он точнее (ищет и по полям, которых здесь нет).
    const active = params();
    const settled = rendered === JSON.stringify(active);
    const q = active.q.toLocaleLowerCase();
    for (const node of list.children) {
      if (node[ROW]) {
        node.hidden = !settled && (!scope.matches(node[ROW]) ||
          !matches(node[ROW], active.decision, q, active.reaction, Boolean(active.waiting)));
      }
    }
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
    load().then(() => search.scrollIntoView({block:"nearest"}));
  }

  function draw() {
    const {counts} = data;
    slaNote.textContent = slaText(data.sla);
    slaValue.textContent = (data.sla?.total ?? data.sla?.decided) ? Math.round(data.sla.in_time_share * 100) + "%" : "—";
    sla.dataset.state = data.sla?.in_time_share == null || data.sla.in_time_share >= 0.95 ? "ok" : "late";
    const titles = new Map((data.sources || []).map(s => [s.id, s.title]));
    titles.set("office", "Офис");
    const total = (title, key, label = title) => {
      const count = String(counts[key] ?? 0);
      return button(h("span", {}, h("strong", {}, count), label),
        () => selectDecision(key), {"aria-pressed":String(decision === key), "aria-label":title + ": " + count,
          "data-filter":key, title});
    };
    patchChildren(totals, [total("Без исполнителя", "unclaimed"), total("В работе", "working"),
      total("Ждут", "waiting"), total("Проблемы", "stuck")]);
    const mode = isTasks() ? "open" : decision === "history" ? "history" : "";
    patchChildren(modes, [["open","Очередь · "+counts.open], ["","Лента"], ["history","История"]].map(([id,label]) =>
      button(label, () => {
        decision=id; source=sourceSelect.value=owners.value=""; reset();
      }, {"data-key":id||"stream", "aria-pressed":String(mode===id)})));
    scope.update(data.projects || []);
    restricted.hidden = !(data.restricted_work && scope.active() && (isTasks() || !decision || decision === "action"));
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
    const provider = source === "telegram" ? "Telegram" : "WhatsApp";
    const accounts = data.sources.find(s => s.id === source)?.accounts || [];
    accountFilter.dataset.source = source;
    accountFilter.setAttribute("aria-label", "Аккаунт " + provider);
    const active = accountFilter.value;
    const accountOptions = active && !accounts.some(a => a.id === active)
      ? [...accounts, {id:active, name:accountFilter.selectedOptions[0].textContent}] : accounts;
    const key = JSON.stringify([provider, accountOptions]);
    if (accountFilter.dataset.options !== key) {
      accountFilter.replaceChildren(h("option", {value:""}, "Все аккаунты " + provider),
        ...accountOptions.map(a => h("option", {value:a.id}, a.name)));
      accountFilter.value = active;
      accountFilter.dataset.options = key;
    }
    accountFilter.hidden = !["whatsapp","telegram"].includes(source) || !accountOptions.length;
    filters.hidden = mode !== "";
    patchChildren(filters, Object.entries(decisions).map(([id, label]) =>
      button(label + " · " + (counts[id] ?? 0), () => selectDecision(id),
        {"aria-pressed":String(decision === id), title:"Входящих за 24 часа", "data-filter":id})));
    drawRows(titles);
  }

  const scroller = () => root.closest(".content");
  const scrolled = () => (scroller()?.scrollTop ?? 0) > 40;

  /** Новые строки при прокрученном вниз списке ждут под счётчиком: содержимое не прыгает. */
  function release() {
    fresh.clear();
    newer.hidden = true;
    drawRows(titleMap());
    scroller()?.scrollTo({top:0});
  }

  const rowName = (row, titles) => (titles.get(row.source) || row.source) + (row.account_label ? " · " + row.account_label : "");

  function drawRows(titles) {
    const query = JSON.stringify(store.params("inbox"));
    const first = rendered !== query;
    rendered = query;
    if (first) fresh.clear();
    const known = new Set([...list.children].map(el => el.dataset.key).filter(Boolean));
    const top = data.items.findIndex(row => known.has(row.id));
    data.items.forEach((row, i) => {
      if (!oldest.value && !first && !known.has(row.id) && (top === -1 || i < top) && scrolled()) fresh.add(row.id);
    });
    for (const id of fresh) if (!data.items.some(row => row.id === id)) fresh.delete(id);
    newer.hidden = !fresh.size;
    newer.textContent = "Новых: " + fresh.size;
    const shown = data.items.filter(row => !fresh.has(row.id) && !(decision === "stuck" && row.task?.owner_signal));
    const create = row => {
      const item = inboxItem(row, rowName(row, titles), {open, enqueue, markExpected, sourceTitle:id => titles.get(id) || id});
      item[ROW] = row;
      return item;
    };
    const stats = reconcile(list, shown, {
      key: row => row.id,
      sig: row => JSON.stringify([row, rowName(row, titles)]),
      create,
      update: (node, row) => {
        if (creating.has(row.id) && !row.task) return node;
        const next = create(row);
        next.open = node.open;
        return next;
      },
      // Строку, с которой сейчас работают (фокус, ввод), не заменяем до ухода фокуса.
      hold: node => busy(node) || node.contains(document.activeElement),
    });
    if (stats.held && !waiting) {
      waiting = true;
      whenFree(list, () => { waiting = false; if (data) drawRows(titleMap()); });
    }
    const empty = list.querySelector(":scope > p.muted");
    const rows = [];
    if (!shown.length) rows.push(h("p", {class:"muted"}, resetAll.hidden ? "Входящих пока нет." : data.next ? "В этом периоде совпадений нет. Посмотрите более ранние входящие." : "Нет входящих по выбранным условиям."));
    if (empty && (!rows.length || empty.textContent !== rows[0].textContent)) empty.remove();
    if (rows.length && !list.querySelector(":scope > p.muted")) list.append(rows[0]);
    quick();
    const pages = [];
    if (decision === "unclaimed") {
      const group = "new";
      pages.push(button("Открыть на доске", () => ctx.open("tasks", {group}), {"data-key":group}));
    }
    if (cursors.length > 1) pages.push(button("Новее", () => step(null), {"data-key":"newer"}));
    if (data.next) pages.push(button("Старее", () => step(data.next), {"data-key":"older"}));
    patchChildren(pager, pages);
  }

  function titleMap() {
    const titles = new Map((data.sources || []).map(s => [s.id, s.title]));
    titles.set("office", "Офис");
    return titles;
  }

  let listening = false;
  function show(state) {
    const content = scroller();
    if (content && !listening) {
      listening = true;
      content.addEventListener("scroll", () => { if (fresh.size && !scrolled()) release(); }, {passive:true});
    }
    if (!state.ready) {
      if (state.error) {
        list.replaceChildren();
        notice.replaceChildren(state.error.message, button("Повторить", () => store.refresh("inbox")));
      }
      return;
    }
    if (state.error) notice.replaceChildren(state.error.message, button("Повторить", () => store.refresh("inbox")));
    else if (notice.firstChild) notice.replaceChildren();
    data = {...state.meta, items: state.order.map(id => state.items.get(id))};
    questionInfo.textContent = showQuestions(questions, data.clarifications);
    const count = data.clarifications?.length || 0;
    if (!count) pending.open = false;
    pending.hidden = !count;
    questionTotal.textContent = String(count);
    focusQuestion();
    const before = content?.scrollTop;
    draw();
    // Правка строки не должна сдвигать окно, если строка поменяла высоту.
    if (content && before !== undefined && content.scrollTop !== before) content.scrollTop = before;
  }

  function focusQuestion() {
    if (!target) return;
    const entry = [...questions.querySelectorAll("[data-event]")].find(node => node.dataset.event === target);
    if (!entry) return;
    target = null;
    pending.open = true;
    const group = entry.parentElement.closest("details[data-group]");
    if (group) group.open = true;
    entry.open = true;
    entry.querySelector("textarea").focus();
  }
  async function aim(params) {
    target = params?.question;
    if (!target) return;
    if (scope.active()) { scope.reset(); cursors.length = 1; await load(); }
    else await store.refresh("inbox");
    focusQuestion();
    if (target === params.question) {
      toast("Вопрос уже закрыт или недоступен");
      target = null;
    }
  }

  void scope.refresh();
  const initial = load();
  store.subscribe("inbox", show);
  if (target) initial.then(() => { if (target) aim(ctx.params); });
  return {
    /** Фоновый сигнал обработало хранилище; явный вызов перечитывает страницу. */
    refresh: ({keepInput = false} = {}) => {
      if (!keepInput) void scope.refresh();
      void proposals.refresh();
      recoveryView.refresh();
      showPreparations();
      return keepInput ? Promise.resolve(true) : store.refresh("inbox");
    },
    aim,
    destroy: () => recoveryView.destroy(),
  };
}

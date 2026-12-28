/** Единый центр автоматизации агентов: правила «по времени» и «по событию», включение, проба, правка и журнал.
 * Данные даёт `api/automation`; правило правится тем же движком, который его исполняет. Нет управления — нет и кнопки. */
import { api, box, button, empty, h, icon, input, label, select, span, sub, tag, toast } from "../kit.js";

const ZONE = "Asia/Ho_Chi_Minh";
const DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const KINDS = [["hourly", "Каждый час"], ["daily", "Ежедневно"], ["workdays", "По будням"], ["weekly", "Еженедельно"]];
const STATES = { done: "Готово", failed: "Ошибка", queued: "В очереди", sending: "Отправка", running: "Выполняется",
  executing: "Выполняется", review: "Ждёт подтверждения", unmatched: "Без исполнителя", cancelled: "Остановлено" };
const TONES = { done: "good", failed: "critical", unmatched: "warning", cancelled: "neutral", review: "warning" };
const TRIGGERS = { schedule: "по времени", owner: "вручную", test: "проба", manual: "вручную" };
const when = value => value ? new Date(value).toLocaleString("ru", { day: "numeric", month: "short", hour: "2-digit",
  minute: "2-digit", timeZone: ZONE }) : "—";
const state = value => tag(STATES[value] || "Статус неизвестен", TONES[value] || "neutral");

export function trigger(rule) {
  const s = rule.schedule;
  if (rule.kind === "event") return "По событию";
  if (!s) return rule.trigger || "По времени";
  if (s.kind === "interval") return "Каждые " + (s.seconds >= 3600 ? s.seconds / 3600 + " ч" : s.seconds >= 60 ? s.seconds / 60 + " мин" : s.seconds + " с");
  if (s.kind === "hourly") return "Каждый час в :" + s.time.slice(-2);
  const every = { daily: "Ежедневно", workdays: "По будням", weekly: DAYS[s.weekday ?? 0] }[s.kind] || s.kind;
  return every + " " + s.time;
}

function condition(rule) {
  if (rule.kind === "time") return rule.source;
  const match = Object.keys(rule.event?.match || {}).length ? " · " + JSON.stringify(rule.event.match) : "";
  return rule.source + match;
}

function nextText(rule) {
  if (rule.state === "expired") return "Срок истёк";
  if (rule.kind === "event") return rule.enabled === false ? "На паузе" : "по событию";
  if (rule.enabled === false) return "На паузе";
  if (rule.next) return when(rule.next);
  return rule.state === "system" || rule.state === "external" ? "—" : "Планировщик выключен";
}

function lastText(rule) {
  return rule.last ? when(rule.last.at) : "Запусков не было";
}

export function automationView(root, ctx) {
  let data, tab = "all", agent = "", origin = "", query = "", selected = null, journal = null;
  const pendingProbes = new Set();
  const status = h("small", { role: "status" });
  const counters = box("au-tiles");
  const controls = box("auto-controls");
  const listing = box("auto-list");
  const editor = box("auto-editor");
  const journalBox = box("auto-journal");
  root.replaceChildren(box("auto-screen",
    box("auto-head", h("h1", {}, "Автоматизация"), box("row wrap",
      button("Журнал", toggleJournal, "plain", "jobs"), button("Новое правило", () => open("new"), "primary", "plus"))),
    status, counters, journalBox, controls, listing, editor));

  const find = id => data.rules.find(r => r.id === id);
  const people = () => data.agents.map(a => [a.id, a.name + (a.active ? "" : " · выключен")]);

  async function load() {
    try {
      data = await api("automation");
      status.textContent = data.scheduler_enabled ? "Время запусков · Хошимин, UTC+7"
        : "Планировщик выключен: запуск по времени не идёт, правила сохраняются.";
      paint();
    } catch (err) { listing.replaceChildren(empty(err.message)); }
  }

  function visible() {
    const words = query.trim().toLowerCase();
    return data.rules.filter(r => (tab === "all" || r.kind === tab) && (!agent || r.agent === agent)
      && (!origin || r.origin === origin)
      && (!words || [r.title, r.agent_name, r.instruction, r.source].join(" ").toLowerCase().includes(words)));
  }

  function paint() {
    const c = data.counts;
    counters.replaceChildren(...[["По времени", c.time], ["По событию", c.event], ["Включено", c.on], ["На паузе", c.paused]]
      .map(([title, value]) => h("div", { class: "auto-tile" }, h("small", {}, title), h("strong", {}, String(value)))));
    const agents = [...new Map(data.rules.map(r => [r.agent, r.agent_name])).entries()];
    const origins = { duty: "Обязанности", plan: "Процессы Студии", loop: "Циклы Пульта", service: "Службы",
      external: "Внешние (DOT/Duet)", subscription: "Подписки MCP" };
    const search = input("Поиск", { type: "search", value: query, "aria-label": "Поиск по правилам",
      oninput: () => { query = search.value; paintList(); } });
    const byAgent = select([["", "Все агенты"], ...agents], agent);
    byAgent.onchange = () => { agent = byAgent.value; paintList(); };
    const bySource = select([["", "Все источники"], ...Object.entries(origins).filter(([k]) => data.rules.some(r => r.origin === k))], origin);
    bySource.onchange = () => { origin = bySource.value; paintList(); };
    controls.replaceChildren(
      box("tabs", ...[["all", "Все"], ["time", "По времени"], ["event", "По событию"]].map(([id, text]) =>
        h("button", { type: "button", "aria-pressed": String(tab === id), onclick: () => { tab = id; paint(); } }, text))),
      byAgent, bySource, search);
    paintList();
    if (journal) paintJournal();
  }

  function paintList() {
    const rows = visible();
    if (!rows.length) { listing.replaceChildren(empty("Нет правил под выбранные условия")); return; }
    const head = ["Агент", "Триггер", "Источник / условие", "Инструкция", "Последний запуск", "Следующий", ""];
    listing.replaceChildren(box("kit-scroll", h("table", { class: "kit-table auto-table", "aria-label": "Правила автоматизации" },
      h("thead", {}, h("tr", {}, ...head.map(t => h("th", { scope: "col" }, t)))),
      h("tbody", {}, ...rows.map(row)))));
  }

  function row(rule) {
    const pick = () => open(rule.id);
    const text = rule.instruction || rule.note || "—";
    return h("tr", { class: "auto-row" + (selected === rule.id ? " selected" : ""), tabIndex: 0, onclick: pick,
      onkeydown: e => { if (e.key === "Enter" && e.target === e.currentTarget) pick(); } },
      h("td", { "data-label": "Агент" }, h("b", {}, rule.agent_name), sub(rule.title)),
      h("td", { "data-label": "Триггер" }, trigger(rule)),
      h("td", { "data-label": "Источник / условие" }, condition(rule)),
      h("td", { "data-label": "Инструкция", class: "auto-text" }, text.length > 120 ? text.slice(0, 117) + "…" : text),
      h("td", { "data-label": "Последний запуск" }, lastText(rule), rule.last && state(rule.last.state)),
      h("td", { "data-label": "Следующий" }, nextText(rule)),
      h("td", { class: "auto-actions", onclick: e => e.stopPropagation() }, actions(rule)));
  }

  function actions(rule) {
    if (!rule.can_toggle && !rule.can_test) return span(rule.state === "external" ? "Внешнее" : rule.state === "system" ? "Система" : "Только чтение", "auto-ro");
    return box("row", rule.can_toggle && h("button", { type: "button", class: "auto-switch", role: "switch",
      "aria-checked": String(rule.enabled), "aria-label": (rule.enabled ? "Поставить на паузу: " : "Включить: ") + rule.title,
      onclick: () => toggle(rule) }, rule.enabled ? "Вкл." : "Выкл."),
    rule.can_test && probeButton(rule, { class: "tool", "aria-label": "Пробный запуск: " + rule.title,
      title: "Пробный запуск" }, icon("play", 16)));
  }

  function probeButton(rule, attrs, ...children) {
    return h("button", { ...attrs, type: "button", "data-probe-rule": rule.id,
      disabled: pendingProbes.has(rule.id), onclick: e => probe(rule, e.currentTarget) }, ...children);
  }

  async function toggle(rule) {
    try {
      await api(`automation/rules/${rule.origin}/${rule.key}/enabled`, { enabled: !rule.enabled, rev: rule.rev });
      toast(rule.enabled ? "Правило на паузе" : "Правило включено", "success");
    } catch (err) { toast(err.message, "error"); }
    await load();
  }

  async function probe(rule, control) {
    if (control.disabled || pendingProbes.has(rule.id)) return;
    function disable(value) {
      for (const button of root.querySelectorAll("[data-probe-rule]")) {
        if (button.dataset.probeRule === rule.id) button.disabled = value;
      }
    }
    pendingProbes.add(rule.id);
    try {
      disable(true);
      const done = await api(`automation/rules/${rule.origin}/${rule.key}/test`, { request_id: crypto.randomUUID() });
      toast("Проба принята · " + (STATES[done.state] || done.state) + ". Квитанция в журнале.", "success");
      journal = true;
    } catch (err) {
      toast(err.message, "error");
    } finally {
      pendingProbes.delete(rule.id);
      disable(false);
    }
    await load();
    await loadJournal();
  }

  async function loadJournal() {
    if (!journal) return;
    try { journal = (await api("automation/journal")).lines; paintJournal(); } catch (err) { journalBox.replaceChildren(empty(err.message)); }
  }

  function toggleJournal() {
    if (journal) { journal = null; journalBox.replaceChildren(); return; }
    journal = true;
    loadJournal();
  }

  function paintJournal() {
    if (!Array.isArray(journal)) return;
    const titles = new Map(data.rules.map(r => [r.id, r.title]));
    journalBox.replaceChildren(h("section", { class: "stack", "aria-label": "Журнал автоматизации" }, h("h2", {}, "Журнал"),
      ...journal.map(line => box("auto-line", box("copy", h("b", {}, titles.get(line.rule) || (TRIGGERS[line.source] || line.source) + " · " + line.kind),
        sub(when(line.at) + " · " + (TRIGGERS[line.source] || line.source) + (line.message ? " · " + line.message : ""))), state(line.state))),
      !journal.length && empty("Запусков пока нет")));
  }

  function open(id) {
    selected = id;
    paintList();
    const rule = id === "new" ? null : find(id);
    editor.replaceChildren(rule && !rule.editable ? readonly(rule) : edit(rule));
    editor.scrollIntoView?.({ block: "nearest" });
  }

  function readonly(rule) {
    const status = { external: "Внешнее правило", system: "Работает в системе", expired: "Срок истёк" };
    const facts = [["Агент", rule.agent_name], ["Триггер", trigger(rule)], ["Источник", rule.source],
      ["Статус", status[rule.state] || (rule.enabled ? "Включено" : "На паузе")],
      ["Последний запуск", lastText(rule)], ["Следующий", nextText(rule)]];
    return box("tile stack", h("h2", {}, rule.title), ...facts.map(([k, v]) => box("row between wrap", sub(k), span(v))),
      rule.instruction && h("pre", {}, rule.instruction), box("note", rule.note || "Правило не редактируется в этом разделе."),
      rule.origin === "plan" && button("Открыть «Процессы»", () => ctx.open("team", "flows"), "plain", "links"),
      button("Закрыть", close, "plain"));
  }

  function close() { selected = null; editor.replaceChildren(); paintList(); }

  function edit(rule) {
    const fresh = !rule;
    const kind = select([["time", "По времени"], ["event", "По событию"]], rule?.kind || "time");
    const title = input("Название", { value: rule?.title || "", maxLength: 160, required: true });
    const who = select([["", "Выберите агента"], ...people()], rule?.agent || "");
    const every = select(KINDS, rule?.schedule?.kind || "daily");
    const day = select(DAYS.map((d, i) => [String(i), d]), String(rule?.schedule?.weekday ?? 0));
    const time = input("", { type: "time", value: rule?.schedule?.time || "09:00" });
    const sources = Object.keys(data.events);
    const source = select(sources.map(k => [k, k]), rule?.event?.source || sources[0]);
    const eventKind = input("Тип события", { value: rule?.event?.kind || "", maxLength: 100 });
    eventKind.setAttribute("list", "auto-kinds");  // у `list` нет сеттера в DOM
    const kinds = h("datalist", { id: "auto-kinds" });
    const match = h("textarea", { rows: 3, spellcheck: false, value: JSON.stringify(rule?.event?.match || {}, null, 2) });
    const prompt = h("textarea", { rows: 5, maxLength: 20000, required: true, value: rule?.instruction || "",
      placeholder: "Что сделать и какой результат вернуть" });
    const enabled = h("input", { type: "checkbox", checked: rule ? rule.enabled : true });
    const timeFields = box("cols", label("Как часто", every), label("День недели", day), label("Время · UTC+7", time));
    const eventFields = box("cols", label("Источник", source), label("Событие", eventKind, "Выберите из подсказок или впишите своё."));
    const conditions = label("Условие · JSON", match, "Точное совпадение полей события. {} — любое событие выбранного типа.");
    const sync = () => {
      const timed = kind.value === "time";
      timeFields.hidden = !timed;
      day.parentElement.hidden = !timed || every.value !== "weekly";
      eventFields.hidden = conditions.hidden = timed;
      kinds.replaceChildren(...(data.events[source.value] || []).map(k => h("option", { value: k })));
    };
    [kind, every, source].forEach(el => { el.onchange = sync; });
    sync();
    const save = async e => {
      e.preventDefault();
      let conditionsValue = {};
      try { conditionsValue = kind.value === "event" ? JSON.parse(match.value || "{}") : {}; } catch { toast("Проверьте JSON в условии.", "error"); return; }
      if (!conditionsValue || typeof conditionsValue !== "object" || Array.isArray(conditionsValue)) { toast("Условие должно быть объектом JSON.", "error"); return; }
      const timed = kind.value === "time";
      const key = rule?.key || "rule-" + crypto.randomUUID().slice(0, 12);
      try {
        await api("automation/rules/duty/" + encodeURIComponent(key), {
          rev: rule?.rev ?? 0, title: title.value.trim(), agent: who.value, enabled: enabled.checked,
          audience: rule?.audience || "shared", priority: rule?.priority ?? 100, prompt: prompt.value,
          source: timed ? "schedule" : source.value, kind: timed ? every.value : eventKind.value.trim(),
          match: conditionsValue, time: timed ? time.value : null, weekday: timed && every.value === "weekly" ? Number(day.value) : null });
        toast("Правило сохранено", "success");
        selected = null; editor.replaceChildren();
        await load();
      } catch (err) { toast(err.message, "error"); }
    };
    return h("form", { class: "tile stack", onsubmit: save, "aria-label": fresh ? "Новое правило" : "Правило: " + rule.title },
      h("h2", {}, fresh ? "Новое правило" : "Правило"),
      box("cols", label("Название", title), label("Кому", who)),
      label("Тип", kind), timeFields, eventFields, kinds, conditions,
      label("Инструкция", prompt), h("label", { class: "check" }, enabled, "Включено"),
      box("row wrap end", rule?.can_test && probeButton(rule, { class: "plain" }, icon("play", 18), "Пробный запуск"),
        button("Закрыть", close, "plain"), h("button", { type: "submit", class: "primary" }, "Сохранить")));
  }

  load();
  return { refresh: () => load(), dispose() { /* таймеров нет */ } };
}

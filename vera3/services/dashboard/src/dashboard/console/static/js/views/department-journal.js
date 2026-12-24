/** Полный журнал с данными и результатами запрашивается только при раскрытии события. */
import {api, box, button, empty, errorPanel, h, icon, select, span, stamp, sub, toast} from "../kit.js";

import {eventName} from "./event-names.js";

const states = {unmatched:"Нет исполнителя", queued:"В очереди", sending:"Отправка Брокеру", running:"В работе",
  executing:"Вызов инструментов", done:"Готово", failed:"Ошибка", cancelled:"Остановлено"};
const toolStates = {unconfirmed:"Нет подтверждения", executing:"Выполняется", done:"Выполнено", failed:"Не выполнено"};
const stages = {event:"Приём события", factory:"Подготовка данных", route:"Выбор исполнителя",
  agent:"Работа агента", tool:"Инструмент", result:"Результат", error:"Ошибка", control:"Управление"};
const path = e => "department/events/" + encodeURIComponent(e.id);
const text = value => typeof value === "string" ? value : JSON.stringify(value, null, 2);
const raw = (title, value) => h("details", {}, h("summary", {}, title), h("pre", {class:"note"}, text(value)));
const title = (data, e) => e.source === "owner" ? "Задание владельца" : e.source === "schedule" ? "По расписанию" :
  (data.factories.find(f => f.id === e.source)?.title || e.source) + " · " + eventName(e.kind);

export function dispatch(ctx, data, send) {
  const filter = select([["","Все статусы"], ...Object.entries(states)], ctx.dispatchFilter);
  filter.setAttribute("aria-label", "Статус события");
  const source = select([["","Все системы"], ...data.factories.map(f => [f.id, f.title]),
    ["owner","Поручения владельца"],["schedule","Расписание"]], ctx.dispatchSource || "");
  source.setAttribute("aria-label", "Источник события");
  const list = box("stack");
  function paint() {
    ctx.dispatchFilter = filter.value;
    ctx.dispatchSource = source.value;
    const rows = data.events.filter(e => (!filter.value || e.state === filter.value)
      && (!source.value || e.source === source.value));
    list.replaceChildren(...rows.map(e => eventCard(ctx, data, e)));
    if (!rows.length) list.append(empty(filter.value || source.value ? "Нет событий по выбранным условиям." : "Событий пока нет."));
  }
  source.onchange = filter.onchange = paint;
  paint();
  return box("pad department",
    box("row between wrap", h("h1", {}, "События"), button("Отправить событие", send, "primary", "play")),
    sub("Здесь показаны запуски правил и агентов. Решения по сообщениям и поручениям находятся в разделе «Офис → Входящие»."),
    box("row between wrap", h("h2", {}, "Журнал запусков"), box("row wrap dept-filters", source, filter,
      button("Обновить", () => ctx.reload(), "plain", "refresh"))), list);
}

function eventCard(ctx, data, row) {
  const header = h("summary", {class:"row"});
  const body = box("stack");
  const details = h("details", {class:"tile dept-event", open:ctx.dispatchOpen === row.id}, header, body);
  function summary(e) {
    const agent = data.agents.find(a => a.agent_def_id === e.agent)?.name || e.agent;
    const duty = data.duties.find(d => d.id === e.duty)?.title || e.duty;
    const status = e.state === "done" ? "ok" : ["failed","unmatched"].includes(e.state) ? "warn" : "";
    header.replaceChildren(icon("next", 15), box("copy", h("b", {}, title(data, e)),
      sub([stamp(e.at), agent, duty].filter(Boolean).join(" · "))), span(states[e.state] || e.state, "tag " + status));
  }
  let attempt = 0, timer;
  async function load(quiet = false) {
    const current = ++attempt;
    if (!quiet) body.replaceChildren(sub("Загрузка журнала…"));
    try {
      const e = await api(path(row));
      if (attempt !== current) return;
      summary(e);
      if (!quiet || !body.querySelector("details[open]")) body.replaceChildren(report(ctx, data, e));
      if (["queued","sending","running","executing"].includes(e.state) || body.querySelector("details[open]")) {
        const refresh = () => {
          if (!details.open || !details.isConnected || current !== attempt) return;
          if (document.hidden || !details.getClientRects().length || body.querySelector("details[open]")) {
            timer = setTimeout(refresh, 8000);
          } else load(true);
        };
        timer = setTimeout(refresh, 8000);
      }
    } catch (err) {
      if (attempt === current) body.replaceChildren(errorPanel(err, load));
    }
  }
  summary(row);
  details.ontoggle = () => {
    clearTimeout(timer); attempt++;
    if (details.open) { ctx.dispatchOpen = row.id; load(); }
    else if (ctx.dispatchOpen === row.id) ctx.dispatchOpen = null;
  };
  return details;
}

function control(ctx, e, action, title, glyph) {
  const btn = button(title, async () => {
    btn.disabled = true;
    try {
      const saved = await api(path(e) + "/" + action, {});
      if (!btn.isConnected) return;
      ctx.dispatchOpen = e.id;
      if (ctx.dispatchFilter && saved.state !== ctx.dispatchFilter) ctx.dispatchFilter = "";
      toast(states[saved.state] || "Состояние обновлено");
      await ctx.reload();
    } catch (err) {
      toast(err.message);
      // Остановка события могла сохраниться даже при ошибке отмены у Брокера.
      if (btn.isConnected) await ctx.reload();
    }
    finally { btn.disabled = false; }
  }, "plain", glyph);
  return btn;
}

function report(ctx, data, e) {
  const unmatched = e.state === "unmatched";
  const missing = !data.agents.some(a => a.active);
  const tools = data.factories.flatMap(f => f.tools);
  return box("stack",
    e.data && raw("Данные события", {external_id:e.external_id,...e.data}),
    e.prompt && raw("Инструкция агента", e.prompt),
    e.trace.length ? h("ol", {class:"dept-trace"}, ...e.trace.map(step =>
      h("li", {}, box("row between wrap", h("b", {}, stages[step.stage] || step.stage), sub(stamp(step.at))),
        h("p", {}, step.message)))) : sub("Журнал шагов пока пуст."),
    ...(e.actions || []).map(action => {
      const name = tools.find(t => t.id === action.tool)?.title || action.tool;
      return h("details", {}, h("summary", {}, name + (action.status ? " · " + (toolStates[action.status] || action.status) : "")),
        action.args !== undefined && raw("Аргументы", action.args),
        action.result !== undefined && box("note", text(action.result)),
        action.error && box("error", text(action.error)));
    }),
    e.answer && box("note", text(e.answer)), e.error && box("error", text(e.error)),
    unmatched && missing && sub("Нет включённых агентов. Проверьте настройки на «Карте связей»."),
    box("row wrap",
      unmatched && button(missing ? "К карте связей" : "Обязанности",
        () => ctx.open("team", missing ? "agents-live" : "duties"), "plain", missing ? "team" : "links"),
      unmatched && !["schedule", "owner"].includes(e.source) && control(ctx, e, "retry", "Назначить повторно", "refresh"),
      ["queued", "sending", "running"].includes(e.state) && control(ctx, e, "stop", "Остановить", "pause"),
      ...(e.jobs || []).map(job => button("Запрос · " + job, () => ctx.job(job), "text", "broker"))));
}

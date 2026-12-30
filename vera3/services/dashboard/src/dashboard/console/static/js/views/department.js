import { acceptedHistory } from "./prompt-history.js";
/** Обязанности и события AI-департамента. Состояние поступает из рабочего реестра. */
import {api, box, button, dialogSheet, empty, face, form, h, hide, icon, input, label, select, span, stamp, sub, toast} from "../kit.js";
import {touched} from "../preserve.js";
import {scheduleFields,scheduleText,TIMED_KINDS} from "../controls/schedule.js";
import {dispatch} from "./department-journal.js";
import {libraryView} from "./department-library.js";
export {toolPanel} from "./department-library.js";

import {eventName} from "./event-names.js";
const person = (data, id) => data.agents.find(a => a.agent_def_id === id);
const factory = (data, id) => data.factories.find(f => f.id === id)?.title || id;
const audiences = [["shared", "Общие"], ["dot", "DOT"], ["claude-duet", "Дуэт"]];
const audienceName = id => audiences.find(([key]) => key === id)?.[1] || "Общие";
const trigger = (data, row) => row.source === "schedule"
  ? scheduleText(row) : factory(data, row.source) + " · " + eventName(row.kind);

export async function departmentView(ctx, section) {
  if (section === "knowledge" || section === "tools") return libraryView(ctx, section);
  const data = await api("department");
  return section === "duties" ? duties(ctx, data) : dispatch(ctx, data, () => sendEvent(ctx, data));
}

export async function dutyPanel(ctx, agent) {
  return duties(ctx, await api("department"), agent.agent_def_id);
}

function duties(ctx, data, id) {
  const rows = data.duties.filter(d => !id || d.agent === id).sort((a,b) => a.priority - b.priority || (a.id < b.id ? -1 : 1));
  const add = button("Новая обязанность", () => editDuty(ctx, data, id), "primary", "plus");
  return box(id ? "stack department" : "pad department",
    box("row between wrap", h(id ? "h3" : "h2", {}, "Обязанности Studio"), (id || data.agents.length > 0) && add),
    !id && !data.agents.some(a => a.active) && box("note",
      data.agents.length ? "Для обработки событий включите агента." : "Для назначения обязанностей добавьте агента.",
      button("К карте связей", () => ctx.open("team", "agents-live"), "text", "team")),
    rows.some(d => d.source === "schedule" && d.enabled) && !data.scheduler_enabled &&
      box("note", "Планировщик выключен. Сохранённые расписания пока не запускаются."),
    !rows.length && empty("Здесь появятся правила обработки событий и ежедневные задания."),
    ...rows.map(d => {
      const a = person(data, d.agent);
      const scheduled = d.source === "schedule";
      const reason = !d.enabled ? "Выключена" : !a?.active ? "Агент недоступен" :
        scheduled && !data.scheduler_enabled ? "Без запуска" : "";
      return box("tile stack",
        box("row wrap between", box("row", icon(scheduled ? "clock" : "links"), h("h3", {}, d.title)),
          span(reason || "Включена", reason ? (d.enabled ? "tag warn" : "tag") : "tag ok")),
        box("dept-route", span(trigger(data, d) + " · " + audienceName(d.audience)), !id && icon("next", 14),
          !id && box("row", face(d.agent), h("b", {}, a?.name || d.agent))),
        Object.keys(d.match || {}).length > 0 && box("note", JSON.stringify(d.match)),
        box("row between wrap", sub("Приоритет " + d.priority +
          (!reason && d.next ? " · Следующий запуск " + stamp(d.next) : "")),
          button("Изменить", () => editDuty(ctx, data, id, d), "plain", "edit")));
    }));
}

// Список подписок даёт подсказки. Имя собственного события можно ввести вручную.
function eventFields(data, row = {}, schedule = false) {
  const options = data.factories.filter(f => f.id !== "schedule").map(f => [f.id, f.title]);
  if (schedule) options.push(["schedule", "По расписанию"]);
  const source = select(options, row.source);
  source.required = true;
  const kind = input("Название события", {value:row.kind || "", maxLength:100, required:true});
  const suggestions = box("row wrap");
  const event = box("stack", label("Тип события", kind, "Выберите событие ниже или укажите собственное для отправки через пульт."), suggestions);
  const every = select(TIMED_KINDS, row.source === "schedule" ? row.kind : "daily");
  const timing = scheduleFields(row);
  const scheduledFields = box("stack", label("Как часто", every), timing.node,
    !data.scheduler_enabled && sub("Планировщик выключен. Расписание сохранится без автозапуска."));
  function update() {
    const scheduled = source.value === "schedule";
    event.hidden = kind.disabled = scheduled;
    scheduledFields.hidden = every.disabled = !scheduled;
    timing.sync(every.value, scheduled);
    const kinds = data.subscriptions[source.value] || [];
    suggestions.hidden = !kinds.length;
    suggestions.replaceChildren(sub("События по подписке"), ...kinds.map(k =>
      button(eventName(k), () => { kind.value = k; touched(kind); kind.focus(); }, "chip")));
  }
  source.onchange = () => { kind.value = ""; update(); };
  every.onchange = update;
  update();
  return {
    node: box("stack", label("Источник", source), event, scheduledFields),
    kind,
    values() {
      if (!source.value || (!kind.disabled && !kind.value.trim())) throw Error("Укажите источник и тип события.");
      return {source:source.value, kind:kind.disabled ? every.value : kind.value.trim(),
        ...timing.values(every.value, kind.disabled)};
    }
  };
}

function closeOnRoute(editor) {
  const dialog = editor.closest("dialog");
  const close = () => dialog.close();
  window.addEventListener("hashchange", close, {once:true});
  dialog.addEventListener("close", () => window.removeEventListener("hashchange", close), {once:true});
}

function editDuty(ctx, data, fixed, row = {}) {
  const id = row.id || crypto.randomUUID();
  const title = input("Название обязанности", {value:row.title || "", required:true,  autofocus:true});
  const fields = eventFields(data, row, true);
  const agent = select([["","Выберите агента"], ...data.agents.map(a =>
    [a.agent_def_id, a.name + (a.active ? "" : " · черновик")])], fixed || row.agent);
  agent.required = true;
  const audience = select(audiences, row.audience || "shared");
  const priority = input("", {type:"number", min:0, max:1000, required:true, value:row.priority ?? 100});
  const prompt = h("textarea", {required:true, rows:5,  value:row.prompt || "", placeholder:"Что сделать и какой результат вернуть"});
  const enabled = h("input", {type:"checkbox", checked:row.enabled ?? true});
  const match = h("textarea", {rows:3, value:JSON.stringify(row.match || {}, null, 2), spellcheck:false});
  const filters = h("details", {open:Object.keys(row.match || {}).length > 0},
    h("summary", {}, "Условия по данным события"),
    label("Поля для точного совпадения · JSON", match, "Пустой объект {} подходит для всех событий выбранного типа."));
  const source = fields.node.querySelector("select");
  const showFilters = () => { filters.hidden = source.value === "schedule"; };
  source.addEventListener("change", showFilters);
  showFilters();
  const owner = ctx.windows.get(ctx.focus()), section = owner?.section, route = location.hash;
  const inspector = fixed && owner?.panel.querySelector(".body");
  const editor = dialogSheet(row.id ? "Изменить обязанность" : "Новая обязанность", form("Сохранить обязанность", async close => {
    if (!title.value.trim() || !prompt.value.trim()) throw Error("Укажите название и инструкцию.");
    let conditions;
    try { conditions = filters.hidden ? {} : JSON.parse(match.value || "{}"); }
    catch { throw Error("Проверьте JSON в условиях."); }
    if (!conditions || typeof conditions !== "object" || Array.isArray(conditions)) throw Error("Условия должны быть объектом JSON.");
    await api("department/duties/" + encodeURIComponent(id), {
      match:conditions,
      rev:row.rev ?? 0, title:title.value.trim(), agent:fixed || agent.value, audience:audience.value,
      priority:Number(priority.value), prompt:prompt.value, enabled:enabled.checked, ...fields.values()
    });
    const current = ctx.windows.get(ctx.focus()) === owner && owner?.section === section && location.hash === route
      && (!inspector || owner.panel.querySelector(".body") === inspector);
    if (!close() || !current) return;
    if (inspector) hide();
    toast("Обязанность сохранена");
    await ctx.reload();
  }, label("Название", title), fields.node, label("Набор расписаний и правил", audience),
  box("cols", fixed ? label("Агент", span(person(data, fixed)?.name || fixed)) : label("Агент", agent),
    label("Приоритет", priority, "От 0 до 1000. Сначала проверяются меньшие числа.")),
  label("Инструкция", prompt), row.id && acceptedHistory(["duty:"+row.id]), filters, h("label", {class:"check"}, enabled, "Включить обязанность")));
  closeOnRoute(editor);
}

function sendEvent(ctx, data) {
  const fields = eventFields(data);
  fields.kind.autofocus = true;
  const payload = h("textarea", {rows:6, value:"{}", required:true, spellcheck:false});
  const owner = ctx.windows.get(ctx.focus()), section = owner?.section, route = location.hash;
  let previous, external_id;
  const editor = dialogSheet("Отправить событие", form("Отправить", async close => {
    const {source, kind} = fields.values();
    let value;
    try { value = JSON.parse(payload.value); } catch { throw Error("Проверьте синтаксис JSON."); }
    if (!value || typeof value !== "object" || Array.isArray(value)) throw Error("Введите объект JSON в фигурных скобках.");
    const body = {source, kind, payload:value};
    const key = JSON.stringify(body);
    if (key !== previous) { previous = key; external_id = crypto.randomUUID(); }
    const event = await api("department/events", {...body, external_id});
    const current = ctx.windows.get(ctx.focus()) === owner && owner?.section === section && location.hash === route;
    if (close() && current) {
      ctx.dispatchFilter = ""; ctx.dispatchSource = "";
      ctx.dispatchOpen = event.id;
      toast("Событие отправлено");
      await ctx.reload();
    }
  }, fields.node, label("Данные события · JSON", payload), box("note",
    "Событие поступит в рабочую очередь. Назначенный агент сможет выполнить действия своими инструментами.")));
  closeOnRoute(editor);
}

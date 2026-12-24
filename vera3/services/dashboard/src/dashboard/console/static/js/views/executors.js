/** Паспорта сессий и регистраций Офиса. Метка подключения не определяет руководителя. */
import { details } from "./agent-data.js";
import { PRESENCE } from "./agent-presence.js";
import { bars } from "../charts.js";
import { agentColor, agentName } from "../ui.js";
import { passportFacts } from "../shell/accounts.js";
import { api, box, button, form, h, icon, modal, span, stamp, sub, toast } from "../kit.js";

export function placement(session) {
  if (session.machine) return session.machine;
  // Имена старых клиентов — только подсказка, а не запись реестра устройств.
  const parts = (session.session || "").toLowerCase().split(/[_ .-]+/);
  if (parts.includes("acer")) return "Acer · по имени сессии";
  if (parts.includes("cloud")) return "Облако · по имени сессии";
  return "Не указано";
}

function status(e) {
  return PRESENCE[e.tasks.length ? "working" : e.online ? "free" : "offline"];
}

export function facts(rows) {
  return h("dl", { class: "ag-facts" }, ...rows.map(([caption, value]) =>
    box("", h("dt", {}, caption), h("dd", {}, value || "Не указано"))));
}

/** Every open task once, with the part this session plays in it. */
export function assignments(e) {
  const key = t => JSON.stringify([t.room, t.task_id]);
  const tasks = new Map((e.tasks || []).map(t => [key(t), [t, "В работе"]]));
  for (const task of e.reserved || []) tasks.set(key(task), [task, "Выдана, не начата"]);
  for (const task of e.assigned || []) {
    const id = key(task), role = tasks.get(id)?.[1];
    tasks.set(id, [task, role ? role + " · отвечает" : "Отвечает"]);
  }
  return [...tasks.values()];
}

function workList(ctx, e) {
  const tasks = assignments(e);
  if (!tasks.length) return sub("Открытых задач нет");
  return box("ag-work", ...tasks.map(([task, role]) => button(
    box("copy", h("b", {}, task.title || task.task_id), sub(role)),
    () => ctx.task(task.room, task.task_id), "record", "tasks")));
}

export function sessionRows(e) {
  return [["Сессия", e.session || "Без имени"], ["Подключение", agentName(e.agent)],
    ["Окружение", e.runtime || "Офис · клиент не указан"], ["Устройство или облако", placement(e)],
    ["Источник статуса", e.tasks?.length || e.reserved?.length ? "Аренда задачи" : "Активность в Офисе"],
    ["Активность", e.last_seen_at ? stamp(e.last_seen_at) : "Нет отметки"],
    ["Закрыто за 7 дней", String(e.done_7d ?? 0)]];
}

export function passport(ctx, e, registration, pulse) {
  const { model, served } = details(registration || e);
  modal(e.label || e.session || agentName(e.agent), box("stack ag-passport",
    box("row between wrap", h("h3", {}, "Паспорт сессии"), span(pulse || status(e), "tag " + ((pulse ? pulse !== PRESENCE.offline : e.online) ? "ok" : ""))),
    facts([...sessionRows(e), ["Модель", model || "Модель не сообщена"],
      ["Ответила фактически", served || "Нет данных"], ["Остаток квоты провайдера", "Нет данных"]]),
    registration && registrationNode(registration),
    h("h3", {}, "Задачи"), workList(ctx, e)));
}

export const registryStatus = {
  instance_only: "Только в комнате", reconnect: "Нужна повторная регистрация",
  enrolling: "Ожидает пробы", ready: "Готов", expired: "Проба устарела", busy: "Занят",
  sleeping: "Приостановлен", quota: "Пауза по квоте", offline: PRESENCE.offline, disabled: "Отключён",
};
const registrySource = {
  room: "Регистрация в комнате", epoch: "Переподключение", probe: "Проба готовности",
  report: "Самоотчёт сессии", registry: "Реестр Офиса",
};

const reports = { exhausted: "По отчёту исчерпана", low: "По отчёту на исходе", ok: "Ограничений не заявлено" };
export function quotaReport(r) {
  return reports[r?.quota_report];
}

export function registrationNode(r) {
  const status = registryStatus[r.status] || "Нет данных";
  const source = registrySource[r.status_source] || "Нет данных";
  return h("button", {
    class: "ag-node", type: "button", "data-registration": r.reference,
    "data-state": r.status === "ready" ? "online" : r.status, onclick: () => registrationPassport(r),
  }, span(icon("exec", 17), "ag-avatar"), box("ag-name", h("b", {}, r.label),
    sub([agentName(r.principal), r.reference].join(" · ")), sub(status + " · " + source)),
  icon("next", 14));
}

/** Владелец освобождает имя, если сессия потеряла свой instance и не может войти сама. */
export function freeSession(r, done) {
  const lease = h("input", { type: "checkbox" });
  modal("Освободить имя сессии", form("Освободить имя", async close => {
    await api("registrations/free-session", { reference: r.reference, confirmed: true, live_lease_confirmed: lease.checked });
    if (close()) toast("Имя свободно. Сессия может зарегистрироваться заново.");
    await done?.();
  }, h("p", {}, `Сессия ${r.session_name || r.label} (${agentName(r.principal)}) потеряет текущий вход. `
    + "Имя и права этого имени получит первая сессия той же учётной записи, которая с ним зарегистрируется."),
  h("label", {}, lease, " Освободить, даже если сессия держит задачу. Аренда закончится в свой срок.")));
}

export function revokeKey(r, done) {
  modal("Отозвать ключ возврата", form("Отозвать ключ", async close => {
    await api("registrations/revoke-recovery", { reference: r.reference, confirmed: true });
    if (close()) toast("Ключ отозван и больше не подойдёт.");
    await done?.();
  }, h("p", {}, `Прежним ключом сессию ${r.session_name || r.label} больше не вернуть. Текущий вход останется. `
    + "Новый ключ сессия получит при следующем входе.")));
}

export function registrationRows(r) {
  return [["Экземпляр", r.reference], ["Сессия", r.session_name || "Не передана"],
    ["Статус", registryStatus[r.status] || "Нет данных"], ["Окружение", r.runtime],
    ["Устройство или облако", r.machine], ["Модель", details(r).model || "Модель не сообщена"]];
}

export function accessRows(r) {
  return [["Подключение", agentName(r.principal)], ["Подтверждённая учётка", r.account || "Не подтверждена"],
    ["Источник статуса", registrySource[r.status_source] || "Нет данных"],
    ["Последняя отметка", stamp(r.last_seen_at)],
    ...(r.ready_until ? [["Готовность до", stamp(r.ready_until)]] : []),
    ["Ответила фактически", details(r).served || "Нет данных"],
    ...(reports[r.quota_report] ? [["Самоотчёт о квоте", reports[r.quota_report]]] : []),
    ...passportFacts(r),
    ...(r.passport?.limits?.length ? [] : [["Остаток лимита", "Нет данных"]])];
}

export function projectRows(r) {
  return [["Заявлены сессией", r.claimed_projects?.join(", ") || "Нет заявок"],
    ["Доступ подтверждён", r.verified_projects?.join(", ") || "Нет подтверждения"]];
}

export function registrationPassport(r) {
  modal(r.label, box("stack ag-passport", h("h3", {}, "Паспорт экземпляра"),
    facts([...registrationRows(r), ...accessRows(r)]),
    h("h3", {}, "Проекты"), facts(projectRows(r)),
    sub("Готовность и доступ проверяются отдельно. Назначения и аренды видны в активности Офиса."),
    r.session_name && button("Освободить имя сессии", () => freeSession(r), "plain")));
}

export function weekChart(executors) {
  const items = executors.filter(e => e.done_7d > 0).sort((a, b) => b.done_7d - a.done_7d)
    .map(e => ({ label: e.label, value: e.done_7d, hint: "сделано за неделю", color: agentColor(e.label) }));
  if (!items.length) return null;
  return h("details", { class: "ag-week" }, h("summary", {}, "Закрытия за неделю"),
    bars({ caption: "Сделано задач за неделю по исполнителям", items }));
}

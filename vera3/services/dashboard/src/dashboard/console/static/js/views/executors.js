/** Сессии Офиса в общем справочнике Агентов. Метка подключения не определяет руководителя. */
import { details } from "./agent-data.js";
import { bars } from "../charts.js";
import { agentColor, agentName, executorName } from "../ui.js";
import { passportFacts } from "../shell/accounts.js";
import { parseUtc } from "../format.js";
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
  return e.tasks.length ? "В работе" : e.online ? "На связи" : "Вне сети";
}

export function facts(rows) {
  return h("dl", { class: "ag-facts" }, ...rows.map(([caption, value]) =>
    box("", h("dt", {}, caption), h("dd", {}, value || "Не указано"))));
}

function workList(ctx, e) {
  const key = t => JSON.stringify([t.room, t.task_id]);
  const tasks = new Map(e.tasks.map(t => [key(t), [t, "В работе"]]));
  for (const task of e.assigned || []) {
    const id = key(task);
    tasks.set(id, [task, tasks.has(id) ? "В работе · отвечает" : "Отвечает"]);
  }
  if (!tasks.size) return sub("Открытых задач нет");
  return box("ag-work", ...Array.from(tasks.values(), ([task, role]) => button(
    box("copy", h("b", {}, task.title || task.task_id), sub(role)),
    () => ctx.task(task.room, task.task_id), "record", "tasks")));
}

export function passport(ctx, e, registration, pulse) {
  const { model, served } = details(registration || e);
  const principal = agentName(e.agent);
  modal(e.label || e.session || principal, box("stack ag-passport",
    box("row between wrap", h("h3", {}, "Паспорт сессии"), span(pulse || status(e), "tag " + ((pulse ? pulse === "На связи" : e.online) ? "ok" : ""))),
    facts([["Сессия", e.session || "Без имени"], ["Подключение", principal],
      ["Окружение", e.runtime || "Офис · клиент не указан"], ["Устройство или облако", placement(e)],
      ["Источник статуса", e.tasks.length ? "Аренда задачи" : "Активность в Офисе"],
      ["Модель", model || "Модель не сообщена"], ["Ответила фактически", served || "Нет данных"],
      ["Остаток квоты провайдера", "Нет данных"],
      ["Активность", e.last_seen_at ? stamp(e.last_seen_at) : "Нет отметки"],
      ["Закрыто за 7 дней", String(e.done_7d)]]),
    registration && registrationNode(registration),
    h("h3", {}, "Задачи"), workList(ctx, e)));
}

const registryStatus = {
  instance_only: "Только в комнате", reconnect: "Нужна повторная регистрация",
  enrolling: "Ожидает пробы", ready: "Готов", expired: "Проба устарела", busy: "Занят",
  sleeping: "Приостановлен", quota: "Пауза по квоте", offline: "Вне сети", disabled: "Отключён",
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
function freeSession(r) {
  const lease = h("input", { type: "checkbox" });
  modal("Освободить имя сессии", form("Освободить имя", async close => {
    await api("registrations/free-session", { reference: r.reference, confirmed: true, live_lease_confirmed: lease.checked });
    if (close()) toast("Имя свободно. Сессия может зарегистрироваться заново.");
  }, h("p", {}, `Сессия ${r.session_name || r.label} (${agentName(r.principal)}) потеряет текущий вход. `
    + "Имя и права этого имени получит первая сессия той же учётной записи, которая с ним зарегистрируется."),
  h("label", {}, lease, " Освободить, даже если сессия держит задачу. Аренда закончится в свой срок.")));
}

export function registrationPassport(r) {
  const { model, served } = details(r);
  const status = registryStatus[r.status] || "Нет данных";
  const source = registrySource[r.status_source] || "Нет данных";
  modal(r.label, box("stack ag-passport", h("h3", {}, "Паспорт экземпляра"),
      facts([["Экземпляр", r.reference], ["Подключение", agentName(r.principal)],
        ["Подтверждённая учётка", r.account || "Не подтверждена"], ["Статус", status],
        ["Источник статуса", source], ["Последняя отметка", stamp(r.last_seen_at)],
        ...(r.ready_until ? [["Готовность до", stamp(r.ready_until)]] : []),
        ["Окружение", r.runtime], ["Устройство или облако", r.machine],
        ["Модель", model || "Модель не сообщена"], ["Ответила фактически", served || "Нет данных"],
        ["Остаток квоты провайдера", "Нет данных"],
        ...(reports[r.quota_report] ? [["Самоотчёт о квоте", reports[r.quota_report]]] : []),
        ...passportFacts(r)]),
      h("h3", {}, "Проекты"),
      facts([["Заявлены сессией", r.claimed_projects.join(", ") || "Нет заявок"],
        ["Доступ подтверждён", r.verified_projects.join(", ") || "Нет подтверждения"]]),
      sub("Готовность и доступ проверяются отдельно. Назначения и аренды видны в активности Офиса."),
      r.session_name && button("Освободить имя сессии", () => freeSession(r), "plain")));
}

export function sessionNode(ctx, e, grouped = false) {
  const label = executorName(e);
  const brief = e.confirmed && e.tasks.find(t=>t.brief && parseUtc(t.brief.lease_until) > Date.now())?.brief;
  const info = [!grouped && e.session && agentName(e.agent), e.runtime, e.machine, status(e),
    e.tasks.length, e.assigned?.length && "Назначено · " + e.assigned.length].filter(Boolean);
  return h("button", {
    class: "ag-node", type: "button", "data-agent": e.agent, "data-session": e.session || "",
    "data-state": e.tasks.length ? "busy" : e.online ? "online" : "offline",
    onclick: () => passport(ctx, e),
  }, span(icon("exec", 17), "ag-avatar"), box("ag-name", h("b", {}, [label, brief?.label].filter(Boolean).join(" · ")),
    sub(info.join(" · "))), icon("next", 14));
}

export function weekChart(executors) {
  const items = executors.filter(e => e.done_7d > 0).sort((a, b) => b.done_7d - a.done_7d)
    .map(e => ({ label: e.label, value: e.done_7d, hint: "сделано за неделю", color: agentColor(e.label) }));
  if (!items.length) return null;
  return h("details", { class: "ag-week" }, h("summary", {}, "Закрытия за неделю"),
    bars({ caption: "Сделано задач за неделю по исполнителям", items }));
}

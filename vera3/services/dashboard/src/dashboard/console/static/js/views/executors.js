/** Сессии Офиса в общем справочнике Агентов. Метка подключения не определяет руководителя. */
import { bars } from "../charts.js";
import { agentColor, agentName } from "../ui.js";
import { box, button, h, icon, modal, span, stamp, sub } from "../../studio/ui.js";

function placement(session) {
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

export function passport(ctx, e) {
  const principal = agentName(e.agent);
  modal(e.label || e.session || principal, box("stack ag-passport",
    box("row between wrap", h("h3", {}, "Паспорт сессии"), span(status(e), "tag " + (e.online ? "ok" : ""))),
    facts([["Сессия", e.session || "Без имени"], ["Подключение", principal],
      ["Окружение", e.runtime || "Офис · клиент не указан"], ["Устройство или облако", placement(e)],
      ["Активность", e.last_seen_at ? stamp(e.last_seen_at) : "Нет отметки"],
      ["Закрыто за 7 дней", String(e.done_7d)]]),
    h("h3", {}, "Задачи"), workList(ctx, e)));
}

export function sessionNode(ctx, e, grouped = false) {
  const label = e.session || e.label;
  const info = [!grouped && e.session && agentName(e.agent), e.runtime, e.machine, status(e),
    e.tasks.length, e.assigned?.length && "Назначено · " + e.assigned.length].filter(Boolean);
  return h("button", {
    class: "ag-node", type: "button", "data-agent": e.agent, "data-session": e.session || "",
    "data-state": e.tasks.length ? "busy" : e.online ? "online" : "offline",
    onclick: () => passport(ctx, e),
  }, span(icon("exec", 17), "ag-avatar"), box("ag-name", h("b", {}, label),
    sub(info.join(" · "))), icon("next", 14));
}

export function weekChart(executors) {
  const items = executors.filter(e => e.done_7d > 0).sort((a, b) => b.done_7d - a.done_7d)
    .map(e => ({ label: e.label, value: e.done_7d, hint: "сделано за неделю", color: agentColor(e.label) }));
  if (!items.length) return null;
  return h("details", { class: "ag-week" }, h("summary", {}, "Закрытия за неделю"),
    bars({ caption: "Сделано задач за неделю по исполнителям", items }));
}

/** Registration and session facts for the map panel. The same rows serve live and offline agents. */
import { h } from "../dom.js";
import { button, sub } from "../kit.js";
import { avatar, ownFace } from "../portraits.js";
import { accessRows, assignments, freeSession, projectRows, registrationRows, revokeKey, sessionRows } from "./executors.js";

export const facts = rows => h("dl", {class:"ag-facts"},
  ...rows.flatMap(([caption, value]) => [h("dt", {}, caption), h("dd", {}, value || "Не указано")]));

function access(r, changed) {
  return [facts(accessRows(r)), h("h3", {}, "Проекты"), facts(projectRows(r)),
    sub("Готовность и доступ проверяются отдельно."),
    r.recovery_bound && h("button", {type:"button", class:"plain", "data-key":"revoke:" + r.reference,
      onclick:() => revokeKey(r, changed)}, "Отозвать ключ возврата"),
    r.session_name && h("button", {type:"button", class:"plain", "data-key":"free:" + r.reference,
      onclick:() => freeSession(r, changed)}, "Освободить имя сессии")];
}

/** Collapsed block in the panel of a connected agent, next to its live settings. */
export function registrationDetails(r, changed) {
  if (!r) return sub("Данные регистрации не получены.");
  return h("details", {class:"ag-registration", "data-key":"registration"},
    h("summary", {}, "Регистрация, проекты и доступ"), h("div", {class:"stack"}, ...access(r, changed)));
}

export function assignedTasks(person, open) {
  return assignments(person).map(([task, role]) => h("button", {class:"text", type:"button",
    "data-key":JSON.stringify([task.room, task.task_id]),
    onclick:() => open("task", {room:task.room, taskId:task.task_id})},
  (task.title || task.task_id) + " · " + role));
}

export function recordHeading(item) {
  const {registration:r, person} = item;
  return h("div", {class:"am-person"}, avatar(ownFace(r?.principal ?? person?.agent), r?.passport?.declared_model ?? r?.configured_model),
    h("div", {}, h("h2", {}, item.label), h("small", {}, item.stateName)));
}

/** An agent without a node on the map: offline, expired or known only from Room activity. */
export function recordPanel(item, open, changed) {
  const {registration:r, person:e} = item;
  return h("div", {class:"ag-settings", "data-active":"true", "data-key":"record:" + item.id},
    h("section", {class:"stack"},
      r && h("h3", {}, "Регистрация"), r && facts(registrationRows(r)),
      ...(r ? access(r, changed) : []),
      e && h("h3", {}, "Активность в Офисе"), e && facts(sessionRows(e)),
      h("h3", {}, "Задачи"), ...(item.tasks.length ? assignedTasks(e, open) : [sub("Открытых задач нет")]),
      sub("Модель, промпт и инструменты внешней сессии меняются в её клиенте.")));
}

export const searchButton = action => button("Поиск и регистрации", action, "text", "search");

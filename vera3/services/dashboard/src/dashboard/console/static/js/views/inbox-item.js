/** Одна запись входящих. Текст письма, контекст и объяснение открываются по запросу. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { agentName, statusOf } from "../ui.js";
import { icon } from "../../studio/ui.js";

export const decisions = {
  pending: "На разборе", action: "Нужна реакция", memory: "В память", noise: "Мусор", work: "IT STEP · Jira",
};

const person = id => id && agentName(id);
const annotation = (label, ...values) => h("div", {class:"inbox-step"}, h("dt", {}, label), h("dd", {}, ...values));
const note = text => h("div", {class:"inbox-text"}, text);

function decision(row) {
  return row.source === "office" && row.decision === "action" ? "Поручение" : decisions[row.decision] || row.decision;
}

function taskFacts(task) {
  const status = statusOf(task);
  return [
    annotation("Задача", task.title || task.task_id),
    annotation("Назначено", person(task.responsible) || "Исполнитель не указан"),
    annotation("Состояние", h("strong", {class:"tone-" + status.tone}, task.state_label || status.word || task.state)),
    ...(task.holder ? [annotation("Принял", person(task.holder))]
      : ["unassigned", "open", "lease_expired"].includes(task.state)
        ? [annotation("Контроль", "Нет действующего захвата. Назначение ждёт подтверждения.")] : []),
    ...(task.progress_at ? [annotation("Последний результат", when(task.progress_at))] : []),
  ];
}

function path(row) {
  const context = row.context.map(c => h("li", {}, c.title || c.id));
  return h("dl", {class:"inbox-path"},
    annotation("Получено", when(row.at), row.project && " · " + row.project),
    row.topics.length > 0 && annotation("Темы", row.topics.join(" · ")),
    annotation("Разбор", decision(row), row.importance != null && " · Важность " + row.importance,
      row.reason && note(row.reason)),
    row.memory && annotation("Память", note(row.memory)),
    context.length > 0 && annotation("Контекст", h("ul", {}, ...context)),
    ...(row.task ? taskFacts(row.task) : []));
}

export function inboxItem(row, source, actions) {
  const status = row.task && statusOf(row.task);
  const title = row.title || row.text || row.task?.title || source;
  const summary = h("summary", {},
    h("span", {class:"inbox-meta"}, h("b", {}, source), h("span", {}, when(row.at)),
      row.project && h("span", {}, row.project)),
    h("strong", {class:"inbox-subject"}, title),
    h("span", {class:"inbox-outcome"},
      h("span", {class:"inbox-kind", "data-decision":row.decision}, decision(row)),
      row.review && h("span", {}, "Нужна сверка"),
      status && h("span", {class:"tone-" + status.tone}, status.word || row.task.state),
      row.task && (row.task.holder || row.task.responsible) &&
        h("span", {}, (row.task.holder ? "Принял " : "Назначено ") + person(row.task.holder || row.task.responsible))),
    icon("next", 16));
  const error = h("span", {role:"alert", class:"error"});
  const create = h("button", {type:"button", class:"primary", onclick:async () => {
    if (create.disabled) return;
    create.disabled = true;
    error.textContent = "";
    try { await actions.enqueue(row.id); }
    catch (err) { error.textContent = err.message; create.disabled = false; }
  }}, icon("plus", 16), "Поставить в очередь");
  const detail = h("div", {class:"inbox-body"}, row.title && h("h3", {}, row.title),
    row.text && row.text !== row.title && note(row.text), path(row),
    /^[0-9]+$/.test(row.id) && h("a", {href:"https://dima.veranda.my/events/"+row.id, target:"_blank", rel:"noreferrer"}, "Открыть в Вере"),
    row.task ? h("button", {type:"button", onclick:() => actions.open(row.task)}, "Открыть карточку", icon("next", 15))
      : row.can_create && create, error);
  return h("details", {class:"inbox-item", "data-id":row.id}, summary, detail);
}

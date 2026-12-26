/** Одна запись входящих. Текст письма, контекст и объяснение открываются по запросу. */
import { h } from "../dom.js";
import { executorOf, otherResponsible } from "../executor.js";
import { bindMessage } from "./inbox-message.js";
import { when } from "../format.js";
import { agentName, checkpointText, statusText } from "../ui.js";
import { icon } from "../kit.js";

export const decisions = {
  pending: "На разборе", action: "Нужна реакция", memory: "В память", noise: "Мусор", work: "IT STEP · Jira",
};

export const reactions = {
  assign: "В задачу", reply_needed: "Нужен ответ", no_action: "Без действий", spam: "Спам", expected: "Ожидаемо",
  security_alert: "Безопасность", to_finance: "В финансы", needs_owner: "Нужны вы",
};

const person = id => id && agentName(id);
/** Во входящих известны только имена: роли те же, что на доске. */
const known = task => ({...task, holder: task.holder ? {agent:task.holder, session:null} : null});
const executor = task => executorOf(known(task)) ?? {role:"Исполнитель", name:"Не назначен"};
const annotation = (label, ...values) => h("div", {class:"inbox-step"}, h("dt", {}, label), h("dd", {}, ...values));
const note = text => h("div", {class:"inbox-text"}, text);

function decision(row) {
  return row.source === "office" && row.decision === "action" ? "Поручение" : decisions[row.decision] || row.decision;
}

const problemLabels = {
  blocked: "Заблокировано", lease_expired: "Аренда истекла",
  stale_progress: "Нет обновления", recovery_hold: "Проверка после восстановления",
};

// The executor at the incident and the current assignee can be different people.
function problemView(task) {
  const p = task.problem;
  if (!p || !Object.hasOwn(problemLabels, p.kind)) return null;
  const roles = [];
  if (p.kind === "blocked" || p.actor)
    roles.push([p.kind === "blocked" ? "Автор блокировки" : "Автор отметки", person(p.actor) || "Не указан"]);
  roles.push([p.unaccepted ? "Не принял задачу" : "Не завершил разбор", person(p.executor) || "Не указан"]);
  return {
    label: problemLabels[p.kind], roles, reason: p.reason || "Причина не указана",
    at: p.at, next: p.next || task.next || "Шаг не указан",
  };
}

function taskView(task) {
  const assigned = task.responsible === "Server_Dispatcher" ? "" : person(task.responsible);
  const held = task.holder && task.holder !== "vera" ? person(task.holder) : "";
  const owner = checkpointText(task) ? assigned || held : held || assigned;
  const state = task.state;
  const describe = (label, next, tone) => ({label, next, owner, held, tone});
  if (["done","cancelled"].includes(state))
    return describe(state === "done" ? "Готово" : "Отменено", task.progress, "done");
  if (task.owner_signal) return describe(statusText(task), task.owner_signal === "question"
    ? "Откройте вопрос в карточке" : task.next || "Отложено владельцем", "wait");
  const problem = problemView(task);
  if (problem) {
    const label = state === "stale_progress" && task.wait_elapsed && task.waiting_until
      ? statusText(task) : problem.label;
    return {...describe(label, problem.next, "stop"), problem};
  }
  if (task.delivery || task.holder==="vera" || task.handoff || state==="handoff_pending")
    return describe(task.handoff ? "Передаётся" : "Доставляется", assigned
      ? "Ждём, когда "+assigned+" подтвердит приём" : "Диспетчер подбирает исполнителя", "new");
  if (task.waiting_until) return describe(statusText(task),
    task.wait || task.next || (task.wait_elapsed ? "Нужна сверка" : "Ждём до указанного срока"),
    task.wait_elapsed ? "stop" : "until");
  if (state === "answered" && !held)
    return describe("Ответ получен", task.attention_reason || "Исполнителю нужно принять ответ и продолжить задачу", "new");
  if (["unassigned","open"].includes(state))
    return describe(task.returned ? "Возвращено в очередь" : assigned ? "Не принято" : "Ищем исполнителя",
      task.attention_reason || (assigned ? "Ждём подтверждения от "+assigned : "Диспетчер подбирает исполнителя"), "new");
  if (state==="paused") return describe(statusText(task), task.next || "Пауза вручную", "wait");
  if (state==="needs_owner") return describe(statusText(task), task.next, "wait");
  if (task.group==="stuck" || ["blocked","stale_progress","lease_expired","recovery_hold"].includes(state)) {
    const reason = {lease_expired:"Исполнитель не продлил работу",stale_progress:"Давно нет отчёта",
      recovery_hold:"Нужно возобновить работу",blocked:"Заблокировано"}[state];
    return describe(reason || "Нужна помощь",task.wait || task.next || task.progress || "Диспетчер уточняет причину", "stop");
  }
  if (state==="waiting" || task.group==="waiting")
    return describe("Ожидание", task.wait || task.next || "Ожидается проверка исполнителя", "wait");
  return describe(held ? "В работе" : "Назначено",task.next || task.progress, "work");
}

function taskFacts(task) {
  const view = taskView(task);
  return [
    ...(view.problem ? [
      annotation("Проблема", view.problem.label),
      annotation("Причина", note(view.problem.reason)),
      ...view.problem.roles.map(([role, name]) => annotation(role, name)),
      annotation("Когда возникла", view.problem.at ? when(view.problem.at) : "Время неизвестно"),
      ...(task.problem.event_id ? [annotation("Запись истории", "№" + task.problem.event_id)] : []),
    ] : []),
    ...[executor(task), otherResponsible(known(task))].filter(Boolean).map(({role, name}) => annotation(role, name)),
    ...(task.progress ? [annotation("Сделано", note(task.progress))] : []),
    ...(task.progress_at ? [annotation("Обновлено", when(task.progress_at))] : []),
    ...(view.problem ? [annotation("Следующий шаг", note(view.problem.next))] :
      task.next && view.tone!=="done" ? [annotation("Дальше", note(task.next))] : []),
    ...(checkpointText(task) && !task.checkpoint ? [annotation("Контроль", "Не назначен")] : []),
    ...(task.checkpoint && task.checkpoint !== task.waiting_until && view.tone!=="done" ? [annotation("Контроль", when(task.checkpoint))] : []),
  ];
}

function path(row) {
  const context = row.context.map(c => h("li", {}, c.title || c.id));
  return h("dl", {class:"inbox-path"},
    annotation("Получено", when(row.at), row.project && " · " + row.project),
    row.topics.length > 0 && annotation("Темы", row.topics.join(" · ")),
    row.source!=="office" && annotation("Разбор", decision(row), row.importance != null && " · Важность " + row.importance,
      row.reason && note(row.reason)),
    row.source!=="office" && row.memory && annotation("Память", note(row.memory)),
    context.length > 0 && annotation("Контекст", h("ul", {}, ...context)),
    ...(row.task ? taskFacts(row.task) : []));
}

export function inboxItem(row, source, actions) {
  const status = row.task && taskView(row.task);
  const problem = status?.problem;
  const title = row.title || row.text || row.task?.title || source;
  const task = row.task;
  const secondary = status?.tone === "work" ? task.progress : "";
  const next = status?.next || row.reason || (row.text !== title ? row.text : "");
  const number = row.event_number;
  const time = row.at;
  const summary = h("summary", {},
    h("span", {class:"inbox-number"}, number ? "№" + number : "—"),
    h("span", {class:"inbox-main"},
      h("strong", {class:"inbox-subject", title}, title),
      h("span", {class:"inbox-meta"}, h("b", {}, source), row.project && h("span", {}, row.project))),
    h("span", {class:"inbox-outcome"},
      row.clarification && h("span", {class:"inbox-stage", "data-tone":"wait"}, "? Нужен ваш ответ"),
      status ? h("span", {class:"inbox-stage", "data-tone":status.tone}, status.label)
        : h("span", {class:"inbox-kind", "data-decision":row.decision}, decision(row)),
      row.mark?.reaction && h("span", {class:"inbox-reaction", "data-reaction":row.mark.reaction,
        title:row.mark.decision_ms != null ? "Решено за " + (row.mark.decision_ms / 1000).toFixed(1) + " с" : undefined},
        (row.waits ? "Ждёт вас · " : "") + (reactions[row.mark.reaction] || row.mark.reaction),
        row.mark.decision_ms != null && " · " + (row.mark.decision_ms / 1000).toFixed(1) + " с"),
      row.review && h("span", {}, "Нужна сверка"),
      row.security && h("span", {class:"inbox-security", "data-expected":String(row.security.expected),
        role:"status"}, row.security.expected ? "Безопасность: подтверждено" : "Безопасность: проверьте"),
      problem ? h("span", {class:"inbox-problem-owner"},  executor(task).role + " · " + executor(task).name)
        : status && h("span", {class:"inbox-person", title:status.owner},
        status.owner || (status.tone==="done" ? "" : "Без исполнителя"))),
    problem ? h("span", {class:"inbox-next-cell inbox-problem"},
      h("strong", {}, problem.reason),
      ...problem.roles.map(([role, name]) => h("span", {}, role + " · " + name)),
      h("span", {}, "Следующий шаг · " + problem.next))
      : h("span", {class:"inbox-next-cell"},
      h("span", {class:"inbox-next", title:next || undefined}, next || "—"),
      secondary && secondary !== next && h("span", {class:"inbox-progress", title:secondary}, secondary)),
    h("span", {class:"inbox-clock"},
      problem ? (problem.at ? h("time", {dateTime:problem.at}, "Проблема · " + when(problem.at))
        : h("span", {}, "Время проблемы неизвестно"))
        : time && h("time", {dateTime:time, title:"Дата входящего или карточки " + when(time)}, when(time)),
      task && checkpointText(task) && !task.checkpoint && h("span", {class:"inbox-checkpoint"}, checkpointText(task)),
      task?.checkpoint && task.checkpoint !== task.waiting_until && status.tone !== "done"
        && h("time", {dateTime:task.checkpoint, class:"inbox-checkpoint"}, "Контроль " + when(task.checkpoint))),
    icon("next", 14));
  const error = h("span", {role:"alert", class:"error"});
  const create = h("button", {type:"button", class:"primary", onclick:async () => {
    if (create.disabled) return;
    create.disabled = true;
    error.textContent = "";
    try { await actions.enqueue(row.id); }
    catch (err) { error.textContent = err.message; create.disabled = false; }
  }}, icon("plus", 16), "Поставить в очередь");
  const expect = h("button", {type:"button", class:"plain inbox-expected", onclick:async () => {
    if (expect.disabled) return;
    expect.disabled = true;
    error.textContent = "";
    try { await actions.markExpected(row.id); }
    catch (err) { error.textContent = err.message; expect.disabled = false; }
  }}, "Это ожидаемо");
  const origin = row.origin;
  const originInfo = origin && h("p", {class:"inbox-origin"},
    "Источник: " + (origin.channel === row.source ? source : actions.sourceTitle(origin.channel)),
    origin.party && " · " + origin.party,
    origin.url && h("a", {href:origin.url, target:"_blank", rel:"noopener noreferrer"}, "Открыть переписку"));
  const message = h("div", {class:"inbox-message"}, row.text && row.text !== row.title && note(row.text));
  const tools = row.source !== "office" && /^[1-9][0-9]*$/.test(row.id) ? ownerActions(row, actions, error) : null;
  const detail = h("div", {class:"inbox-body"}, row.title && row.source!=="office" && h("h3", {}, row.title),
    row.source!=="office" && message, originInfo,
    row.clarification && h("button", {type:"button", class:"plain", onclick:() => {
      const entry = card.closest(".inbox-screen").querySelector('.inbox-questions [data-event="' + number + '"]');
      if (entry) {
        for (let node = entry; node; node = node.parentElement.closest("details")) node.open = true;
        entry.querySelector("textarea").focus();
      }
    }}, "Ответить на вопрос диспетчера"), row.agent_answer && otherwise(row, number, actions), path(row),
    /^[1-9][0-9]*$/.test(number || row.id) && row.decision !== "work" && (origin || row.source !== "office") &&
      h("a", {href:"#event:"+(number || row.id)}, "Открыть сообщение"),
    row.mark?.tx_id && h("a", {class:"plain", "data-action":"transaction", href:"#finance"}, "Транзакция"),
    row.task ? h("button", {type:"button", class:"plain", onclick:() => actions.open(row.task)}, "Открыть карточку", icon("next", 15))
      : row.can_create && create,
    tools,
    row.security && !row.security.expected && expect,
    row.security?.hint && h("p", {class:"muted"}, "Похоже на записанное вами действие"), error);
  const card = h("details", {class:"inbox-item", "data-id":row.id}, summary, detail);
  if (row.source !== "office") bindMessage(card, row, message);
  return card;
}

/** На вопрос диспетчера ответил агент. Ответ владельца заменит его. */
function otherwise(row, number, actions) {
  const {by, question, answer} = row.agent_answer;
  const text = h("textarea", {rows:2, maxLength:8000, required:true, "aria-label":"Ответ диспетчеру"});
  const error = h("span", {role:"alert", class:"error"});
  const send = h("button", {type:"button", class:"primary", onclick:async () => {
    if (send.disabled || !text.reportValidity()) return;
    send.disabled = true;
    error.textContent = "";
    try { await actions.answer(number, text.value); }
    catch (err) { error.textContent = err.message; send.disabled = false; }
  }}, "Заменить ответ");
  return h("details", {class:"inbox-otherwise"}, h("summary", {}, "Ответить иначе"),
    note(question), h("p", {class:"muted"}, agentName(by) + " — " + answer), text, send, error);
}

/** «Ответить»/«Написать» открывают черновик; отправляет его владелец вне экрана. */
function ownerActions(row, actions, error) {
  const draft = h("textarea", {rows:4, maxLength:4000, hidden:true, "aria-label":"Черновик"});
  const copy = h("button", {type:"button", class:"plain", hidden:true, onclick:() => navigator.clipboard?.writeText(draft.value)}, "Копировать черновик");
  const show = label => () => { draft.hidden = copy.hidden = false; draft.placeholder = label; draft.focus(); };
  const dismiss = h("button", {type:"button", class:"plain", "data-action":"dismiss-reply", onclick:async () => {
    if (dismiss.disabled) return;
    dismiss.disabled = true;
    error.textContent = "";
    try { await actions.dismissReply(row.id, row.reply_revision); }
    catch (err) { error.textContent = err.message; dismiss.disabled = false; }
  }}, "Ответ не требуется");
  const mayDismiss = row.reply_revision && row.waits && row.mark?.reaction === "reply_needed" && !row.task
    && !row.security && !row.clarification && !row.agent_answer && !row.review && !row.mark?.tx_id;
  return h("div", {class:"inbox-actions"},
    h("button", {type:"button", class:"plain", "data-action":"reply", onclick:show("Ответ")}, "Ответить"),
    h("button", {type:"button", class:"plain", "data-action":"write", onclick:show("Новое сообщение")}, "Написать"),
    mayDismiss && dismiss, draft, copy);
}

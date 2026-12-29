/** Паспорт выбранного участника карты и настройки сессии исполнителя. */
import { h } from "../dom.js";
import { avatar, ownFace } from "../portraits.js";
import { missingLine } from "./agent-accounts.js";
import { presenceWord } from "./agent-presence.js";
import { assignedTasks, facts, registrationDetails, searchButton } from "./agent-record.js";
import { groupPassport, systemPassport, staffHeading } from "./agents-settings.js";
import { chainTitle } from "./broker-labels.js";
import { MODE, SOURCE, ago, modelEvidence } from "./agents-screen-data.js";
import { bar } from "./agents-sessions.js";

export function developerInfo(person, now, open, registration, changed) {
  const p=person, account=p.account;
  const report=p.reported_at && "Паспорт обновлён · "+ago(p.reported_at,now);
  const brand={openai:"OpenAI",anthropic:"Anthropic",claude:"Claude",codex:"Codex",chatgpt:"ChatGPT"};
  const accountLine=[brand[account?.provider?.toLowerCase()] || account?.provider,account?.plan,account?.label,
    account?.broker_account && "Брокер · "+account.broker_account].filter(Boolean).join(" · ");
  const runtime = p.stale ? null : p.runtime_settings;
  const clients = {"codex-desktop":"Codex Desktop", "codex-cli":"Codex CLI", "claude-code":"Claude Code",
    "claude-desktop":"Claude Desktop", other:"Другой клиент"};
  const local = {local:"Настраивается в клиенте", unavailable:"Недоступно в клиенте", unknown:"Не сообщено"};
  return h("div",{class:"ag-settings","data-active":"true","data-key":"passport:"+p.reference},
    h("section",{class:"ag-session am-developer","data-key":p.reference},
      h("h3", {}, "Настройки сессии"),
      facts([
        ["Сессия", p.session_name || "Не передана"],
        ["Модель или версия клиента", p.model ? [p.model, p.effort].filter(Boolean).join(" · ") : "Не передана"],
        ["Машина", p.machine || "Не указана"],
        ["Среда", p.runtime || "Не указана"],
        ["Регистрация", p.reference],
      ]),
      h("div", {class:"stack"},
        h("h3", {}, "Возможности внешней сессии"),
        runtime ? facts([
          ["Источник", "Самоотчёт · " + (clients[runtime.client] || "Клиент не указан")],
          ["Промпт", local[runtime.prompt] || local.unknown],
          ["Инструменты", local[runtime.tools] || local.unknown],
          ["Коннекторы", local[runtime.connectors] || local.unknown],
        ]) : h("small", {}, "Сессия не сообщила о промпте, инструментах и коннекторах."),
        h("small", {}, "Пульт показывает отчёт сессии. Редактирование настроек внешнего клиента здесь недоступно.")),
      Number.isSafeInteger(p.hub_client_id) && p.hub_client_id > 0 && /^[a-f0-9]{64}$/.test(p.hub_room_ref) &&
        h("div", {"data-key":"verified-hub:"+p.hub_room_ref},
          h("small", {}, "Изменения прав затронут все сессии этого клиента Hub."),
          h("button", {type:"button", class:"text", onclick:()=>open("agent-access",
            {key:"room:"+p.hub_client_id+":"+p.hub_room_ref})}, "Доступ к коннекторам Hub")),
      registrationDetails(registration, changed),
      h("h3",{},accountLine || "Аккаунт не подтверждён"),
      ...(account?.windows?.length ? account.windows.map(bar) : [h("small",{},"Нет данных о лимитах")]),
      account?.limits_source && h("small",{},SOURCE[account.limits_source] || "Источник неизвестен"),
      h("h3",{},"В работе · "+(p.cards_in_work || 0)),
      p.currentTask && h("button",{class:"text",type:"button","data-key":"current-task",
        onclick:()=>open("task",{room:p.currentTask.room,taskId:p.currentTask.task_id})},p.currentTask.label),
      ...assignedTasks({tasks:p.work, assigned:p.actor?.assigned},open),
      p.actor?.done_7d != null && h("small",{},"Закрыто за 7 дней · "+p.actor.done_7d),
      p.room_at && h("small",{},"Активность в Офисе · "+ago(p.room_at,now)),
      report && h("small",{},report),
      !p.stale && p.subagents!=null && h("small",{},"Субагенты · "+p.subagents),
      missingLine(p)));
}

export function selectedPassport(actor, data, open, choose, actors, items, search) {
  const d = data.dispatcher;
  const person = actor.person;
  const dispatcher = actor.kind === "dispatcher";
  if (actor.kind === "broker") return h("button", {class:"text", type:"button",
    onclick:() => open("broker-requests")}, "Посмотреть запросы");
  if (actor.kind === "coordinator") {
    return systemPassport(actor, data, actors, items, choose, open, MODE);
  }
  const group = actor.kind === "group" && groupPassport(actor, data, choose, open);
  if (group && ["Разработка", "ОТК"].includes(actor.label)) group.append(searchButton(search));
  if (actor.role) return staffHeading(actor, group);
  if (group) return group;
  if (actor.profile || actor.hub || actor.kind === "financier") return null;
  if (actor.kind === "service") {
    const service = actor.service;
    return h("div", { class: "am-passport" },
      facts([["Цепочка", service.queue_name ? chainTitle(service.queue_name) : "Не указана"],
        ...(service.id === "sniffer" && data.sniffer.last_served_model ? [["Модель ответа", data.sniffer.last_served_model]] : [])]));
  }
  if (!person && !dispatcher) return h("small", { class: "muted" }, "Паспорт не подтверждён");
  if (person) return h("div",{class:"am-person am-worker"},avatar(ownFace(person.actor?.agent), person.model),
    h("div",{},h("h2",{},actor.label),
      h("small",{},[presenceWord(person),person.model || "Модель не сообщена",person.effort]
        .filter(Boolean).join(" · "))));
  return h("div", {class:"am-passport"},
    facts([["Имя", d.name || "Не подтверждён"], ["Сервер", d.host || "Не подтверждён"], ["Режим", MODE[d.mode] || "Режим неизвестен"],
      modelEvidence(d) || ["Модель ответа", "Не подтверждена"]]));
}

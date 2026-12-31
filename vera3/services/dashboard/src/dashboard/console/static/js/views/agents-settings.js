/** Map and editor share identities. Keep each form under one stable parent across selections. */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { avatar } from "../portraits.js";
import { developmentGroups, limits, missingLine } from "./agent-accounts.js";
import { presenceWord } from "./agent-presence.js";

const responsibilities = {
  editor:"Проверяет тексты Веры перед отправкой",
  secretary:"Разбирает входящие и готовит ответы",
  translator:"Переводит тексты",
  transcriber:"Распознаёт речь, изображения и записи сессий",
  investigator:"Ищет сведения и связи в памяти Веры",
  pm:"Готовит задания и координирует исполнителей",
  developer:"Выполняет задачи разработки",
  otk:"Проверяет результаты перед приёмкой",
  finance:"Разбирает финансовые операции",
  analyst:"Выполняет аналитические задачи Студии",
};

export function staffHeading(actor, group) {
  return h("div", {class:"am-staff"},
    h("div", {class:"am-person"},
      avatar(actor.role.id, actor.model),
      h("div", {}, h("h2", {}, actor.label), h("small", {}, responsibilities[actor.role.id] || actor.detail))),
    group);
}

export function systemPassport(actor, data, actors = new Map(), items = [], choose, open, mode) {
  const d = data.dispatcher;
  const peers = new Map();
  for (const e of items) {
    const peer = actors.get(e.from === actor.id ? e.to : e.from);
    if (peer && peer !== actor) peers.set(peer, (peers.get(peer) || 0) + 1);
  }
  const dispatcher = [...actors.values()].find(a=>a.kind === "dispatcher");
  const state = !d.available ? "Нет данных" : d.runtime_error ? "Сбой проверки" :
    ["paused","off"].includes(d.mode) ? mode[d.mode] :
    d.alive !== true ? "Связь не подтверждена" : mode[d.mode] || "На связи";
  const link = (symbol, label, action, note, key) => h("button",
    {type:"button", class:"am-link", "data-key":key, onclick:action},
    icon(symbol,16), h("span", {}, label), note && h("small", {}, note), icon("next",14));
  return h("div", {class:"am-system"},
    h("div", {class:"am-identity"}, avatar("vera"),
      h("div", {}, h("h2", {}, actor.label), h("small", {}, "Центр управления Офисом"))),
    h("dl", {class:"am-signals"},
      h("dt", {}, "Задачи Room"), h("dd", {}, data.roomAvailable ? "Данные получены" : data.roomAvailable === undefined ? "Загружаем…" : "Нет данных"),
      h("dt", {}, "Диспетчер"), h("dd", {}, state)),
    h("nav", {"aria-label":"Разделы Веры"},
      link("jobs","Входящие Офиса",()=>open("inbox"),
        d.available && d.queue != null ? "В очереди " + d.queue : null,"inbox"),
      link("tasks","Задачи Офиса",()=>open("tasks"),
        data.counters?.unassigned_cards != null ? "Без исполнителя " + data.counters.unassigned_cards : null,"tasks"),
      link("links","Источники Веры",()=>open("sources"),null,"sources")),
    h("h3", {}, "Связи по событиям"),
    !peers.size && h("small", {}, data.activity ? "Нет прямых связей в журнале" : data.activity === null ? "Журнал недоступен" : "Загружаем журнал…"),
    ...[...peers].map(([peer,n]) => link(peer.symbol || "team",peer.label,()=>choose(peer.id),
      "Событий " + n,peer.id)),
    dispatcher && !peers.has(dispatcher) && link("settings","Настройки диспетчера",()=>choose(dispatcher.id),
      dispatcher.role?.name,"dispatcher"));
}

export function mapData(data, registry) {
  const managed = [...(data.managed || [])];
  if (!managed.some(s => s.id === "sniffer")) managed.push({id:"sniffer", name:"SnifferBot", queue_name:"agent.sniffer"});
  const linked = new Set(managed.map(s => s.hub_name).filter(Boolean));
  const seen = new Set(["vera:dispatcher"]);
  for (const service of managed) {
    const project = service.project || (service.id === "sniffer" ? "sniffer" : "vera");
    const id = !service.project && service.id === "session-parser" ? "claude-session" : service.id;
    seen.add(project + ":" + id);
  }
  for (const item of registry.entries()) {
    if (!seen.has(item.project + ":" + item.id)) managed.push({
      project:item.project, id:item.id, name:item.name, description:item.workflow, queue_name:item.queue,
    });
  }
  return {...data, managed, hubs:data.hubs && data.hubs.filter(hub => !linked.has(hub.name))};
}

function editorKey(actor) {
  if (actor.service) {
    const {project, id} = actor.service;
    return "managed:" + (project ? project + ":" : "") + id;
  }
  if (actor.profile) return "profile:" + actor.profile.agent_def_id;
  if (actor.hub) return "hub:" + actor.hub.id;
  if (actor.person) return actor.person.reference;
  return actor.kind;
}

export function settingsPanel(actor, flow, connected, rights) {
  const active = !!actor;
  const key = actor && editorKey(actor);
  const show = active && (actor.person || actor.service || actor.profile || actor.hub ||
    actor.kind === "dispatcher" || actor.kind === "financier");
  const panel = h("div", {class:"ag-settings", "data-key":"settings", "data-active":active && actor.kind !== "group",
    "data-editor":key, hidden:active && !show}, rights, flow, connected);
  if (!active) return panel;
  let found = false;
  for (const child of connected.children) {
    const match = child.classList.contains("ag-managed") && child.dataset.key === key;
    child.hidden = !match;
    if (match) {
      child.dataset.selectedEditor = "";
      child.querySelector("summary strong").textContent = "Настройки";
      found = true;
    }
  }
  connected.hidden = !found;
  flow.hidden = found || !show;
  for (const child of flow.children) {
    child.hidden = actor.kind === "dispatcher" ? !child.matches(".ag-dispatch") : !child.matches(".ag-people");
  }
  const people = flow.querySelector(".ag-people");
  for (const child of people.children) {
    child.hidden = actor.person ? !child.matches(".ag-groups") : child.dataset.key !== "financier";
  }
  for (const card of people.querySelectorAll(".ag-session,[data-key=financier]")) {
    card.hidden = card.dataset.key !== key;
    if (!card.hidden) card.dataset.selectedEditor = "";
  }
  for (const group of people.querySelectorAll(".ag-group,.ag-groups")) {
    group.hidden = !group.querySelector("[data-selected-editor]");
  }
  return panel;
}

// Called after patching, only on an explicit choice. Never reset focus or scroll on polling.
export function revealSettings(root) {
  const panel = root.querySelector(".am-panel");
  if (!panel) return;
  const editor = panel.querySelector("[data-selected-editor]");
  if (editor) editor.open = true;
  panel.scrollTop = 0;
  const selection = panel.querySelector(".am-selection");
  const content = panel.closest(".content");
  const graphic = panel.closest(".am-shell")?.querySelector(".am-graphic");
  if (content && graphic && graphic.getBoundingClientRect().bottom <= panel.getBoundingClientRect().top + 1) {
    const top = content.getBoundingClientRect().top;
    // The compact roster is in the outer page flow, not a fixed-height map.
    // Reveal the chosen settings at once rather than leaving them under the fold.
    const room = panel.closest(".am-compact") ? 12 : Math.min(graphic.offsetHeight, Math.round(content.clientHeight * .65));
    content.scrollTop += selection ? panel.getBoundingClientRect().top - top - room
      : graphic.getBoundingClientRect().top - top;
  }
  if (selection) {
    selection.tabIndex = -1;
    selection.focus({preventScroll:true});
  } else panel.closest(".am-shell")?.querySelector("select")?.focus({preventScroll:true});
}

export function groupPassport(actor, data, choose, open) {
  const children = actor.children || [];
  const people = children.filter(a => a.person?.alive);
  const services = children.filter(a => a.profile || a.service || a.hub);
  const button = a => h("button", {type:"button", class:"text", onclick:() => choose(a.id)},
    a.label, a.person?.currentTask && " · " + a.person.currentTask.label);
  const members = developmentGroups(people).flatMap(({family,account,members})=>members.map((a,i) => {
    const p = a.person;
    return h("li", {"data-key":a.id},
      i===0 && h("div",{class:"am-account-head"},h("strong",{},family),h("span",{},account?.label || "Аккаунт не подтверждён")),
      i===0 && !!account?.windows?.length && h("div",{class:"am-limits"},...limits(account)),
      button(a),
      h("small", {}, [presenceWord(p), p.model || "Модель не сообщена", p.effort].filter(Boolean).join(" · ")),
      h("small", {}, [p.runtime, p.machine].filter(Boolean).join(" · ") || "Окружение не указано"),
      missingLine(p),
      h("small", {}, "Задач в работе · " + (p.cards_in_work ?? 0)),
      ...(p.work || []).map(t => h("button", {type:"button", class:"text", "data-key":JSON.stringify([t.room, t.task_id]),
        onclick:() => open("task", {room:t.room, taskId:t.task_id})}, t.title)));
  }));
  return h("div", {class:"am-passport ag-team-summary"},
    h("strong", {}, "На связи · " + people.length),
    people.length ? h("ul", {class:"bare am-members", "aria-label":"Исполнители на связи"}, ...members)
      : h("small", {class:"muted"}, data.roomAvailable ? "Нет подключённых исполнителей"
        : data.roomAvailable === undefined ? "Загружаем данные Room…" : "Данные Room недоступны"),
    services.length ? h("ul", {class:"bare am-members", "aria-label":"Профили группы"},
      ...services.map(a => h("li", {"data-key":a.id}, button(a), h("small", {},
        [a.profile?.policy?.role || a.detail, a.profile?.active === false && "Выключен"].filter(Boolean).join(" · ")))))
      : h("small", {class:"muted"}, data.profiles === null ? "Состав группы недоступен"
        : data.profiles === undefined ? "Загружаем состав группы…" : "Нет подтверждённых профилей группы"));
}

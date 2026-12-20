/** Map and editor share identities. Keep each form under one stable parent across selections. */
import { h } from "../dom.js";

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
  return {...data, managed, hubs:data.hubs?.filter(hub => !linked.has(hub.name)) ?? null};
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

export function settingsPanel(actor, flow, connected) {
  const active = !!actor;
  const key = actor && editorKey(actor);
  const show = active && (actor.person || actor.service || actor.profile || actor.hub ||
    actor.kind === "dispatcher" || actor.kind === "financier");
  const panel = h("div", {class:"ag-settings", "data-key":"settings", "data-active":active && actor.kind !== "group",
    "data-editor":key, hidden:active && !show}, flow, connected);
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
    child.hidden = actor.person ? !child.matches(".ag-groups,.ag-past") : child.dataset.key !== "financier";
  }
  for (const card of people.querySelectorAll(".ag-session,[data-key=financier]")) {
    card.hidden = card.dataset.key !== key;
    if (!card.hidden) card.dataset.selectedEditor = "";
  }
  for (const group of people.querySelectorAll(".ag-group,.ag-past,.ag-groups")) {
    group.hidden = !group.querySelector("[data-selected-editor]");
  }
  return panel;
}

// Called after patching, only on an explicit choice. Never reset focus or scroll on polling.
export function revealSettings(root) {
  const panel = root.querySelector(".am-panel");
  if (!panel) return;
  const editor = panel.querySelector("[data-selected-editor]");
  if (editor) {
    const past = editor.closest(".ag-past");
    if (past) past.open = true;
    editor.open = true;
  }
  panel.scrollTop = 0;
  const selection = panel.querySelector(".am-selection");
  if (selection) {
    selection.tabIndex = -1;
    selection.focus({preventScroll:true});
  } else panel.closest(".am-shell")?.querySelector("select")?.focus({preventScroll:true});
}

export function groupPassport(actor, data, choose, open, status) {
  const children = actor.children || [];
  const people = children.filter(a => a.person?.alive);
  const services = children.filter(a => a.profile || a.service || a.hub);
  const button = a => h("button", {type:"button", class:"text", onclick:() => choose(a.id)}, a.label);
  const members = people.map(a => {
    const p = a.person;
    return h("li", {"data-key":a.id}, button(a),
      h("small", {}, [status[p.status] || "На связи", p.model || "Модель не сообщена", p.effort].filter(Boolean).join(" · ")),
      h("small", {}, [p.runtime, p.machine].filter(Boolean).join(" · ") || "Окружение не указано"),
      p.account?.label && h("small", {}, p.account.label),
      ...(p.account?.windows || []).map(w => h("small", {}, w.window + " · " +
        (w.percent_used == null ? "остаток неизвестен" : "осталось " + Math.max(0, 100 - Math.round(w.percent_used)) + "%"))),
      h("small", {}, "Задач в работе · " + (p.cards_in_work ?? 0)),
      ...(p.work || []).map(t => h("button", {type:"button", class:"text", "data-key":JSON.stringify([t.room, t.task_id]),
        onclick:() => open("task", {room:t.room, taskId:t.task_id})}, t.title)));
  });
  return h("div", {class:"am-passport ag-team-summary"},
    h("strong", {}, "На связи · " + people.length),
    people.length ? h("ul", {class:"bare am-members", "aria-label":"Исполнители на связи"}, ...members)
      : h("small", {class:"muted"}, data.roomAvailable ? "Нет подключённых исполнителей" : "Данные Room недоступны"),
    services.length ? h("ul", {class:"bare am-members", "aria-label":"Профили группы"},
      ...services.map(a => h("li", {"data-key":a.id}, button(a), h("small", {},
        [a.profile?.policy?.role || a.detail, a.profile?.active === false && "Выключен"].filter(Boolean).join(" · ")))))
      : h("small", {class:"muted"}, data.profiles === null ? "Состав группы недоступен" : "Нет подтверждённых профилей группы"));
}

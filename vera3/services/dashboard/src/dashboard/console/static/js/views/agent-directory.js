/** Search over all registrations, Office sessions and Studio profiles, including offline workers. */
import { h } from "../dom.js";
import { icon, sub } from "../kit.js";
import { AGENTS, avatar, ownFace, roleAvatar } from "../portraits.js";
import { patchChildren } from "../patch.js";
import { linkedExecutors } from "../shell/accounts.js";
import { agentName, executorLabels } from "../ui.js";
import { developmentGroups, limits } from "./agent-accounts.js";
import { archived, utc } from "./agent-data.js";
import { PRESENCE } from "./agent-presence.js";
import { faceOf, identity, profileId, registeredId } from "./agents-participants.js";
import { registryStatus, weekChart } from "./executors.js";

const STATES = [["", "Все статусы"], ["busy", "Работает"], ["online", "На связи"], ["offline", "Не на связи"],
  ["unknown", "Неизвестно"], ["ready", "Готовы"], ["enrolling", "Ожидают пробы"], ["expired", "Проба устарела"],
  ["disabled", "Отключены"], ["enabled", "Включены"], ["draft", "Черновики"]];

function worker(registration, person) {
  const r = registration, e = person;
  const tasks = [...(e?.tasks || []), ...(e?.reserved || []), ...(e?.assigned || [])];
  const presence = r ? r.presence : e.tasks?.length ? "working" : e.online ? "free" : "offline";
  const busy = presence === "working", online = busy || presence === "free";
  return {
    id: r ? registeredId(r.reference) : identity(e), registration:r, person:e, tasks,
    label: r?.label || e.label, last: [r?.last_seen_at, e?.last_seen_at].filter(Boolean)
      .sort((a, b) => utc(b) - utc(a))[0],
    stateName: r?.status === "disabled" ? registryStatus.disabled : PRESENCE[presence] || PRESENCE.unknown,
    states: new Set([busy && "busy", online && "online", !online && presence, r?.status]),
    detail: [agentName(r?.principal || e?.agent), r?.runtime || e?.runtime, r?.machine || e?.machine,
      tasks.length && "Задач · " + tasks.length],
    words: [r?.label, r?.raw_label, r?.session_name, r?.principal, r?.reference, r?.account, r?.machine, r?.runtime,
      ...(r?.claimed_projects || []), ...(r?.verified_projects || []),
      e?.label, e?.agent, e?.session, e?.runtime, e?.machine, ...tasks.flatMap(t => [t.title, t.task_id])],
  };
}

/** One row per registration. A session joins it only through an unambiguous lease reference. */
export function workers({people = [], registrations = []}) {
  const sessions = executorLabels(people);
  const linked = linkedExecutors(sessions);
  const known = new Set(registrations.map(r => r.reference));
  return [...registrations.map(r => worker(r, linked.get(r.reference))),
    ...sessions.filter(e => !known.has(e.registration_reference) || linked.get(e.registration_reference) !== e)
      .map(e => worker(null, e))];
}

const SECTIONS = {roles:"Команда", staff:"Исполнители", server:"Серверные агенты",
  studio:"Профили Studio", local:"Локальные агенты", groups:"Отделы"};

function entry(actor, record, actors, now) {
  const {id, role, profile, service, kind} = actor;
  const person = kind === "actor" ? actor.person : null;
  const session = record?.person, reg = record?.registration;
  const department = profile?.policy?.department || actors.get(actor.parent)?.label;
  const section = role || kind === "coordinator" ? "roles" : person || record ? "staff" :
    profile ? actor.local ? "local" : "studio" : kind === "group" ? "groups" : "server";
  const label = actor.label || profile?.agent_def_id;
  const face = record === actor ? {id:ownFace(reg?.principal || session?.agent)} : faceOf(actor);
  const model = face?.model || actor.model || profile?.model || reg?.passport?.declared_model || reg?.configured_model;
  const scopes = [section, reg && "registry", (session || person) && "office", department && "dept:" + department];
  const states = new Set(person ? [] : record?.states);
  let detail = actor.detail;
  if (profile) {
    states.add(profile.active ? "enabled" : "draft");
    detail = [profile.active ? "Включён" : actor.local ? "Нет разрешённых источников" : "Черновик",
      profile.policy?.role, model];
  } else if (person) {
    const busy = person.presence === "working" || person.status === "busy";
    states.add("online").add(person.status).add(reg?.status);
    if (busy) states.add("busy");
    detail = [person.cards_in_work ? "В работе · " + person.cards_in_work : PRESENCE[person.presence] || "На связи",
      model, person.machine || person.runtime];
  } else if (record) {
    detail = [record.stateName, ...record.detail.filter(value => value !== label)];
  } else if (actor.alive != null) {
    states.add(actor.alive ? "online" : "offline");
    detail = [actor.alive ? "На связи" : PRESENCE.offline, actor.detail];
  } else if (role) detail = model || AGENTS[role.id]?.role || actor.detail;
  else if (actor.children) detail = ["В отделе", actor.children.length.toString()];
  const brief = person?.currentTask?.label;
  const text = Array.isArray(detail) ? detail.filter(Boolean).join(" · ") : detail;
  const words = [label, actor.title, text, department, brief, person?.session_name, person?.registration, model,
    person?.account?.label, person?.account?.provider,
    role?.name, role?.id, role?.project, ...(role?.tools || []).flatMap(tool => [tool.id, tool.name]),
    service?.name, service?.id, service?.project, service?.queue_name, actor.hub?.id,
    profile?.agent_def_id, profile?.zone, ...(record?.words || [])].filter(Boolean).join(" ").toLowerCase();
  const stale = record && !person && !record.tasks.length &&
    archived(reg ? reg.raw_label || record.label : session.session, record.last, now);
  return {id, person, section, department, scopes, states, stale, label, text, brief, face, model, words, session};
}

/** Use the live actor for its passport and the matching Office record for search, without joining names. */
function directoryRows(data, actors, index) {
  const records = new Map(workers(data).map(item => [item.id, item]));
  const now = utc(data.officeAt);
  const rows = [];
  function add(actor, record) {
    if (index.has(actor.id)) return;
    index.set(actor.id, actor);
    rows.push(entry(actor, record, actors, now));
  }
  for (const actor of actors.values()) {
    const session = actor.person?.actor;
    const address = session && identity(session);
    const record = records.get(actor.id) || (address && session.registration_reference === actor.person.registration
      && records.get(address));
    add(actor, record);
    if (record?.person && actor.person) index.set(identity(record.person), actor);
  }
  for (const record of records.values()) add(record, record);
  for (const profile of data.local || []) add({id:profileId(profile.agent_def_id), profile, label:profile.name || profile.model,
    local:true, kind:"profile"});
  return rows;
}

export function agentDirectory(pick) {
  const state = {term:"", scope:"", status:"", archive:false};
  const index = new Map();
  let data = {}, rows = [], selection;
  const find = id => index.get(id);
  function update(next, actors) {
    data = next;
    index.clear();
    rows = directoryRows(data, actors, index);
  }
  function row({id, label, text, brief, face, model, states}) {
    const actor = find(id), role = actor.role?.id || (actor.kind === "dispatcher" && "dispatcher");
    return h("button", {type:"button", class:"ag-found", "data-key":id, "data-node":id,
      "data-kind":actor.kind || "record", "data-role":actor.role?.id, "data-live":states.has("online"),
      "aria-label":label, "aria-description":text, "aria-pressed":id === selection, onclick:() => pick(find(id))},
      role ? roleAvatar(role, model) : face ? avatar(face.id, model) :
        h("span", {class:"ag-symbol"}, icon(actor.symbol || "team", 19)),
      h("span", {class:"ag-caption"}, h("strong", {}, label), h("small", {}, text),
        brief && h("small", {class:"ag-brief"}, brief)), icon("next", 14));
  }
  function staff(items) {
    const groups = developmentGroups(items.filter(item => item.person));
    return [...groups.map(({family, account, members}) =>
      h("section", {class:"ag-account", "data-family":family, "data-key":"account:" + members[0].id},
        h("h4", {}, family + " · " + (account?.label || "Аккаунт не подтверждён")),
        account?.windows?.length > 0 && h("div", {class:"am-limits"}, ...limits(account)),
        ...members.map(row))), ...items.filter(item => !item.person).map(row)];
  }
  function results() {
    const term = state.term.trim().toLowerCase();
    const matches = rows.filter(item => (!state.status || item.states.has(state.status)) &&
      (!state.scope || item.scopes.includes(state.scope)) && item.words.includes(term));
    const visible = state.archive ? matches : matches.filter(item => !item.stale);
    const hidden = matches.length - visible.length;
    const chart = weekChart(visible.map(item => item.session).filter(Boolean));
    if (chart) chart.dataset.key = "week";
    return [
      data.roomAvailable === false && sub("Офис не отвечает. Регистрации и сессии недоступны."),
      data.profiles === null && sub("Studio не отвечает. Профили недоступны."),
      ...Object.entries(SECTIONS).map(([key, title]) => {
        const items = visible.filter(item => item.section === key);
        return items.length > 0 && h("section", {"data-key":key}, h("h3", {}, title + " · " + items.length),
          ...(key === "staff" ? staff(items) : items.map(row)));
      }),
      !matches.length && h("p", {class:"muted"}, "Нет совпадений"),
      hidden > 0 && h("p", {class:"muted"}, "Скрыто в архиве · " + hidden),
      chart,
    ].filter(Boolean);
  }
  function choice(name, key, options) {
    const field = h("select", {"aria-label":name, "data-key":key, "data-value":state[key], onchange(event) {
      state[key] = event.target.value;
      paint(event.target);
    }}, ...options.map(([value, text]) => h("option", {value}, text)));
    field.value = state[key];
    return field;
  }
  function paint(node) {
    const list = node.closest(".ag-directory").querySelector(".ag-directory-results");
    patchChildren(list, results());
    list.scrollTop = 0;
  }
  function view(selected) {
    selection = find(selected)?.id;
    const departments = [...new Set(rows.map(row => row.department).filter(Boolean))];
    const scopes = [["", "Все группы"], ...Object.entries(SECTIONS),
      ["registry", "Регистрации"], ["office", "Сессии Офиса"], ...departments.map(d => ["dept:" + d, d])];
    if (!scopes.some(([key]) => key === state.scope)) state.scope = "";
    return h("section", {class:"ag-directory", "data-key":"directory", "aria-label":"Каталог агентов"},
    h("div", {class:"ag-directory-filters"},
      h("input", {type:"search", placeholder:"Агент, задача или проект", "aria-label":"Поиск агентов", value:state.term,
        oninput(event) { state.term = event.target.value; paint(event.target); }}),
      choice("Команда или отдел", "scope", scopes), choice("Статус участника", "status", STATES),
      h("label", {}, h("input", {type:"checkbox", checked:state.archive,
        onchange(event) { state.archive = event.target.checked; paint(event.target); }}),
      "Показать архив")),
    h("div", {class:"ag-directory-results"}, ...results()));
  }
  /** Open the list in place. A null term keeps what the owner typed. */
  function reveal(root, term = null) {
    if (term !== null) Object.assign(state, {term, scope:"", status:""});
    const node = root.querySelector(".ag-directory");
    if (!node) return;
    node.querySelector("input[type=search]").value = state.term;
    for (const field of node.querySelectorAll("select")) field.value = state[field.dataset.key];
    if (term !== null) paint(node);
    node.scrollIntoView({block:"nearest"});
    node.querySelector("input[type=search]").focus({preventScroll:true});
  }
  return {view, reveal, update, find};
}

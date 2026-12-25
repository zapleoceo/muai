/** Search over all registrations, Office sessions and Studio profiles, including those without a map node. */
import { h } from "../dom.js";
import { icon, sub } from "../kit.js";
import { patchChildren } from "../patch.js";
import { linkedExecutors } from "../shell/accounts.js";
import { agentName, executorLabels } from "../ui.js";
import { archived, utc } from "./agent-data.js";
import { PRESENCE } from "./agent-presence.js";
import { identity, profileId, registeredId } from "./agents-participants.js";
import { registryStatus, weekChart } from "./executors.js";

const STATES = [["", "Все статусы"], ["busy", "Работает"], ["online", "На связи"], ["offline", "Не на связи"],
  ["unknown", "Неизвестно"], ["ready", "Готовы"], ["enrolling", "Ожидают пробы"], ["expired", "Проба устарела"],
  ["enabled", "Включены"], ["draft", "Черновики"]];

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

function studio({profiles, local = []}) {
  return [...(profiles || []), ...local].map(a => ({
    id: profileId(a.agent_def_id), local:a.local, label:a.name || a.model, department:a.policy?.department,
    stateName: a.active ? "Включён" : a.local ? "Нет разрешённых источников" : "Черновик",
    states: new Set([a.active ? "enabled" : "draft"]), detail: [a.policy?.role, a.model],
    words: [a.agent_def_id, a.name, a.model, a.zone, a.policy?.role, a.policy?.department],
  }));
}

export function agentDirectory(pick) {
  const state = {open:false, term:"", scope:"", status:"", archive:false};
  let data = {};
  const stale = item => !item.tasks.length && (item.registration?.archived ||
    archived(item.registration ? item.registration.raw_label || item.label : item.person.session, item.last, utc(data.officeAt)));

  function row(item) {
    return h("button", {type:"button", class:"ag-found", "data-key":item.id, onclick:() => pick(item)},
      h("span", {}, h("strong", {}, item.label),
        h("small", {}, [item.stateName, ...item.detail].filter(Boolean).join(" · "))), icon("next", 14));
  }
  function section(title, items) {
    return items.length > 0 && h("section", {"data-key":title}, h("h3", {}, title + " · " + items.length), ...items.map(row));
  }
  function results() {
    const term = state.term.trim().toLowerCase();
    const matches = item => (!state.status || item.states.has(state.status)) &&
      item.words.filter(Boolean).join(" ").toLowerCase().includes(term);
    const scoped = workers(data).filter(item => matches(item) && (!state.scope ||
      state.scope === "registry" && item.registration || state.scope === "office" && item.person));
    const hidden = state.archive ? [] : scoped.filter(stale);
    const people = scoped.filter(item => !hidden.includes(item));
    const agents = studio(data).filter(item => matches(item) &&
      (!state.scope || state.scope === "studio" || state.scope === "dept:" + item.department));
    const chart = weekChart(people.map(item => item.person).filter(Boolean));
    if (chart) chart.dataset.key = "week";
    return [
      !data.roomAvailable && sub("Офис не отвечает. Регистрации и сессии недоступны."),
      data.profiles === null && sub("Studio не отвечает. Профили недоступны."),
      section("Исполнители", people), section("Профили Studio", agents),
      !people.length && !agents.length && h("p", {class:"muted"}, "Нет совпадений"),
      hidden.length > 0 && h("p", {class:"muted"}, "Скрыто в архиве · " + hidden.length),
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
    patchChildren(list, state.open ? results() : []);
  }
  function view() {
    const departments = [...new Set((data.profiles || []).map(a => a.policy?.department).filter(Boolean))];
    const scopes = [["", "Все участники"], ["registry", "Регистрации"], ["office", "Сессии Офиса"],
      ["studio", "Профили Studio"], ...departments.map(d => ["dept:" + d, d])];
    if (!scopes.some(([key]) => key === state.scope)) state.scope = "";
    return h("details", {class:"ag-directory", "data-key":"directory", open:state.open, ontoggle(event) {
      if (!event.currentTarget.isConnected) return;
      state.open = event.currentTarget.open;
      paint(event.currentTarget);
    }}, h("summary", {}, "Поиск и регистрации"),
    h("div", {class:"ag-directory-filters"},
      h("input", {type:"search", placeholder:"Агент, задача или проект", "aria-label":"Поиск агентов", value:state.term,
        oninput(event) { state.term = event.target.value; paint(event.target); }}),
      choice("Команда или отдел", "scope", scopes), choice("Статус участника", "status", STATES),
      h("label", {}, h("input", {type:"checkbox", checked:state.archive,
        onchange(event) { state.archive = event.target.checked; paint(event.target); }}),
      "Показать архив: неактивные и тестовые регистрации")),
    h("div", {class:"ag-directory-results"}, ...(state.open ? results() : [])));
  }
  /** Open the list in place. A null term keeps what the owner typed. */
  function reveal(root, term = null) {
    state.open = true;
    if (term !== null) Object.assign(state, {term, scope:"", status:""});
    const node = root.querySelector(".ag-directory");
    if (!node) return;
    node.open = true;
    node.querySelector("input[type=search]").value = state.term;
    for (const field of node.querySelectorAll("select")) field.value = state[field.dataset.key];
    paint(node);
    node.scrollIntoView({block:"nearest"});
    node.querySelector("summary").focus({preventScroll:true});
  }
  return {view, reveal, update: next => { data = next; }, find: id => workers(data).find(item => item.id === id)};
}
